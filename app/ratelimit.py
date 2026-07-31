"""Brute-force protection for the sign-in form.

Escalating lockout, in memory, no dependencies. After LOGIN_MAX_FAILS failures a
key is locked for a doubling delay (10s, 20s, 40s, … capped at 15 min), so an
attacker gets a handful of quick guesses and then a few per hour. A successful
sign-in clears the record, and a quiet WINDOW_S resets the count, so a forgetful
housemate is never punished for long.

Two keys are tracked per attempt:

* **by client IP** — the real limit. One host hammering a password list stops
  after a few tries.
* **by username** — a much softer cap (60s), which slows a distributed attempt on
  one account without letting anyone lock a family member out for long. Locking a
  username hard would hand an attacker an easy denial-of-service.

The check must run *before* the password is hashed. scrypt costs ~50ms by design,
and that work happens on the event loop — so hashing first would let a flood of
guesses stall the whole app, making the rate limiter an amplifier instead of a
defence.

## Client IP behind a reverse proxy

Vellichor normally sits behind Nginx Proxy Manager / Caddy / Traefik, so the peer
address is the proxy's and every visitor would otherwise share one bucket — one
attacker would lock out the household. X-Forwarded-For fixes that, but blindly
trusting it is worse than not limiting at all: a spoofed header per request means
a fresh bucket every time.

So XFF is honoured only when the *peer* is a trusted proxy (TRUSTED_PROXIES,
default: loopback + private ranges), and then trusted hops are stripped from the
right. A client-supplied X-Forwarded-For ends up to the left of the address the
proxy appended, so the right-most untrusted hop is the real caller.
"""
import ipaddress
import math
import os
import threading
import time

# 5 free guesses, then 10s doubling to a 15-minute ceiling.
FREE_ATTEMPTS = max(1, int(os.environ.get("LOGIN_MAX_FAILS", "5")))
BASE_LOCK_S = max(1.0, float(os.environ.get("LOGIN_LOCK_SECONDS", "10")))
MAX_LOCK_S = 15 * 60
USER_MAX_LOCK_S = 60          # deliberately gentle — see module docstring
WINDOW_S = 15 * 60            # a quiet spell forgets past failures
MAX_TRACKED = 4096            # bound memory under a distributed flood

_PRIVATE = ("127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12",
            "192.168.0.0/16", "169.254.0.0/16", "fc00::/7", "fe80::/10")

_lock = threading.Lock()
_fails = {}                   # key -> [failures, last_failure_ts, locked_until]


# ---- trusted proxies ----------------------------------------------------
def _parse_nets(spec: str):
    spec = (spec or "private").strip().lower()
    if spec in ("", "none", "off", "false", "0"):
        return []
    nets = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if part == "private":
            nets += [ipaddress.ip_network(c) for c in _PRIVATE]
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            print(f"[ratelimit] ignoring unparseable TRUSTED_PROXIES entry: "
                  f"{part!r}", flush=True)
    return nets


TRUSTED_PROXIES = _parse_nets(os.environ.get("TRUSTED_PROXIES"))


def _is_trusted(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False          # not an IP at all (e.g. a test client) — untrusted
    return any(ip in net for net in TRUSTED_PROXIES)


def client_ip(request) -> str:
    """The caller's address, honouring X-Forwarded-For only from a trusted peer."""
    peer = (request.client.host if request.client else "") or "unknown"
    if not _is_trusted(peer):
        return peer
    hops = [h.strip() for h in
            request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
    while hops and _is_trusted(hops[-1]):
        hops.pop()            # strip our own proxy chain from the right
    return hops[-1] if hops else peer


# ---- the limiter --------------------------------------------------------
def _keys(ip: str, username: str):
    out = [("ip", f"ip:{ip}", MAX_LOCK_S)]
    username = (username or "").strip().lower()
    if username:
        out.append(("user", f"user:{username}", USER_MAX_LOCK_S))
    return out


def _expired(entry, now: float) -> bool:
    return now - entry[1] > WINDOW_S and now >= entry[2]


def _prune(now: float, incoming: int = 0):
    """Caller holds the lock. Drop stale records, and if we're still over the
    cap, the least recently active ones. `incoming` is how many keys the caller
    is about to add, so the ceiling holds after the insert rather than one over."""
    for key in [k for k, e in _fails.items() if _expired(e, now)]:
        del _fails[key]
    room = MAX_TRACKED - incoming
    if len(_fails) > room:
        for key, _ in sorted(_fails.items(), key=lambda kv: kv[1][1])[
                :len(_fails) - room]:
            del _fails[key]


def locked_for(ip: str, username: str = "") -> int:
    """Seconds the caller must wait, or 0 if they may try now."""
    now = time.time()
    with _lock:
        _prune(now)
        wait = 0.0
        for _, key, _cap in _keys(ip, username):
            entry = _fails.get(key)
            if entry and entry[2] > now:
                wait = max(wait, entry[2] - now)
    return math.ceil(wait)


def record_failure(ip: str, username: str = "") -> int:
    """Count a failed attempt. Returns the resulting lockout in seconds (0 if
    they still have free attempts left)."""
    now = time.time()
    keys = _keys(ip, username)
    with _lock:
        _prune(now, incoming=len(keys))
        wait = 0.0
        for _kind, key, cap in keys:
            entry = _fails.get(key)
            if entry is None or _expired(entry, now):
                entry = [0, now, 0.0]
            entry[0] += 1
            entry[1] = now
            if entry[0] >= FREE_ATTEMPTS:
                delay = min(BASE_LOCK_S * 2 ** (entry[0] - FREE_ATTEMPTS), cap)
                entry[2] = now + delay
                wait = max(wait, delay)
            _fails[key] = entry
    return math.ceil(wait)


def record_success(ip: str, username: str = ""):
    """Clear the slate — the person proved they belong here."""
    with _lock:
        for _kind, key, _cap in _keys(ip, username):
            _fails.pop(key, None)


def reset():
    """Forget every record (tests, and a way out if you lock yourself out and
    can restart the container)."""
    with _lock:
        _fails.clear()
