import os
import re
import uuid
import mimetypes

import streamlit as st

from database import query_dataframe, execute
from supabase_client import get_supabase


# ==========================================================
# CONFIGURATION
# ==========================================================

# Reuse the existing private Supabase Storage bucket used by
# the tutoring portal's homework files.
CURRICULUM_STORAGE_BUCKET = "homework-files"


ALL_TRACKS = [
    "1st Grade General Math",
    "2nd Grade General Math",
    "3rd Grade General Math",
    "4th Grade General Math",
    "5th Grade General Math",
    "6th Grade Pre-Algebra",
    "7th Grade Algebra I",
    "8th Grade Algebra II",
    "6th Grade Geometry",
    "7th Grade Geometry",
    "8th Grade Geometry",
    "9th Grade Pre-Calculus",
    "10th Grade Calculus A",
    "11th Grade Calculus BC",
    "12th Grade Advanced Math / Stats",
    "Trigonometry Module",
    "SAT/ACT Test Prep",
]


# ==========================================================
# DATABASE SCHEMA
# ==========================================================

def ensure_curriculum_schema():
    """Ensure the curriculum fields and resource table exist."""

    try:
        execute(
            """
            ALTER TABLE students
            ADD COLUMN IF NOT EXISTS curriculum_track
            TEXT DEFAULT '1st Grade General Math'
            """
        )
    except Exception:
        pass

    try:
        execute(
            """
            CREATE TABLE IF NOT EXISTS curriculum_resources (
                id SERIAL PRIMARY KEY,
                grade_track TEXT NOT NULL,
                resource_title TEXT NOT NULL,
                resource_type TEXT NOT NULL,
                direct_url TEXT,
                file_path TEXT,
                teacher_comment TEXT
            )
            """
        )
    except Exception:
        pass


# ==========================================================
# GENERAL HELPERS
# ==========================================================

def sanitize_url(url: str) -> str:
    """Ensure URLs have a valid protocol for st.link_button."""

    if not url:
        return ""

    clean_url = url.strip()

    if clean_url and not clean_url.startswith(("http://", "https://")):
        return f"https://{clean_url}"

    return clean_url


def safe_filename(filename: str) -> str:
    """Keep only a safe filename, without changing its extension."""

    filename = os.path.basename(str(filename or "").strip())
    filename = re.sub(r"[^A-Za-z0-9._-]+", "_", filename)
    return filename or "curriculum_resource"


def normalize_storage_path(file_path):
    """
    Return the object path expected by Supabase Storage.

    New curriculum resources are stored as:
        curriculum/<track>/<unique_filename>

    Older homework-files bucket prefixes are also handled.
    """

    if file_path is None:
        return None

    path = str(file_path).strip()

    if not path:
        return None

    if path.startswith(f"{CURRICULUM_STORAGE_BUCKET}/"):
        path = path[len(CURRICULUM_STORAGE_BUCKET) + 1:]

    if "/storage/v1/object/" in path:
        path = path.split("/storage/v1/object/", 1)[1]

        for prefix in ("public/", "sign/", "authenticated/"):
            if path.startswith(prefix):
                path = path[len(prefix):]
                break

        if path.startswith(f"{CURRICULUM_STORAGE_BUCKET}/"):
            path = path[len(CURRICULUM_STORAGE_BUCKET) + 1:]

    if path.startswith("http") and f"{CURRICULUM_STORAGE_BUCKET}/" in path:
        path = path.split(f"{CURRICULUM_STORAGE_BUCKET}/", 1)[1]

    return path.strip("/")


# ==========================================================
# SUPABASE STORAGE HELPERS
# ==========================================================

def upload_curriculum_file(uploaded_file, track):
    """
    Upload a curriculum resource to the existing private
    homework-files Supabase Storage bucket.

    Returns the Storage object path to save in curriculum_resources.
    Returns None if upload fails.
    """

    if uploaded_file is None:
        return None

    try:
        supabase = get_supabase()

        original_name = safe_filename(uploaded_file.name)
        track_folder = re.sub(r"[^A-Za-z0-9_-]+", "_", track).strip("_")
        unique_name = f"{uuid.uuid4().hex}_{original_name}"
        storage_path = f"curriculum/{track_folder}/{unique_name}"

        file_bytes = uploaded_file.getvalue()

        content_type = (
            getattr(uploaded_file, "type", None)
            or mimetypes.guess_type(original_name)[0]
            or "application/octet-stream"
        )

        supabase.storage.from_(CURRICULUM_STORAGE_BUCKET).upload(
            storage_path,
            file_bytes,
            {
                "content-type": content_type,
                "upsert": "false",
            },
        )

        return storage_path

    except Exception as e:
        st.error(f"Unable to upload curriculum file to Supabase Storage: {e}")
        return None



def download_curriculum_file(file_path):
    """
    Download curriculum files from Supabase Storage.

    Old local filesystem paths are not treated as Supabase paths.
    """

    if not file_path:
        return None

    path_text = str(file_path).strip()

    if not path_text:
        return None

    # Legacy local paths cannot be recovered from Streamlit Cloud.
    if path_text.startswith("uploads/"):
        st.warning(
            "This is an older locally stored file. "
            "Please upload the original document again to restore it."
        )
        return None

    # Support files that still exist locally.
    if os.path.isfile(path_text):
        try:
            with open(path_text, "rb") as file:
                return file.read()
        except OSError:
            return None

    storage_path = normalize_storage_path(path_text)

    if not storage_path:
        return None

    try:
        supabase = get_supabase()

        file_bytes = (
            supabase
            .storage
            .from_(CURRICULUM_STORAGE_BUCKET)
            .download(storage_path)
        )

        return file_bytes if file_bytes else None

    except Exception as e:
        st.error(f"Unable to download curriculum file: {e}")
        return None



def delete_curriculum_file(file_path):
    """
    Delete a curriculum file from Supabase Storage.

    Returns True when there is no file or deletion succeeds.
    """

    if not file_path:
        return True

    path_text = str(file_path).strip()

    # Backward compatibility for a legacy local file, if present.
    if os.path.isfile(path_text):
        try:
            os.remove(path_text)
            return True
        except OSError as e:
            st.error(f"Unable to delete the old local curriculum file: {e}")
            return False

    storage_path = normalize_storage_path(path_text)

    if not storage_path:
        return True

    try:
        supabase = get_supabase()

        supabase.storage.from_(
            CURRICULUM_STORAGE_BUCKET
        ).remove([storage_path])

        return True

    except Exception as e:
        st.error(f"Unable to delete curriculum file from Supabase Storage: {e}")
        return False


def get_resource_download_name(file_path, resource_title):
    """Create a sensible download filename from the stored object path."""

    if file_path:
        path_text = str(file_path).strip()

        if os.path.isfile(path_text):
            return os.path.basename(path_text)

        storage_path = normalize_storage_path(path_text)
        if storage_path:
            return os.path.basename(storage_path)

    return safe_filename(resource_title)


# ==========================================================
# RESOURCE DOWNLOAD UI
# ==========================================================

def show_resource_download(file_path, resource_title, button_key, button_label):
    """Render a download button for either a legacy local file or Storage file."""

    if not file_path:
        return

    file_bytes = download_curriculum_file(file_path)

    if file_bytes is None:
        st.caption("The stored file is unavailable. The resource link may still be accessible.")
        return

    st.download_button(
        button_label,
        data=file_bytes,
        file_name=get_resource_download_name(file_path, resource_title),
        key=button_key,
        use_container_width=True,
    )


# ==========================================================
# LIVE CURRICULUM BOARD
# ==========================================================

def curriculum_management():

    st.header("📚 Live Curriculum Board & Resource Vault")
    st.caption("Manage curriculum tracks, resources, and student academic pathways.")

    ensure_curriculum_schema()

    board_tab, resource_tab = st.tabs(
        [
            "📊 Curriculum Board",
            "📂 Resource Library",
        ]
    )

    # ==========================================
    # TAB 1: CURRICULUM BOARD
    # ==========================================

    with board_tab:

        students = query_dataframe(
            """
            SELECT
                id,
                first_name || ' ' || last_name AS student_name,
                grade,
                subject,
                COALESCE(
                    curriculum_track,
                    '1st Grade General Math'
                ) AS current_track
            FROM students
            WHERE COALESCE(archived, 0) = 0
            ORDER BY last_name, first_name
            """
        )

        if students.empty:
            st.info("No students found in system.")

        else:
            for _, student in students.iterrows():

                student_id = int(student["id"])

                with st.container(border=True):

                    col1, col2 = st.columns([2, 1])

                    with col1:
                        st.subheader(f"👤 {student['student_name']}")
                        st.write(f"**Grade:** {student['grade'] or 'N/A'}")
                        st.write(f"**Subject:** {student['subject'] or 'N/A'}")

                    with col2:

                        current_track = student["current_track"]

                        default_index = (
                            ALL_TRACKS.index(current_track)
                            if current_track in ALL_TRACKS
                            else 0
                        )

                        selected_track = st.selectbox(
                            "Curriculum Track",
                            ALL_TRACKS,
                            index=default_index,
                            key=f"track_select_{student_id}",
                        )

                        if st.button(
                            "💾 Save Track Update",
                            key=f"save_track_{student_id}",
                        ):

                            execute(
                                """
                                UPDATE students
                                SET curriculum_track = %s
                                WHERE id = %s
                                """,
                                (selected_track, student_id),
                            )

                            st.cache_data.clear()
                            st.success(f"Updated track to '{selected_track}'!")
                            st.rerun()

                    # Material Viewer Expander

                    with st.expander(
                        f"📖 View Assigned Materials for {selected_track}"
                    ):

                        resources = query_dataframe(
                            """
                            SELECT
                                id,
                                resource_title,
                                resource_type,
                                direct_url,
                                file_path,
                                teacher_comment
                            FROM curriculum_resources
                            WHERE grade_track = %s
                            ORDER BY id DESC
                            """,
                            (selected_track,),
                        )

                        if resources.empty:
                            st.caption(
                                "No resources linked to this curriculum track yet."
                            )

                        else:
                            for _, res in resources.iterrows():

                                st.markdown(f"#### 📘 {res['resource_title']}")
                                st.caption(f"**Type:** {res['resource_type']}")

                                if res["teacher_comment"]:
                                    st.info(f"**Notes:** {res['teacher_comment']}")

                                col_btn1, col_btn2 = st.columns(2)

                                resource_url = res.get("direct_url")
                                
                                if isinstance(resource_url, str) and resource_url.strip():
                                    clean_url = sanitize_url(resource_url)
                                
                                    if clean_url:
                                        import html
                                
                                        st.markdown(
                                            f'<a href="{html.escape(clean_url, quote=True)}" '
                                            f'target="_blank" rel="noopener noreferrer">'
                                            '🔗 Open Resource Link</a>',
                                            unsafe_allow_html=True,
                                        )

                                if res["file_path"]:
                                    with col_btn2:
                                        show_resource_download(
                                            res["file_path"],
                                            res["resource_title"],
                                            f"dl_board_{student_id}_{res['id']}",
                                            "📥 Download Document",
                                        )

    # ==========================================
    # TAB 2: RESOURCE LIBRARY
    # ==========================================

    with resource_tab:

        st.subheader("Add Curriculum Resource")

        with st.form("resource_form", clear_on_submit=True):

            track = st.selectbox("Grade Track", ALL_TRACKS)

            title = st.text_input(
                "Resource Title",
                placeholder="e.g., Polynomial Long Division Worksheet",
            )

            resource_type = st.selectbox(
                "Type",
                [
                    "Worksheet",
                    "PDF Document",
                    "Google Drive",
                    "Video Lesson",
                    "External Website",
                    "Other",
                ],
            )

            uploaded_file = st.file_uploader(
                "Upload File (Optional)",
                type=["pdf", "png", "jpg", "docx", "xlsx"],
                key="curriculum_file_upload",
            )

            url = st.text_input(
                "Resource URL (Optional)",
                placeholder="https://drive.google.com/...",
            )

            comment = st.text_area("Teacher Notes & Instructions")

            submit = st.form_submit_button(
                "➕ Save Resource to Vault",
                type="primary",
            )

            if submit:

                if not title.strip():
                    st.error("Please enter a resource title.")

                else:

                    cleaned_url = sanitize_url(url)
                    saved_file_path = None

                    # Upload file to persistent Supabase Storage.

                    if uploaded_file is not None:

                        saved_file_path = upload_curriculum_file(
                            uploaded_file,
                            track,
                        )

                        # Do not create a database record that points
                        # to a file which failed to upload.
                        if not saved_file_path:
                            st.error(
                                "The resource was not saved because "
                                "its file could not be uploaded."
                            )
                            st.stop()

                    try:

                        execute(
                            """
                            INSERT INTO curriculum_resources (
                                grade_track,
                                resource_title,
                                resource_type,
                                direct_url,
                                file_path,
                                teacher_comment
                            )
                            VALUES (%s, %s, %s, %s, %s, %s)
                            """,
                            (
                                track,
                                title.strip(),
                                resource_type,
                                cleaned_url if cleaned_url else None,
                                saved_file_path,
                                comment.strip() if comment else None,
                            ),
                        )

                    except Exception as e:

                        # Avoid leaving an orphaned Storage object
                        # if the database insert fails.
                        if saved_file_path:
                            delete_curriculum_file(saved_file_path)

                        st.error(f"Unable to save curriculum resource: {e}")
                        st.stop()

                    st.cache_data.clear()
                    st.success(
                        f"Resource '{title.strip()}' saved to {track}!"
                    )
                    st.rerun()

        st.divider()

        # ==========================================
        # CURRICULUM ASSET INDEX
        # ==========================================

        st.subheader("Curriculum Asset Index")

        resources = query_dataframe(
            """
            SELECT
                id,
                grade_track,
                resource_title,
                resource_type,
                direct_url,
                file_path,
                teacher_comment
            FROM curriculum_resources
            ORDER BY grade_track, resource_title
            """
        )

        if resources.empty:
            st.info("No curriculum resources available in the library.")

        else:
            for _, res in resources.iterrows():

                res_id = int(res["id"])

                with st.expander(
                    f"📂 [{res['grade_track']}] {res['resource_title']}"
                ):

                    st.write(f"**Type:** {res['resource_type']}")

                    if res["teacher_comment"]:
                        st.caption(f"**Teacher Notes:** {res['teacher_comment']}")

                    col_a, col_b, col_c = st.columns([2, 2, 1])

                    with col_a:
                        resource_url = res.get("direct_url")
                    
                        if isinstance(resource_url, str) and resource_url.strip():
                            clean_url = sanitize_url(resource_url)
                    
                            if clean_url:
                                import html
                    
                                st.markdown(
                                    f'<a href="{html.escape(clean_url, quote=True)}" '
                                    f'target="_blank" rel="noopener noreferrer">'
                                    '🔗 Open Web Link</a>',
                                    unsafe_allow_html=True,
                                )

                    with col_b:
                        if res["file_path"]:
                            show_resource_download(
                                res["file_path"],
                                res["resource_title"],
                                f"vault_dl_{res_id}",
                                "📥 Download PDF",
                            )

                    with col_c:

                        if st.button(
                            "🗑️ Delete",
                            key=f"del_res_{res_id}",
                        ):

                            # Delete the Storage object first.
                            # If that fails, keep the database row
                            # so the resource is not silently orphaned.
                            if delete_curriculum_file(res["file_path"]):

                                execute(
                                    """
                                    DELETE FROM curriculum_resources
                                    WHERE id = %s
                                    """,
                                    (res_id,),
                                )

                                st.cache_data.clear()
                                st.success("Resource removed.")
                                st.rerun()
