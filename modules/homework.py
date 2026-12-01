import streamlit as st
import os
import io
import uuid
import hashlib
import pandas as pd

from datetime import date
from urllib.parse import urlparse
from PIL import Image
from pypdf import PdfReader, PdfWriter

from database import execute, query_dataframe
from supabase_client import get_supabase
from modules.ai_grader import grade_homework_with_ai


# ============================================================
# HELPERS
# ============================================================

def collect_teacher_uploads(uploader_key):
    """Accumulate files from repeated file-picker selections during one assignment."""
    selected_files = st.session_state.get(uploader_key, []) or []
    accumulated = st.session_state.setdefault("teacher_upload_accumulated", [])
    known_hashes = {item["sha256"] for item in accumulated}

    for uploaded_file in selected_files:
        file_bytes = uploaded_file.getvalue()
        digest = hashlib.sha256(file_bytes).hexdigest()
        if digest in known_hashes:
            continue

        accumulated.append({
            "name": os.path.basename(uploaded_file.name),
            "data": file_bytes,
            "type": uploaded_file.type or "application/octet-stream",
            "sha256": digest,
        })
        known_hashes.add(digest)


def safe_text(value):
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except Exception:
        pass
    return str(value).strip()


def parse_courses(subject):
    """Return a clean list from the student's comma-separated subject field."""
    text = safe_text(subject)
    if not text or text.lower() in {"nan", "none"}:
        return []
    return list(dict.fromkeys([x.strip() for x in text.split(",") if x.strip()]))


def ensure_homework_schema():
    """Ensure the existing course field and multi-resource table are available."""
    try:
        execute(
            """
            ALTER TABLE homework
            ADD COLUMN IF NOT EXISTS course TEXT
            """
        )
    except Exception:
        # Keep the existing compatibility behavior for the course column.
        pass

    # Keep revision requests separate from final teacher grading feedback.
    try:
        execute(
            "ALTER TABLE homework ADD COLUMN IF NOT EXISTS revision_request_message TEXT"
        )
    except Exception:
        # The app can still load on older database adapters; Supabase/PostgreSQL
        # supports this idempotent ALTER TABLE statement.
        pass

    # A separate table allows each homework assignment to have any number of
    # uploaded files and Google Drive links without changing the homework table.
    execute(
        """
        CREATE TABLE IF NOT EXISTS homework_resources (
            id BIGSERIAL PRIMARY KEY,
            homework_id BIGINT NOT NULL
                REFERENCES homework(id) ON DELETE CASCADE,
            resource_type TEXT NOT NULL
                CHECK (resource_type IN ('file', 'link')),
            file_name TEXT,
            storage_path TEXT,
            external_url TEXT,
            content_type TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CHECK (
                (resource_type = 'file'
                    AND storage_path IS NOT NULL
                    AND external_url IS NULL)
                OR
                (resource_type = 'link'
                    AND external_url IS NOT NULL
                    AND storage_path IS NULL)
            )
        )
        """
    )
    execute(
        """
        CREATE INDEX IF NOT EXISTS idx_homework_resources_homework_id
        ON homework_resources(homework_id)
        """
    )


def clear_caches():
    try:
        st.cache_data.clear()
    except Exception:
        pass
    try:
        if hasattr(st, "cache_resource"):
            st.cache_resource.clear()
    except Exception:
        pass


def merge_homework_files(uploaded_files):
    pdf_writer = PdfWriter()

    for uploaded_file in uploaded_files:
        file_bytes = uploaded_file.getvalue()
        filename = uploaded_file.name.lower()

        if filename.endswith(".pdf"):
            reader = PdfReader(io.BytesIO(file_bytes))
            for page in reader.pages:
                pdf_writer.add_page(page)

        elif filename.endswith((".jpg", ".jpeg", ".png")):
            image = Image.open(io.BytesIO(file_bytes)).convert("RGB")
            img_buffer = io.BytesIO()
            image.save(img_buffer, format="PDF")
            img_buffer.seek(0)
            reader = PdfReader(img_buffer)
            for page in reader.pages:
                pdf_writer.add_page(page)

    output = io.BytesIO()
    pdf_writer.write(output)
    output.seek(0)
    return output.getvalue()


def normalize_storage_path(storage_path):
    if storage_path is None:
        return None

    path = str(storage_path).strip()
    if not path:
        return None

    if path.startswith("homework-files/"):
        path = path[len("homework-files/"):]

    if "/storage/v1/object/" in path:
        path = path.split("/storage/v1/object/", 1)[1]

        for prefix in ("public/", "sign/", "authenticated/"):
            if path.startswith(prefix):
                path = path[len(prefix):]
                break

        if path.startswith("homework-files/"):
            path = path[len("homework-files/"):]

    if path.startswith("http") and "homework-files/" in path:
        path = path.split("homework-files/", 1)[1]

    return path.strip("/")


def get_homework_file_url(storage_path):
    path = normalize_storage_path(storage_path)
    if not path:
        return None

    try:
        supabase = get_supabase()
        result = (
            supabase.storage.from_("homework-files")
            .create_signed_url(path, 3600)
        )

        data = result.data if hasattr(result, "data") else result
        if isinstance(data, dict):
            return (
                data.get("signedURL")
                or data.get("signedUrl")
                or data.get("signed_url")
                or data.get("url")
            )
        return None
    except Exception as e:
        st.error(f"Unable to create homework file link: {e}")
        return None


def download_homework_file(storage_path):
    path = normalize_storage_path(storage_path)
    if not path:
        return None

    try:
        supabase = get_supabase()
        response = supabase.storage.from_("homework-files").download(path)
        return response if response else None
    except Exception as e:
        st.error(f"Unable to download homework file: {e}")
        return None


def delete_homework_file(storage_path):
    path = normalize_storage_path(storage_path)
    if not path:
        return True

    try:
        supabase = get_supabase()
        supabase.storage.from_("homework-files").remove([path])
        return True
    except Exception as e:
        st.error(f"Storage delete failed: {e}")
        return False


def get_student_courses(student_id):
    result = query_dataframe(
        """
        SELECT subject
        FROM students
        WHERE id = %s
        LIMIT 1
        """,
        (int(student_id),),
    )
    if result.empty:
        return []
    return parse_courses(result.iloc[0]["subject"])


def parse_drive_links(value):
    """Parse one Google Drive/Docs URL per line and remove duplicates."""
    links = []
    seen = set()

    for line in safe_text(value).splitlines():
        url = line.strip().strip("<>")
        if not url or url in seen:
            continue

        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        is_google_drive = (
            host == "drive.google.com"
            or host.endswith(".drive.google.com")
            or host == "docs.google.com"
            or host.endswith(".docs.google.com")
        )

        if parsed.scheme not in {"http", "https"} or not is_google_drive:
            raise ValueError(
                f"This is not a valid Google Drive/Docs sharing URL: {url}"
            )

        links.append(url)
        seen.add(url)

    return links


def get_homework_resources(homework_id, legacy_file=None, legacy_link=None):
    """Return all new resources plus any older single-column resources."""
    result = query_dataframe(
        """
        SELECT id, resource_type, file_name, storage_path, external_url
        FROM homework_resources
        WHERE homework_id = %s
        ORDER BY id ASC
        """,
        (int(homework_id),),
    )

    resources = []
    seen_files = set()
    seen_links = set()

    if not result.empty:
        for _, row in result.iterrows():
            resource_type = safe_text(row.get("resource_type"))
            if resource_type == "file":
                path = safe_text(row.get("storage_path"))
                if path and path not in seen_files:
                    resources.append({
                        "id": int(row["id"]),
                        "type": "file",
                        "name": safe_text(row.get("file_name")) or os.path.basename(path),
                        "path": path,
                        "url": None,
                    })
                    seen_files.add(path)
            elif resource_type == "link":
                url = safe_text(row.get("external_url"))
                if url and url not in seen_links:
                    resources.append({
                        "id": int(row["id"]),
                        "type": "link",
                        "name": "Google Drive / Docs link",
                        "path": None,
                        "url": url,
                    })
                    seen_links.add(url)

    # Backward compatibility: older homework records use these two columns.
    old_file = safe_text(legacy_file)
    if old_file and old_file not in seen_files:
        resources.insert(0, {
            "id": "legacy_file",
            "type": "file",
            "name": os.path.basename(normalize_storage_path(old_file) or old_file),
            "path": old_file,
            "url": None,
        })

    old_link = safe_text(legacy_link)
    if old_link and old_link not in seen_links:
        resources.append({
            "id": "legacy_link",
            "type": "link",
            "name": "Google Drive / Docs link",
            "path": None,
            "url": old_link,
        })

    return resources


def display_homework_resources(
    homework_id,
    legacy_file=None,
    legacy_link=None,
    deleted=False,
    key_prefix="homework_resource",
):
    """Display every assignment file and external link for teacher/student."""
    resources = get_homework_resources(
        homework_id,
        legacy_file=legacy_file,
        legacy_link=legacy_link,
    )

    if deleted:
        st.warning("One or more original assignment files have been deleted.")

    if not resources:
        st.info("No original assignment file or link is available.")
        return

    for index, resource in enumerate(resources, start=1):
        resource_key = f"{key_prefix}_{int(homework_id)}_{index}"
        if resource["type"] == "file":
            file_url = get_homework_file_url(resource["path"])
            if file_url:
                st.link_button(
                    f"📥 {resource['name'] or f'Assignment File {index}'}",
                    file_url,
                    key=resource_key,
                )
            else:
                st.error(
                    f"Unable to create a download link for {resource['name'] or 'an assignment file'}."
                )
        else:
            st.link_button(
                f"🔗 Open Google Drive Resource {index}",
                resource["url"],
                key=resource_key,
            )


def save_homework_resources(homework_id, uploaded_files, drive_links, student_id):
    """Upload and register all files/links; roll back uploaded objects on failure."""
    uploaded_paths = []
    supabase = get_supabase() if uploaded_files else None

    try:
        for uploaded_file in uploaded_files:
            # Files accumulated in session state are stored as plain dictionaries
            # so they survive Streamlit reruns and separate picker selections.
            if isinstance(uploaded_file, dict):
                original_name = uploaded_file["name"]
                file_bytes = uploaded_file["data"]
                content_type = uploaded_file.get("type") or "application/octet-stream"
            else:
                original_name = uploaded_file.name
                file_bytes = uploaded_file.getvalue()
                content_type = uploaded_file.type or "application/octet-stream"

            safe_filename = os.path.basename(original_name).replace("/", "_")
            unique_name = f"{uuid.uuid4().hex}_{safe_filename}"
            storage_path = (
                f"assignments/student_{int(student_id)}/"
                f"homework_{int(homework_id)}/{unique_name}"
            )

            supabase.storage.from_("homework-files").upload(
                path=storage_path,
                file=file_bytes,
                file_options={
                    "content-type": content_type,
                    "upsert": "false",
                },
            )
            uploaded_paths.append(storage_path)

            execute(
                """
                INSERT INTO homework_resources
                    (homework_id, resource_type, file_name, storage_path, content_type)
                VALUES (%s, 'file', %s, %s, %s)
                """,
                (int(homework_id), safe_filename, storage_path, content_type),
            )

        for url in drive_links:
            execute(
                """
                INSERT INTO homework_resources
                    (homework_id, resource_type, external_url)
                VALUES (%s, 'link', %s)
                """,
                (int(homework_id), url),
            )

        return uploaded_paths

    except Exception:
        for path in uploaded_paths:
            delete_homework_file(path)
        execute(
            "DELETE FROM homework_resources WHERE homework_id = %s",
            (int(homework_id),),
        )
        raise


# ============================================================
# ARCHIVED HOMEWORK
# ============================================================

def archived_homework():
    st.subheader("📦 Archived Homework")

    archived = query_dataframe(
        """
        SELECT
            h.id,
            s.first_name || ' ' || s.last_name AS student,
            h.course,
            h.title,
            h.curriculum_topic,
            h.grade,
            h.teacher_feedback,
            h.assigned_date,
            h.due_date,
            h.archived_at
        FROM homework h
        JOIN students s ON h.student_id = s.id
        WHERE h.archived = 1
        ORDER BY h.archived_at DESC
        """
    )

    if archived.empty:
        st.info("No archived homework.")
        return

    display = archived.rename(columns={"course": "Course"})
    st.dataframe(display, use_container_width=True, hide_index=True)
    st.divider()

    archive_options = {
        f"#{int(row['id'])} — {safe_text(row['student'])} — "
        f"{safe_text(row['course']) or 'Course not specified'} — "
        f"{safe_text(row['title'])}": int(row["id"])
        for _, row in archived.iterrows()
    }

    selected_archive = st.selectbox(
        "Select Archived Homework",
        list(archive_options.keys()),
        key="archived_homework_select",
    )
    archive_id = archive_options[selected_archive]

    col1, col2 = st.columns(2)

    with col1:
        if st.button("↩ Restore Homework", key=f"restore_archived_{archive_id}"):
            execute(
                """
                UPDATE homework
                SET archived = 0,
                    status = 'Reviewed',
                    deleted_assignment_file = 0,
                    deleted_student_file = 0
                WHERE id = %s
                """,
                (archive_id,),
            )
            clear_caches()
            st.success("✅ Homework restored successfully.")
            st.rerun()

    with col2:
        confirm_delete = st.checkbox(
            "I understand this permanently removes this homework record.",
            key=f"confirm_archive_delete_{archive_id}",
        )
        if st.button(
            "🗑 Permanently Delete Record",
            key=f"delete_archived_{archive_id}",
        ):
            if not confirm_delete:
                st.warning("Please confirm permanent deletion first.")
                st.stop()
            execute("DELETE FROM homework WHERE id = %s", (archive_id,))
            clear_caches()
            st.success("🗑 Homework permanently deleted.")
            st.rerun()


# ============================================================
# ADMIN / TEACHER HOMEWORK MANAGEMENT
# ============================================================

def homework_management():
    ensure_homework_schema()

    st.header("Teacher Homework Management")

    tab1, tab2, tab3 = st.tabs(
        ["Assign Homework", "Review & Grade Submissions", "Archived Homework"]
    )

    # --------------------------------------------------------
    # STUDENTS
    # --------------------------------------------------------
    students = query_dataframe(
        """
        SELECT
            id,
            first_name,
            last_name,
            subject
        FROM students
        WHERE COALESCE(archived, 0) = 0
        ORDER BY last_name, first_name
        """
    )

    if students.empty:
        st.warning("No active students available.")
        return

    students["name"] = (
        students["first_name"].fillna("")
        + " "
        + students["last_name"].fillna("")
    ).str.strip()

    student_options = {
        f"{row['name']} (ID: {int(row['id'])})": int(row["id"])
        for _, row in students.iterrows()
    }

    # ========================================================
    # TAB 1 — ASSIGN HOMEWORK
    # ========================================================
    with tab1:
        st.subheader("Assign New Homework")

        saved_student_id = st.session_state.get("selected_student")
        labels = list(student_options.keys())
        default_index = 0
        if saved_student_id is not None:
            for i, label in enumerate(labels):
                if student_options[label] == int(saved_student_id):
                    default_index = i
                    break

        selected_student_label = st.selectbox(
            "Student",
            labels,
            index=default_index,
            key="assign_student",
        )
        student_id = student_options[selected_student_label]
        st.session_state.selected_student = student_id

        student_row = students[students["id"] == student_id].iloc[0]
        student_courses = parse_courses(student_row["subject"])

        # IMPORTANT: this is the course assignment that separates Algebra and Geometry.
        if student_courses:
            selected_course = st.selectbox(
                "📚 Course / Class",
                student_courses,
                key=f"assign_course_{student_id}",
                help=(
                    "Choose the student's course. This homework will appear "
                    "only in that course's student portal page."
                ),
            )
        else:
            selected_course = ""
            st.warning(
                "This student does not currently have a course assigned. "
                "Edit the student's Subject/Course field first."
            )

        title = st.text_input("Homework Title", key="homework_title")
        curriculum = st.text_input("Curriculum Topic", key="homework_curriculum")

        assigned_date = st.date_input(
            "Assigned Date", value=date.today(), key="homework_assigned_date"
        )
        due_date = st.date_input("Due Date", key="homework_due_date")

        priority = st.selectbox(
            "Priority", ["Normal", "Important"], key="homework_priority"
        )

        # A new picker selection can replace the previous selection in Streamlit.
        # The callback below copies each selection into session state so files
        # selected in separate picker operations are accumulated instead.
        uploader_version = int(st.session_state.get("teacher_upload_widget_version", 0))
        uploader_key = f"teacher_upload_picker_{uploader_version}"
        st.file_uploader(
            "Add Assignment Files (you can add files one at a time)",
            type=["pdf", "jpg", "jpeg", "png"],
            accept_multiple_files=True,
            key=uploader_key,
            on_change=collect_teacher_uploads,
            args=(uploader_key,),
        )

        uploaded_files = st.session_state.setdefault("teacher_upload_accumulated", [])
        if uploaded_files:
            st.caption(f"{len(uploaded_files)} file(s) ready to attach:")
            for file_index, file_item in enumerate(uploaded_files, start=1):
                st.write(f"{file_index}. {file_item['name']}")
            if st.button("Clear selected assignment files", key="clear_teacher_assignment_files"):
                st.session_state["teacher_upload_accumulated"] = []
                st.session_state["teacher_upload_widget_version"] = uploader_version + 1
                st.rerun()
        else:
            st.caption("No assignment files added yet.")

        drive_links_text = st.text_area(
            "Google Drive Sharing Links (one link per line)",
            key="homework_drive_links",
            help="Paste one or more shareable Google Drive or Google Docs URLs, one per line.",
        )
        comment = st.text_area("Instructions / Comments", key="homework_comment")

        st.divider()

        if st.button(
            "➕ Assign Homework",
            key="assign_homework_button",
            type="primary",
        ):
            if not student_courses:
                st.error("Please assign a course to this student before assigning homework.")
                st.stop()

            if not selected_course.strip():
                st.error("Please select the course for this homework.")
                st.stop()

            if not title.strip():
                st.error("Please enter a Homework Title.")
                st.stop()

            try:
                drive_links = parse_drive_links(drive_links_text)
            except ValueError as e:
                st.error(str(e))
                st.stop()

            if not uploaded_files and not drive_links:
                st.error(
                    "Please upload at least one PDF/image or provide at least one Google Drive link."
                )
                st.stop()

            duplicate = query_dataframe(
                """
                SELECT id
                FROM homework
                WHERE student_id = %s
                  AND course = %s
                  AND title = %s
                  AND assigned_date = %s
                  AND due_date = %s
                  AND archived = 0
                LIMIT 1
                """,
                (
                    student_id,
                    selected_course.strip(),
                    title.strip(),
                    str(assigned_date),
                    str(due_date),
                ),
            )

            if not duplicate.empty:
                st.warning(
                    f"⚠️ This homework already exists for {selected_course}."
                )
                st.stop()

            # Keep the first file/link in the legacy columns for compatibility
            # with older reports or code that still reads those columns.
            first_file_name = (
                os.path.basename(uploaded_files[0]["name"])
                if uploaded_files else None
            )
            first_link = drive_links[0] if drive_links else None

            try:
                execute(
                    """
                    INSERT INTO homework
                    (
                        student_id,
                        uploaded_by,
                        course,
                        title,
                        curriculum_topic,
                        assigned_date,
                        due_date,
                        priority,
                        assignment_file,
                        file_link,
                        comment,
                        status,
                        archived,
                        deleted_assignment_file,
                        deleted_student_file
                    )
                    VALUES
                    (
                        %s,%s,%s,%s,%s,%s,%s,%s,
                        %s,%s,%s,%s,%s,%s,%s
                    )
                    """,
                    (
                        student_id,
                        "admin",
                        selected_course.strip(),
                        title.strip(),
                        curriculum.strip(),
                        str(assigned_date),
                        str(due_date),
                        priority,
                        None,
                        first_link,
                        comment.strip(),
                        "Assigned",
                        0,
                        0,
                        0,
                    ),
                )

                created_homework = query_dataframe(
                    """
                    SELECT id
                    FROM homework
                    WHERE student_id = %s
                      AND course = %s
                      AND title = %s
                      AND assigned_date = %s
                      AND due_date = %s
                      AND archived = 0
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (
                        student_id,
                        selected_course.strip(),
                        title.strip(),
                        str(assigned_date),
                        str(due_date),
                    ),
                )

                if created_homework.empty:
                    raise RuntimeError("The homework record was saved, but its ID could not be retrieved.")

                new_homework_id = int(created_homework.iloc[0]["id"])
                saved_paths = save_homework_resources(
                    homework_id=new_homework_id,
                    uploaded_files=uploaded_files or [],
                    drive_links=drive_links,
                    student_id=student_id,
                )

                # Keep the first uploaded file in the old column as a fallback.
                if saved_paths:
                    execute(
                        "UPDATE homework SET assignment_file = %s WHERE id = %s",
                        (saved_paths[0], new_homework_id),
                    )

            except Exception as e:
                st.error("The homework could not be fully saved. Any uploaded files were cleaned up where possible.")
                st.exception(e)
                st.stop()

            st.session_state["teacher_upload_accumulated"] = []
            st.session_state["teacher_upload_widget_version"] = uploader_version + 1
            clear_caches()
            st.success(
                f"✅ Homework assigned successfully to {student_row['name']} — {selected_course}."
            )
            st.rerun()

    # ========================================================
    # TAB 2 — REVIEW & GRADE
    # ========================================================
    with tab2:
        st.subheader("Review & Grade Submissions")

        submissions = query_dataframe(
            """
            SELECT
                h.id,
                h.student_id,
                s.first_name || ' ' || s.last_name AS student_name,
                h.course,
                h.title,
                h.curriculum_topic,
                h.assigned_date,
                h.due_date,
                h.priority,
                h.assignment_file,
                h.student_file,
                h.file_link,
                h.status,
                h.comment,
                h.teacher_feedback,
                h.revision_request_message,
                h.grade,
                h.deleted_assignment_file,
                h.deleted_student_file,
                h.submitted_at,
                h.reviewed_at,
                h.created_at
            FROM homework h
            JOIN students s ON h.student_id = s.id
            WHERE h.archived = 0
            ORDER BY h.created_at DESC
            """
        )

        if submissions.empty:
            st.info("No homework submissions found.")
            return

        if "status" in submissions.columns:
            submissions["status"] = submissions["status"].replace({"Reviewed": "Graded"})

        display_columns = [
            "id", "student_name", "course", "title", "curriculum_topic",
            "status", "grade", "due_date", "submitted_at"
        ]

        st.dataframe(
            submissions[display_columns].rename(
                columns={
                    "id": "Homework ID",
                    "student_name": "Student",
                    "course": "Course",
                    "title": "Homework",
                    "curriculum_topic": "Curriculum Topic",
                    "status": "Status",
                    "grade": "Grade",
                    "due_date": "Due Date",
                    "submitted_at": "Submitted",
                }
            ),
            use_container_width=True,
            hide_index=True,
        )

        st.divider()

        homework_options = {}
        for _, row in submissions.iterrows():
            label = (
                f"#{int(row['id'])} — {safe_text(row['student_name'])} — "
                f"{safe_text(row['course']) or 'Course not specified'} — "
                f"{safe_text(row['title'])} — {safe_text(row['status'])}"
            )
            homework_options[label] = int(row["id"])

        selected_label = st.selectbox(
            "Select Homework to Review",
            list(homework_options.keys()),
            key="review_homework_select",
        )
        selected_id = homework_options[selected_label]

        selected_rows = submissions[submissions["id"] == selected_id]
        if selected_rows.empty:
            st.error("Unable to find the selected homework.")
            return

        selected = selected_rows.iloc[0]

        st.subheader(f"📚 {safe_text(selected['title'])}")

        info1, info2, info3 = st.columns(3)
        with info1:
            st.write("**Student:**", safe_text(selected["student_name"]))
        with info2:
            st.write(
                "**Course:**",
                safe_text(selected["course"]) or "Course not specified",
            )
        with info3:
            st.write("**Status:**", safe_text(selected["status"]))

        if safe_text(selected["curriculum_topic"]):
            st.write("**Curriculum Topic:**", safe_text(selected["curriculum_topic"]))

        if safe_text(selected["comment"]):
            st.info("Instructions: " + safe_text(selected["comment"]))

        # ----------------------------------------------------
        # ORIGINAL ASSIGNMENT
        # ----------------------------------------------------
        st.divider()
        st.subheader("📄 Original Assignment")

        assignment_file = selected["assignment_file"]
        assignment_link = selected["file_link"]
        deleted_assignment = (
            int(selected["deleted_assignment_file"] or 0)
            if pd.notna(selected["deleted_assignment_file"])
            else 0
        )

        display_homework_resources(
            homework_id=selected_id,
            legacy_file=assignment_file,
            legacy_link=assignment_link,
            deleted=(deleted_assignment == 1),
            key_prefix="teacher_assignment_resource",
        )

        # ----------------------------------------------------
        # STUDENT SUBMISSION
        # ----------------------------------------------------
        st.divider()
        st.subheader("📝 Student Submission")

        student_file = selected["student_file"]
        deleted_student = (
            int(selected["deleted_student_file"] or 0)
            if pd.notna(selected["deleted_student_file"])
            else 0
        )

        if deleted_student == 1:
            st.warning("The student's submitted file has been deleted.")
        elif safe_text(student_file):
            student_url = get_homework_file_url(student_file)
            if student_url:
                st.success("✅ Student submission is available.")
                st.link_button("📥 Open / Download Student Work", student_url)
                st.caption("Open the student's completed homework to review and grade it.")
            else:
                st.error("The student's submission is recorded, but the file could not be opened.")
        else:
            st.info("No student submission is available.")

        revision_message = safe_text(selected.get("revision_request_message", ""))
        if revision_message and safe_text(selected.get("status", "")) == "Revision Requested":
            st.info(f"Current revision request to student: {revision_message}")

        # ----------------------------------------------------
        # REQUEST A CLEARER / REPLACEMENT SUBMISSION
        # ----------------------------------------------------
        if deleted_student == 0 and safe_text(student_file):
            with st.expander("✏️ Request a New Student Submission"):
                revision_note = st.text_area(
                    "Message to the student",
                    value="Please upload a clearer version of your homework. Make sure every page is visible and readable.",
                    key=f"revision_note_{int(selected_id)}",
                    help="This message will appear in the student's Homework page.",
                )
                if st.button(
                    "📩 Request New Submission",
                    key=f"request_revision_{int(selected_id)}",
                ):
                    message = revision_note.strip() or (
                        "Please upload a clearer version of your homework."
                    )
                    execute(
                        """
                        UPDATE homework
                        SET status = 'Revision Requested',
                            revision_request_message = %s
                        WHERE id = %s
                          AND student_id = %s
                        """,
                        (message, int(selected_id), int(selected["student_id"])),
                    )
                    clear_caches()
                    st.success("Revision requested. The student can now replace the uploaded file.")
                    st.rerun()

        # ----------------------------------------------------
        # AI HOMEWORK REVIEW
        # ----------------------------------------------------
        st.divider()
        st.subheader("🤖 AI Homework Review")
        st.caption(
            "AI provides a grading recommendation only. The teacher remains responsible for the final grade."
        )

        if deleted_student == 0 and safe_text(student_file):
            if st.button(
                "✨ Analyze Student Work with AI",
                key=f"ai_grader_review_button_homework_{int(selected_id)}",
                type="primary",
            ):
                with st.spinner("🤖 Gemini is analyzing the student's homework..."):
                    try:
                        pdf_bytes = download_homework_file(student_file)
                    except Exception as e:
                        st.error(
                            "❌ Error downloading the student's homework: "
                            f"{e}"
                        )
                        st.stop()

                    if not pdf_bytes:
                        st.error("❌ Unable to download the student's homework from Supabase Storage.")
                        st.stop()

                    result = grade_homework_with_ai(
                        pdf_bytes=pdf_bytes,
                        homework_title=safe_text(selected["title"]),
                        curriculum_topic=safe_text(selected["curriculum_topic"]),
                        instructions=safe_text(selected["comment"]),
                    )

                    if result.get("success"):
                        st.session_state[f"ai_result_{selected_id}"] = result
                        st.success("✅ Gemini analysis completed.")
                    else:
                        st.error("❌ Gemini could not analyze the homework.")
                        st.error(result.get("error", "Unknown AI error."))

            ai_result = st.session_state.get(f"ai_result_{selected_id}")
            if ai_result:
                st.divider()
                st.subheader("🤖 Gemini Recommendation")

                ai_grade = safe_text(ai_result.get("suggested_grade"))
                ai_percentage = ai_result.get("suggested_percentage", 0)
                ai_confidence = safe_text(ai_result.get("confidence"))

                metric1, metric2, metric3 = st.columns(3)
                with metric1:
                    st.metric("Suggested Grade", ai_grade or "N/A")
                with metric2:
                    st.metric("Estimated Score", f"{ai_percentage}%")
                with metric3:
                    st.metric("Confidence", ai_confidence or "Unknown")

                ai_summary = safe_text(ai_result.get("summary"))
                if ai_summary:
                    st.markdown("**Overall Assessment**")
                    st.info(ai_summary)

                strengths = ai_result.get("strengths", [])
                if strengths:
                    st.markdown("### ✅ Strengths")
                    for strength in strengths:
                        st.write(f"• {strength}")

                mistakes = ai_result.get("mistakes", [])
                if mistakes:
                    st.markdown("### ⚠️ Areas to Review")
                    for mistake in mistakes:
                        st.write(f"• {mistake}")

                problem_analysis = ai_result.get("problem_analysis", [])
                if problem_analysis:
                    st.markdown("### 📊 Problem Analysis")
                    for problem in problem_analysis:
                        number = safe_text(problem.get("problem"))
                        result_text = safe_text(problem.get("result"))
                        explanation = safe_text(problem.get("explanation"))
                        with st.expander(f"Problem {number} — {result_text}"):
                            st.write(explanation)

                ai_feedback = safe_text(ai_result.get("feedback"))
                if ai_feedback:
                    st.markdown("### 📝 Suggested Teacher Feedback")
                    st.info(ai_feedback)

                ai_reasoning = safe_text(ai_result.get("reasoning"))
                if ai_reasoning:
                    with st.expander("🔎 Why Gemini Suggested This Grade"):
                        st.write(ai_reasoning)

                st.divider()
                st.caption("The AI suggestion will NOT automatically change the official grade.")

                valid_grades = ["A+", "A", "A-", "B+", "B", "B-", "C+", "C", "C-", "D", "F"]
                if ai_grade in valid_grades:
                    if st.button(
                        f"Use AI Suggested Grade ({ai_grade})",
                        key=f"ai_grader_use_grade_homework_{int(selected_id)}",
                    ):
                        st.session_state[f"grade_select_{int(selected_id)}"] = ai_grade
                        st.success(f"AI grade {ai_grade} loaded into the Grade field below.")
                        st.rerun()

                if ai_feedback:
                    if st.button(
                        "Use AI Suggested Feedback",
                        key=f"ai_grader_use_feedback_homework_{int(selected_id)}",
                    ):
                        st.session_state[f"feedback_{int(selected_id)}"] = ai_feedback
                        st.success("AI feedback loaded into the Teacher Feedback field below.")
                        st.rerun()
        else:
            st.info("AI review is available after the student has submitted a homework file.")

        # ----------------------------------------------------
        # ARCHIVE
        # ----------------------------------------------------
        st.divider()
        if st.button("📦 Archive Homework", key=f"archive_homework_{selected_id}"):
            assignment_resources = get_homework_resources(
                selected_id,
                legacy_file=selected["assignment_file"],
                legacy_link=selected["file_link"],
            )
            for resource in assignment_resources:
                if resource["type"] == "file":
                    delete_homework_file(resource["path"])

            # Keep Drive links with the archived academic record, but remove
            # uploaded assignment objects and their resource rows as before.
            execute(
                "DELETE FROM homework_resources WHERE homework_id = %s AND resource_type = 'file'",
                (int(selected_id),),
            )

            if safe_text(selected["student_file"]):
                delete_homework_file(selected["student_file"])

            execute(
                """
                UPDATE homework
                SET archived = 1,
                    assignment_file = NULL,
                    student_file = NULL,
                    deleted_assignment_file = 1,
                    deleted_student_file = 1,
                    status = 'Archived',
                    archived_at = CURRENT_TIMESTAMP
                WHERE id = %s
                """,
                (int(selected_id),),
            )
            clear_caches()
            st.success("📦 Homework archived. Academic record preserved.")
            st.rerun()

        # ----------------------------------------------------
        # GRADE & FEEDBACK
        # ----------------------------------------------------
        if st.session_state.get("grade_feedback_saved") == int(selected_id):
            st.success("✅ Grade and teacher feedback saved successfully.")
            del st.session_state["grade_feedback_saved"]

        st.divider()
        st.subheader("📝 Grade & Teacher Feedback")

        grade_options = ["", "A+", "A", "A-", "B+", "B", "B-", "C+", "C", "C-", "D", "F"]

        current_grade = safe_text(selected["grade"])
        if current_grade not in grade_options:
            current_grade = ""

        grade_key = f"grade_select_{int(selected_id)}"
        if grade_key not in st.session_state:
            st.session_state[grade_key] = current_grade

        grade = st.selectbox("Letter Grade", grade_options, key=grade_key)

        current_feedback = safe_text(selected["teacher_feedback"])
        feedback_key = f"feedback_{int(selected_id)}"
        if feedback_key not in st.session_state:
            st.session_state[feedback_key] = current_feedback

        feedback = st.text_area("Teacher Feedback", key=feedback_key)

        if st.button("💾 Save Grade & Feedback", key=f"save_grade_{selected_id}"):
            execute(
                """
                UPDATE homework
                SET teacher_feedback = %s,
                    grade = %s,
                    status = 'Reviewed',
                    reviewed_at = CURRENT_TIMESTAMP
                WHERE id = %s
                """,
                (feedback.strip(), grade, int(selected_id)),
            )
            clear_caches()
            st.session_state["grade_feedback_saved"] = int(selected_id)
            st.rerun()

    # ========================================================
    # TAB 3 — ARCHIVED HOMEWORK
    # ========================================================
    with tab3:
        archived_homework()


# ============================================================
# STUDENT HOMEWORK PORTAL
# ============================================================

def student_homework():
    ensure_homework_schema()

    user = st.session_state.get("user", {})
    student_id = user.get("student_id")

    if student_id is None:
        st.error("Unable to determine the logged-in student.")
        return

    student_id = int(student_id)
    st.header("📚 My Homework")

    # --------------------------------------------------------
    # COURSE SELECTION
    # --------------------------------------------------------
    courses = user.get("courses") or get_student_courses(student_id)
    courses = list(dict.fromkeys([safe_text(c) for c in courses if safe_text(c)]))

    selected_course = safe_text(user.get("selected_course"))

    if len(courses) > 1:
        # Use the login-selected course when valid; otherwise let the student choose.
        current_index = courses.index(selected_course) if selected_course in courses else 0
        selected_course = st.selectbox(
            "📚 Course",
            courses,
            index=current_index,
            key="student_homework_course",
        )
        st.session_state.user["selected_course"] = selected_course
    elif len(courses) == 1:
        selected_course = courses[0]
        st.session_state.user["selected_course"] = selected_course

    # --------------------------------------------------------
    # IMPORTANT: FILTER HOMEWORK BY BOTH STUDENT AND COURSE
    # --------------------------------------------------------
    if selected_course:
        homework = query_dataframe(
            """
            SELECT
                id,
                title,
                description,
                course,
                curriculum_topic,
                assigned_date,
                due_date,
                priority,
                assignment_file,
                file_link,
                student_file,
                comment,
                teacher_feedback,
                revision_request_message,
                grade,
                status,
                created_at,
                submitted_at,
                reviewed_at,
                deleted_assignment_file,
                deleted_student_file
            FROM homework
            WHERE student_id = %s
              AND course = %s
              AND archived = 0
            ORDER BY
                CASE
                    WHEN status = 'Assigned' THEN 0
                    WHEN status = 'Revision Requested' THEN 1
                    WHEN status = 'Resubmitted' THEN 2
                    WHEN status = 'Submitted' THEN 3
                    WHEN status = 'Reviewed' THEN 4
                    ELSE 5
                END,
                due_date ASC NULLS LAST,
                created_at DESC
            """,
            (student_id, selected_course),
        )
    else:
        homework = query_dataframe(
            """
            SELECT
                id,
                title,
                description,
                course,
                curriculum_topic,
                assigned_date,
                due_date,
                priority,
                assignment_file,
                file_link,
                student_file,
                comment,
                teacher_feedback,
                revision_request_message,
                grade,
                status,
                created_at,
                submitted_at,
                reviewed_at,
                deleted_assignment_file,
                deleted_student_file
            FROM homework
            WHERE student_id = %s
              AND archived = 0
            ORDER BY
                CASE
                    WHEN status = 'Assigned' THEN 0
                    WHEN status = 'Revision Requested' THEN 1
                    WHEN status = 'Resubmitted' THEN 2
                    WHEN status = 'Submitted' THEN 3
                    WHEN status = 'Reviewed' THEN 4
                    ELSE 5
                END,
                due_date ASC NULLS LAST,
                created_at DESC
            """,
            (student_id,),
        )

    if homework.empty:
        if selected_course:
            st.info(f"🎉 You currently have no homework for {selected_course}.")
        else:
            st.info("🎉 You currently have no homework assignments.")
        return

    st.subheader("Select Homework")

    homework_options = []
    for _, row in homework.iterrows():
        title = safe_text(row["title"]) or f"Homework #{row['id']}"
        status = safe_text(row["status"]) or "Assigned"
        due = safe_text(row["due_date"]) or "No due date"
        course = safe_text(row["course"])
        course_text = f" | {course}" if course else ""
        homework_options.append(f"{title}{course_text} | Due: {due} | {status}")

    selected_option = st.selectbox(
        "Homework Assignment",
        homework_options,
        key="student_homework_selector",
    )
    selected = homework.iloc[homework_options.index(selected_option)]
    selected_id = int(selected["id"])

    if st.session_state.get("homework_submission_success") == selected_id:
        st.success("✅ Homework submitted successfully!")
        del st.session_state["homework_submission_success"]

    title = safe_text(selected["title"]) or f"Homework #{selected_id}"
    st.title(f"📘 {title}")

    if safe_text(selected["course"]):
        st.caption(f"📚 Course: **{safe_text(selected['course'])}**")

    status = safe_text(selected["status"]) or "Assigned"
    grade = selected["grade"]
    display_status = "Graded" if status == "Reviewed" else status

    c1, c2, c3 = st.columns(3)
    with c1:
        st.metric("Status", display_status)
    with c2:
        due_display = safe_text(selected["due_date"]) or "No due date"
        st.metric("Due Date", due_display)
    with c3:
        st.metric(
            "Grade",
            safe_text(grade) if safe_text(grade) else "Not graded",
        )

    # --------------------------------------------------------
    # ASSIGNMENT INFORMATION
    # --------------------------------------------------------
    st.divider()
    st.subheader("📋 Assignment Information")

    col1, col2 = st.columns(2)
    with col1:
        topic = safe_text(selected["curriculum_topic"])
        st.write("**📚 Curriculum Topic:**", topic or "Not specified")
        st.write("**📅 Assigned:**", safe_text(selected["assigned_date"]) or "Not specified")
    with col2:
        st.write("**⚡ Priority:**", safe_text(selected["priority"]) or "Normal")
        st.write("**⏰ Due:**", safe_text(selected["due_date"]) or "No due date")

    instructions = safe_text(selected["comment"])
    description = safe_text(selected["description"])
    if instructions:
        st.subheader("📝 Instructions")
        st.info(instructions)
    elif description:
        st.subheader("📝 Instructions")
        st.info(description)

    # --------------------------------------------------------
    # AI LEARNING REFERENCE
    # --------------------------------------------------------
    st.divider()
    st.markdown("### 📖 Need Help With This Topic?")
    st.caption(
        "Get a short explanation, worked example, common mistakes, and an interactive visualization when appropriate."
    )

    if st.button(
        "✨ Learn This Topic",
        key=f"learn_topic_homework_{selected_id}",
        type="primary",
    ):
        with st.spinner("🤖 Creating your topic reference..."):
            from modules.ai_learning_reference import generate_learning_reference

            student_info = query_dataframe(
                "SELECT grade FROM students WHERE id = %s LIMIT 1",
                (student_id,),
            )
            student_grade = safe_text(student_info.iloc[0]["grade"]) if not student_info.empty else ""

            result = generate_learning_reference(
                curriculum_topic=safe_text(selected["curriculum_topic"]),
                homework_title=title,
                instructions=instructions,
                student_grade=student_grade,
            )

        if result.get("success"):
            st.session_state[f"learning_reference_{selected_id}"] = result
            st.success("✅ Topic reference created.")
        else:
            st.error(result.get("error", "Unable to create topic reference."))

    learning_reference = st.session_state.get(f"learning_reference_{selected_id}")
    if learning_reference:
        from modules.ai_learning_reference import display_learning_reference
        with st.container(border=True):
            display_learning_reference(learning_reference)

    # --------------------------------------------------------
    # ORIGINAL ASSIGNMENT
    # --------------------------------------------------------
    st.divider()
    st.subheader("📄 Original Assignment")

    assignment_file = selected["assignment_file"]
    assignment_link = selected["file_link"]
    deleted_assignment = (
        int(selected["deleted_assignment_file"] or 0)
        if pd.notna(selected["deleted_assignment_file"])
        else 0
    )

    display_homework_resources(
        homework_id=selected_id,
        legacy_file=assignment_file,
        legacy_link=assignment_link,
        deleted=(deleted_assignment == 1),
        key_prefix="student_assignment_resource",
    )

    revision_request_message = safe_text(selected.get("revision_request_message", ""))
    if status == "Revision Requested":
        st.warning(
            revision_request_message
            or "Your teacher requested a new submission. Please upload a clearer or corrected file."
        )

    # --------------------------------------------------------
    # MY SUBMISSION
    # --------------------------------------------------------
    st.divider()
    st.subheader("📤 My Submission")

    student_file = selected["student_file"]
    deleted_student = (
        int(selected["deleted_student_file"] or 0)
        if pd.notna(selected["deleted_student_file"])
        else 0
    )

    if deleted_student == 1:
        st.warning("Your submitted homework file has been deleted.")
    elif safe_text(student_file):
        student_url = get_homework_file_url(student_file)
        if student_url:
            st.success("✅ Your completed homework has been submitted.")
            st.caption(f"Uploaded file: {safe_text(student_file).rsplit('/', 1)[-1]}")
            st.link_button("📥 View / Download My Submission", student_url)
            st.caption(
                "You can remove or replace your submission if the file is incorrect or the image quality is insufficient."
            )
        else:
            st.error("Unable to create a Supabase Storage link for your submission.")
    else:
        if status == "Reviewed":
            st.info("Your homework has been reviewed.")
        else:
            st.info("You have not submitted this homework yet.")

    # --------------------------------------------------------
    # UPLOAD / REPLACE / REMOVE COMPLETED HOMEWORK
    # --------------------------------------------------------
    if status != "Reviewed":
        st.divider()
        st.subheader("📤 Submit Completed Homework")

        existing_submission = safe_text(selected["student_file"])

        if status == "Revision Requested":
            st.info("Upload a clearer or corrected version below. Your previous file remains available until the replacement is saved.")
        elif existing_submission:
            st.info(
                "Your homework has already been submitted. You can replace it if you need to correct the file."
            )

        # Change the uploader key after each successful action so Streamlit
        # clears the old selection and the student can choose a fresh file.
        upload_version_key = f"student_upload_version_{selected_id}"
        upload_version = int(st.session_state.get(upload_version_key, 0))
        uploader_key = f"student_upload_{selected_id}_{upload_version}"

        uploads = st.file_uploader(
            "Select Homework Files",
            type=["pdf", "jpg", "jpeg", "png"],
            accept_multiple_files=True,
            key=uploader_key,
        )

        if existing_submission:
            confirm_replace = st.checkbox(
                "I want to replace my previous submission with the new files.",
                key=f"confirm_replace_{selected_id}_{upload_version}",
            )
        else:
            confirm_replace = True

        submit_label = "Replace Submission" if existing_submission else "Submit Homework"
        if st.button(submit_label, key=f"submit_homework_{selected_id}_{upload_version}"):
            if existing_submission and not confirm_replace:
                st.error("Please confirm that you want to replace your previous submission.")
                st.stop()

            if not uploads:
                st.warning("Please select at least one file.")
                st.stop()

            new_storage_path = None
            try:
                with st.spinner("Combining files and uploading PDF..."):
                    merged_pdf = merge_homework_files(uploads)
                    supabase = get_supabase()
                    unique_id = uuid.uuid4().hex[:10]
                    new_storage_path = (
                        f"submissions/student_{student_id}/"
                        f"homework_{selected_id}_{unique_id}.pdf"
                    )

                    # Upload the replacement FIRST. The current submission
                    # remains untouched unless this upload and DB update succeed.
                    supabase.storage.from_("homework-files").upload(
                        path=new_storage_path,
                        file=merged_pdf,
                        file_options={"content-type": "application/pdf"},
                    )

                    try:
                        execute(
                            """
                            UPDATE homework
                            SET student_file = %s,
                                status = %s,
                                submitted_at = CURRENT_TIMESTAMP,
                                revision_request_message = NULL,
                                deleted_student_file = 0
                            WHERE id = %s
                              AND student_id = %s
                            """,
                            (
                                new_storage_path,
                                "Resubmitted" if status == "Revision Requested" else "Submitted",
                                selected_id,
                                student_id,
                            ),
                        )
                    except Exception:
                        # If the database update fails, remove only the newly
                        # uploaded object and preserve the previous submission.
                        delete_homework_file(new_storage_path)
                        raise

                # Delete the old file only after the database points to the new one.
                if existing_submission:
                    if not delete_homework_file(existing_submission):
                        st.warning(
                            "Your new submission was saved, but the previous file could not be removed from storage."
                        )

                st.session_state[upload_version_key] = upload_version + 1
                clear_caches()
                st.session_state["homework_submission_success"] = selected_id
                st.success("✅ Homework uploaded successfully.")
                st.rerun()

            except Exception as e:
                if new_storage_path:
                    # Safe cleanup attempt; the currently saved old file is not touched.
                    try:
                        delete_homework_file(new_storage_path)
                    except Exception:
                        pass
                st.error("❌ Your homework could not be uploaded. Your previous submission has been preserved.")
                st.exception(e)

        # Students may undo an ungraded submission. This is hidden after grading.
        if existing_submission:
            st.divider()
            confirm_remove = st.checkbox(
                "I understand that removing my submission will withdraw the uploaded file.",
                key=f"confirm_remove_submission_{selected_id}",
            )
            if st.button(
                "🗑 Remove My Submitted File",
                key=f"remove_submission_{selected_id}",
            ):
                if not confirm_remove:
                    st.warning("Please confirm before removing your submission.")
                    st.stop()

                try:
                    execute(
                        """
                        UPDATE homework
                        SET student_file = NULL,
                            status = 'Assigned',
                            submitted_at = NULL,
                            deleted_student_file = 1
                        WHERE id = %s
                          AND student_id = %s
                        """,
                        (selected_id, student_id),
                    )
                    delete_homework_file(existing_submission)
                    st.session_state[upload_version_key] = upload_version + 1
                    clear_caches()
                    st.success("Your submission was removed. You can upload a new file whenever you are ready.")
                    st.rerun()
                except Exception as e:
                    st.error("Unable to remove your submission.")
                    st.exception(e)

    # --------------------------------------------------------
    # TEACHER FEEDBACK
    # --------------------------------------------------------
    if safe_text(selected["teacher_feedback"]):
        st.divider()
        st.subheader("👩‍🏫 Teacher Feedback")
        st.success(safe_text(selected["teacher_feedback"]))

    # --------------------------------------------------------
    # GRADE
    # --------------------------------------------------------
    if safe_text(grade):
        st.divider()
        st.subheader("🏆 Your Grade")
        st.success(f"Grade: **{safe_text(grade)}**")