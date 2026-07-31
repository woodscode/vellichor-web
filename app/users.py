"""User accounts — a small JSON store with scrypt-hashed passwords.

Accounts are admin-managed: there is no self-registration, because Vellichor is
typically published through a reverse proxy and an open signup form would hand
anyone who finds the URL a GPU-backed account.

A user id doubles as their data-folder name (see paths.user_dir), so ids are the
validated username itself — readable over SMB. Usernames are therefore permanent;
deleting an account frees its name (and its folder) for reuse.

First boot bootstraps an admin from VELLICHOR_PASSWORD so an existing
single-password install keeps working unchanged; migrate.py then moves that
install's data into the admin's folder.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import threading
import time

import paths

DB = paths.USERS_DB
ROLES = ("admin", "user")
USERNAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{1,31})$")

# scrypt cost: ~16 MB and a few tens of ms per login. Well inside OpenSSL's
# default 32 MB maxmem, so no maxmem juggling is needed.
_N, _R, _P = 2 ** 14, 8, 1

_env_admin = (os.environ.get("VELLICHOR_ADMIN_USER") or "").strip().lower()
# A junk value here would mint an account whose name can't be typed at the login
# form (and whose id is its folder name), so fall back rather than trust it.
ADMIN_USER = _env_admin if USERNAME_RE.match(_env_admin) else "admin"

_lock = threading.Lock()


# ---- password hashing ---------------------------------------------------
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${_N}${_R}${_P}${salt.hex()}${dk.hex()}"


def _check_hash(stored: str, candidate: str) -> bool:
    try:
        scheme, n, r, p, salt_hex, hash_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        dk = hashlib.scrypt(candidate.encode(), salt=bytes.fromhex(salt_hex),
                            n=int(n), r=int(r), p=int(p), dklen=len(hash_hex) // 2)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk.hex(), hash_hex)


def pw_version(user: dict) -> str:
    """A short fingerprint of the stored hash. It travels in the session cookie
    so changing (or clearing) a password invalidates that user's old sessions."""
    return hashlib.sha256((user.get("pw") or "none").encode()).hexdigest()[:12]


# ---- storage ------------------------------------------------------------
def _load() -> list:
    try:
        with open(DB, "r", encoding="utf-8") as f:
            items = json.load(f)
        return [u for u in items if isinstance(u, dict) and u.get("id")]
    except (OSError, json.JSONDecodeError):
        return []


def _write(items: list):
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    tmp = DB + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=2)
    os.replace(tmp, DB)
    try:
        os.chmod(DB, 0o600)     # password hashes — not world-readable
    except OSError:
        pass


def _public(u: dict) -> dict:
    return {"id": u["id"], "username": u["username"], "name": u.get("name", ""),
            "role": u.get("role", "user"), "created": u.get("created", 0),
            "has_password": bool(u.get("pw"))}


# ---- reads --------------------------------------------------------------
def list_all() -> list:
    return [_public(u) for u in sorted(_load(), key=lambda x: x["username"])]


def get(uid: str):
    return next((u for u in _load() if u["id"] == uid), None)


def by_username(username: str):
    username = (username or "").strip().lower()
    return next((u for u in _load() if u["username"] == username), None)


def any_password_set() -> bool:
    """True once at least one account has a password — the signal that this
    install is in multi-user mode (see auth.enabled)."""
    return any(u.get("pw") for u in _load())


def verify(username: str, password: str):
    """Return the user record for correct credentials, else None."""
    u = by_username(username)
    if not u or not u.get("pw"):
        # Spend the time anyway so a bad username isn't measurably faster
        # than a bad password.
        _check_hash(hash_password("x"), password or "")
        return None
    return u if _check_hash(u["pw"], password or "") else None


# ---- writes -------------------------------------------------------------
def _validate_new(username: str, role: str) -> str:
    username = (username or "").strip().lower()
    if not USERNAME_RE.match(username):
        raise ValueError("Username must be 2–32 characters: lowercase letters, "
                         "digits, dot, dash or underscore, starting with a "
                         "letter or digit.")
    if role not in ROLES:
        raise ValueError("Unknown role")
    return username


def create(username: str, password: str, name: str = "", role: str = "user") -> dict:
    username = _validate_new(username, role)
    if not password or len(password) < 6:
        raise ValueError("Password must be at least 6 characters")
    with _lock:
        items = _load()
        if any(u["username"] == username for u in items):
            raise ValueError(f"“{username}” already exists")
        rec = {"id": username, "username": username,
               "name": (name or "").strip()[:60], "role": role,
               "pw": hash_password(password), "created": int(time.time())}
        items.append(rec)
        _write(items)
    _make_folders(rec["id"])
    return _public(rec)


def _make_folders(uid: str):
    """Lay out a new account's folders immediately, so the appdata share is
    usable before they've ever opened the app — someone can drop epubs into
    data/users/<uid>/books on day one."""
    paths.user_dir(uid)
    paths.user_dir(uid, "books")
    paths.user_dir(uid, "voices")


def set_password(uid: str, password: str) -> bool:
    if not password or len(password) < 6:
        raise ValueError("Password must be at least 6 characters")
    with _lock:
        items = _load()
        u = next((x for x in items if x["id"] == uid), None)
        if not u:
            return False
        u["pw"] = hash_password(password)
        _write(items)
    return True


def set_role(uid: str, role: str) -> bool:
    if role not in ROLES:
        raise ValueError("Unknown role")
    with _lock:
        items = _load()
        u = next((x for x in items if x["id"] == uid), None)
        if not u:
            return False
        if (u.get("role") == "admin" and role != "admin"
                and sum(1 for x in items if x.get("role") == "admin") <= 1):
            raise ValueError("This is the only admin — promote someone else first")
        u["role"] = role
        _write(items)
    return True


def delete(uid: str, purge_data: bool = True) -> bool:
    """Remove an account. Their private folder goes with it by default — their
    conversion jobs are the caller's job (see jobs.MANAGER.purge_owner)."""
    with _lock:
        items = _load()
        u = next((x for x in items if x["id"] == uid), None)
        if not u:
            return False
        if (u.get("role") == "admin"
                and sum(1 for x in items if x.get("role") == "admin") <= 1):
            raise ValueError("Cannot delete the only admin account")
        _write([x for x in items if x["id"] != uid])
    if purge_data:
        shutil.rmtree(os.path.join(paths.USERS_DIR, paths.safe_uid(uid)),
                      ignore_errors=True)
    return True


# ---- bootstrap ----------------------------------------------------------
def ensure_bootstrap() -> dict:
    """Make sure an admin exists, and let VELLICHOR_PASSWORD seed its password.

    Runs on every start and is idempotent:

    * no accounts at all → create the admin (password from the env var, or none)
    * admin exists with no password + env var now set → adopt it, which is how
      a single-user install turns multi-user
    * admin already has a password → leave it alone, so a password changed in
      the app isn't overwritten by a stale .env on the next restart
    """
    env_pw = os.environ.get("VELLICHOR_PASSWORD", "")
    with _lock:
        items = _load()
        admin = next((u for u in items if u.get("role") == "admin"), None)
        if admin is None:
            admin = {"id": ADMIN_USER, "username": ADMIN_USER, "name": "",
                     "role": "admin",
                     "pw": hash_password(env_pw) if env_pw else "",
                     "created": int(time.time())}
            items.append(admin)
            _write(items)
        elif env_pw and not admin.get("pw"):
            admin["pw"] = hash_password(env_pw)
            _write(items)
    _make_folders(admin["id"])
    return admin


def bootstrap_admin() -> dict:
    """The account requests run as when auth is disabled (no password anywhere)."""
    admin = next((u for u in _load() if u.get("role") == "admin"), None)
    return admin or ensure_bootstrap()
