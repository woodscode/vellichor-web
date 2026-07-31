"""Sign-in: username + password checked against the account store (users.py),
carried in a signed session cookie.

The cookie holds the user's id plus a fingerprint of their password hash, so
changing or resetting a password immediately invalidates that user's existing
sessions — and so does deleting the account.

Auth is enabled as soon as *any* account has a password. An install with no
password anywhere keeps the original behaviour: no login, every request runs as
the bootstrap admin. It can never silently switch off, because clearing
VELLICHOR_PASSWORD from .env doesn't clear the stored hashes.
"""
import os
import secrets

from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

import users

COOKIE = "vellichor_session"
MAX_AGE = 60 * 60 * 24 * 30  # 30 days

_secret = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
_signer = URLSafeTimedSerializer(_secret, salt="vellichor-auth")


def enabled() -> bool:
    return users.any_password_set()


def check_credentials(username: str, password: str):
    """Return the user record on success, else None."""
    return users.verify(username, password)


def make_token(user: dict) -> str:
    return _signer.dumps({"u": user["id"], "v": users.pw_version(user)})


def user_for_token(token: str):
    """Resolve a session cookie to a live user record (or None if the signature
    is bad/expired, the account is gone, or its password has since changed)."""
    if not token:
        return None
    try:
        data = _signer.loads(token, max_age=MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(data, dict):
        return None
    u = users.get(data.get("u", ""))
    if not u or data.get("v") != users.pw_version(u):
        return None
    return u


def current_user(request):
    """The signed-in user for this request, or None. With auth disabled every
    request is the bootstrap admin."""
    if not enabled():
        return users.bootstrap_admin()
    return user_for_token(request.cookies.get(COOKIE, ""))


def set_session(resp, user: dict):
    resp.set_cookie(COOKIE, make_token(user), max_age=MAX_AGE,
                    httponly=True, samesite="lax")
    return resp
