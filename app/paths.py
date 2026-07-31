"""Where things live on disk.

Vellichor is multi-user: each account owns a private folder under
/data/users/<uid>/ holding its stories, presets, pronunciations, saved voices
and book library. Everything expensive-but-impersonal stays shared at the top
level — the model caches, the generated voice samples, the ambience beds — and
so do conversion workdirs (one global queue, ownership tracked per job).

The layout is deliberately readable so the appdata share stays browsable over
SMB: data/users/admin/books is a folder you can drop epubs into, exactly like
the single-user data/books it replaces.

DATA_DIR is overridable via VELLICHOR_DATA so the modules can be exercised
against a throwaway directory outside the container.
"""
import os

DATA_DIR = os.environ.get("VELLICHOR_DATA", "/data")

USERS_DIR = os.path.join(DATA_DIR, "users")
USERS_DB = os.path.join(DATA_DIR, "users.json")
JOBS_DIR = os.path.join(DATA_DIR, "jobs")
JOBS_DB = os.path.join(DATA_DIR, "jobs.json")
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
SAMPLES_DIR = os.path.join(DATA_DIR, "samples")
AMBIENCE_DIR = os.path.join(DATA_DIR, "ambience")


def safe_uid(uid: str) -> str:
    """Guard against a user id escaping its own folder. Ids are minted from
    validated usernames (see users.py), so this is a belt-and-braces check on
    everything that reaches the filesystem."""
    if (not uid or uid in (".", "..") or uid.startswith(".")
            or "/" in uid or "\\" in uid or os.sep in uid):
        raise ValueError(f"unsafe user id: {uid!r}")
    return uid


def user_dir(uid: str, *parts: str) -> str:
    """A directory inside one user's private folder, created on demand."""
    p = os.path.join(USERS_DIR, safe_uid(uid), *parts)
    os.makedirs(p, exist_ok=True)
    return p


def user_file(uid: str, *parts: str) -> str:
    """A file inside one user's private folder; its parent is created on
    demand (the file itself may not exist yet)."""
    p = os.path.join(USERS_DIR, safe_uid(uid), *parts)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    return p
