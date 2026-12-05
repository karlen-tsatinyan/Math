import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from database import query_dataframe, execute


# ==========================================================
# SETTINGS
# ==========================================================

REMEMBER_ME_DAYS = 30

PASSWORD_HASH_ITERATIONS = 600_000

PASSWORD_HASH_ALGORITHM = "pbkdf2_sha256"


# ==========================================================
# PASSWORD HASHING
# ==========================================================

def hash_password(password):
    """
    Securely hash a password using PBKDF2-HMAC-SHA256.

    Each password receives a unique random salt.
    """

    salt = secrets.token_hex(16)

    password_hash = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        PASSWORD_HASH_ITERATIONS,
    ).hex()

    return (
        f"{PASSWORD_HASH_ALGORITHM}$"
        f"{PASSWORD_HASH_ITERATIONS}$"
        f"{salt}$"
        f"{password_hash}"
    )


# ==========================================================
# VERIFY PASSWORD
# ==========================================================

def verify_password(password, stored_password):
    """
    Verify either:
    1. A modern PBKDF2 password hash.
    2. An existing legacy plaintext password.

    Returns True or False.
    """

    if password is None or stored_password is None:
        return False

    password = str(password)
    stored_password = str(stored_password)

    # ------------------------------------------------------
    # MODERN HASH
    # ------------------------------------------------------

    if stored_password.startswith(
        PASSWORD_HASH_ALGORITHM + "$"
    ):

        try:

            algorithm, iterations, salt, expected_hash = (
                stored_password.split("$")
            )

            if algorithm != PASSWORD_HASH_ALGORITHM:
                return False

            iterations = int(iterations)

            if not 100_000 <= iterations <= 2_000_000:
                return False

            calculated_hash = hashlib.pbkdf2_hmac(
                "sha256",
                password.encode("utf-8"),
                salt.encode("utf-8"),
                iterations,
            ).hex()

            return hmac.compare_digest(
                calculated_hash,
                expected_hash,
            )

        except (ValueError, TypeError):
            return False

    # ------------------------------------------------------
    # LEGACY PLAINTEXT PASSWORD
    # ------------------------------------------------------

    return hmac.compare_digest(
        password,
        stored_password,
    )


# ==========================================================
# INTERNAL TOKEN HASH
# ==========================================================

def _hash_token(token):

    if not token:
        return None

    return hashlib.sha256(
        str(token).encode("utf-8")
    ).hexdigest()


# ==========================================================
# BUILD USER
# ==========================================================

def _build_user(username, role, student_id):

    user = {
        "username": username,
        "role": role,
        "student_id": student_id,
    }

    # ------------------------------------------------------
    # ADMIN
    # ------------------------------------------------------

    if role == "admin":

        user["courses"] = []
        user["selected_course"] = None

        return user

    # ------------------------------------------------------
    # STUDENT WITHOUT ID
    # ------------------------------------------------------

    if student_id is None:

        user["courses"] = []
        user["selected_course"] = None

        return user

    # ------------------------------------------------------
    # GET STUDENT COURSES
    # ------------------------------------------------------

    course_query = """
        SELECT subject
        FROM students
        WHERE id = %s
          AND COALESCE(archived, 0) = 0
        LIMIT 1
    """

    student_result = query_dataframe(
        course_query,
        (student_id,)
    )

    courses = []

    if not student_result.empty:

        subject = student_result.iloc[0]["subject"]

        if subject is not None:

            subject_text = str(subject).strip()

            if subject_text.lower() not in {
                "",
                "nan",
                "none",
                "null",
            }:

                courses = [
                    course.strip()
                    for course in subject_text.split(",")
                    if course.strip()
                    and course.strip().lower() not in {
                        "nan",
                        "none",
                        "null",
                    }
                ]

    # ------------------------------------------------------
    # REMOVE DUPLICATES
    # ------------------------------------------------------

    courses = list(dict.fromkeys(courses))

    user["courses"] = courses

    # ------------------------------------------------------
    # AUTOMATIC COURSE SELECTION
    # ------------------------------------------------------

    user["selected_course"] = (
        courses[0] if len(courses) == 1 else None
    )

    return user


# ==========================================================
# NORMAL LOGIN
# ==========================================================

def login(username, password):

    if username is None or not password:
        return None

    username = str(username).strip()

    if not username:
        return None

    # ------------------------------------------------------
    # FIND USER
    # ------------------------------------------------------

    result = query_dataframe(
        """
        SELECT
            u.username,
            u.role,
            u.student_id,
            u.password
        FROM users u
        WHERE LOWER(TRIM(u.username))
                = LOWER(TRIM(%s))
        LIMIT 1
        """,
        (username,)
    )

    if result.empty:
        return None

    row = result.iloc[0]

    stored_password = row["password"]

    # ------------------------------------------------------
    # VERIFY PASSWORD
    # ------------------------------------------------------

    if not verify_password(
        password,
        stored_password
    ):
        return None

    # ------------------------------------------------------
    # AUTOMATICALLY UPGRADE LEGACY PASSWORD
    # ------------------------------------------------------

    if not str(stored_password).startswith(
        PASSWORD_HASH_ALGORITHM + "$"
    ):

        new_hash = hash_password(password)

        execute(
            """
            UPDATE users
            SET password = %s
            WHERE username = %s
              AND password = %s
            """,
            (
                new_hash,
                row["username"],
                stored_password,
            )
        )

    # ------------------------------------------------------
    # BUILD USER
    # ------------------------------------------------------

    return _build_user(
        username=row["username"],
        role=row["role"],
        student_id=row["student_id"],
    )


# ==========================================================
# CHANGE PASSWORD
# ==========================================================

def change_password(username, current_password, new_password):
    """
    Change password after verifying the current password.

    Existing Remember-Me tokens are deliberately preserved.
    """

    if not username:
        return False, "Invalid user."

    if not current_password or not new_password:
        return False, "Please complete all password fields."

    username = str(username).strip()

    # ------------------------------------------------------
    # PASSWORD LENGTH
    # ------------------------------------------------------

    if len(new_password) < 8:
        return False, "New password must contain at least 8 characters."

    if len(new_password) > 1024:
        return False, "New password is too long."

    # ------------------------------------------------------
    # GET CURRENT DATABASE PASSWORD
    # ------------------------------------------------------

    result = query_dataframe(
        """
        SELECT password
        FROM users
        WHERE LOWER(TRIM(username))
                = LOWER(TRIM(%s))
        LIMIT 1
        """,
        (username,)
    )

    if result.empty:
        return False, "User account was not found."

    stored_password = result.iloc[0]["password"]

    # ------------------------------------------------------
    # VERIFY CURRENT PASSWORD
    # ------------------------------------------------------

    if not verify_password(
        current_password,
        stored_password
    ):
        return False, "Current password is incorrect."

    # ------------------------------------------------------
    # PREVENT REUSING CURRENT PASSWORD
    # ------------------------------------------------------

    if verify_password(
        new_password,
        stored_password
    ):
        return False, "Your new password must be different."

    # ------------------------------------------------------
    # HASH NEW PASSWORD
    # ------------------------------------------------------

    new_hash = hash_password(new_password)

    # ------------------------------------------------------
    # UPDATE DATABASE
    # ------------------------------------------------------

    execute(
        """
        UPDATE users
        SET password = %s
        WHERE LOWER(TRIM(username))
                = LOWER(TRIM(%s))
          AND password = %s
        """,
        (
            new_hash,
            username,
            stored_password,
        )
    )

    # ------------------------------------------------------
    # SUCCESS
    # ------------------------------------------------------

    return True, "Your password has been changed successfully."


# ==========================================================
# CREATE REMEMBER-ME TOKEN
# ==========================================================

def create_login_token(user):

    if not user:
        return None

    username = user.get("username")

    if not username:
        return None

    username = str(username).strip()

    if not username:
        return None

    # ------------------------------------------------------
    # GENERATE SECURE RANDOM TOKEN
    # ------------------------------------------------------

    token = secrets.token_urlsafe(48)

    token_hash = _hash_token(token)

    # ------------------------------------------------------
    # EXPIRATION
    # ------------------------------------------------------

    expires_at = (
        datetime.now(timezone.utc).replace(tzinfo=None)
        + timedelta(days=REMEMBER_ME_DAYS)
    )

    # ------------------------------------------------------
    # REMOVE OLD EXPIRED / REVOKED TOKENS
    # ------------------------------------------------------

    try:

        execute(
            """
            DELETE FROM login_tokens
            WHERE username = %s
              AND (
                    expires_at <= CURRENT_TIMESTAMP
                    OR revoked_at IS NOT NULL
                  )
            """,
            (username,)
        )

    except Exception:
        pass

    # ------------------------------------------------------
    # INSERT NEW TOKEN
    # ------------------------------------------------------

    execute(
        """
        INSERT INTO login_tokens (
            username,
            token_hash,
            expires_at
        )
        VALUES (%s, %s, %s)
        """,
        (
            username,
            token_hash,
            expires_at,
        )
    )

    return token


# ==========================================================
# RESTORE USER FROM REMEMBER-ME TOKEN
# ==========================================================

def login_from_token(token):

    if not token:
        return None

    try:

        token = str(token).strip()

        if not token:
            return None

        token_hash = _hash_token(token)

        # --------------------------------------------------
        # VALIDATE TOKEN
        # --------------------------------------------------

        result = query_dataframe(
            """
            SELECT username
            FROM login_tokens
            WHERE token_hash = %s
              AND revoked_at IS NULL
              AND expires_at > CURRENT_TIMESTAMP
            LIMIT 1
            """,
            (token_hash,)
        )

        if result.empty:
            return None

        username = result.iloc[0]["username"]

        if not username:
            return None

        # --------------------------------------------------
        # RE-READ CURRENT USER
        # --------------------------------------------------

        user_result = query_dataframe(
            """
            SELECT
                username,
                role,
                student_id
            FROM users
            WHERE LOWER(TRIM(username))
                    = LOWER(TRIM(%s))
            LIMIT 1
            """,
            (username,)
        )

        if user_result.empty:
            return None

        # --------------------------------------------------
        # BUILD USER
        # --------------------------------------------------

        return _build_user(
            username=user_result.iloc[0]["username"],
            role=user_result.iloc[0]["role"],
            student_id=user_result.iloc[0]["student_id"],
        )

    except Exception:

        return None


# ==========================================================
# REVOKE ONE LOGIN TOKEN
# ==========================================================

def revoke_login_token(token):

    if not token:
        return

    try:

        token = str(token).strip()

        if not token:
            return

        token_hash = _hash_token(token)

        execute(
            """
            UPDATE login_tokens
            SET revoked_at = CURRENT_TIMESTAMP
            WHERE token_hash = %s
              AND revoked_at IS NULL
            """,
            (token_hash,)
        )

    except Exception:
        pass


# ==========================================================
# REVOKE ALL TOKENS FOR USER
# ==========================================================

def revoke_all_login_tokens(username):

    if not username:
        return

    try:

        username = str(username).strip()

        if not username:
            return

        execute(
            """
            UPDATE login_tokens
            SET revoked_at = CURRENT_TIMESTAMP
            WHERE LOWER(TRIM(username))
                    = LOWER(TRIM(%s))
              AND revoked_at IS NULL
            """,
            (username,)
        )

    except Exception:
        pass


# ==========================================================
# CLEAN EXPIRED / REVOKED TOKENS
# ==========================================================

def cleanup_expired_tokens():

    try:

        execute(
            """
            DELETE FROM login_tokens
            WHERE expires_at <= CURRENT_TIMESTAMP
               OR revoked_at IS NOT NULL
            """
        )

    except Exception:
        pass
