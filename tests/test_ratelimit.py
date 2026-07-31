"""Covers the sign-in rate limiter: escalating lockout, and — the part that
actually decides whether it works — resolving the client IP behind a proxy
without trusting a spoofed X-Forwarded-For.

Run:  python3 tests/test_ratelimit.py
"""
import os
import sys
import time
import types

# A tiny window and a 1s base lock keep the timing assertions fast.
os.environ["LOGIN_MAX_FAILS"] = "3"
os.environ["LOGIN_LOCK_SECONDS"] = "1"
os.environ["TRUSTED_PROXIES"] = "private"

APP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
sys.path.insert(0, APP)

import ratelimit  # noqa: E402

FAILS, N = [], [0]


def check(label, cond):
    N[0] += 1
    print(("  ok   " if cond else "  FAIL ") + label)
    if not cond:
        FAILS.append(label)


def section(s):
    print(f"\n=== {s} ===")


def req(peer, xff=None):
    """A stand-in for a Starlette Request: just .client.host and .headers."""
    headers = {"x-forwarded-for": xff} if xff else {}
    return types.SimpleNamespace(client=types.SimpleNamespace(host=peer),
                                 headers=headers)


# ------------------------------------------------------------ client ip
section("resolving the caller's address")
check("a direct public peer is used as-is",
      ratelimit.client_ip(req("203.0.113.9")) == "203.0.113.9")
check("a public peer's X-Forwarded-For is ignored (untrusted — it would be a "
      "free bypass)",
      ratelimit.client_ip(req("203.0.113.9", "1.2.3.4")) == "203.0.113.9")
check("a trusted proxy's X-Forwarded-For is honoured",
      ratelimit.client_ip(req("172.18.0.5", "203.0.113.9")) == "203.0.113.9")
check("our own proxy hops are stripped from the right",
      ratelimit.client_ip(req("172.18.0.5", "203.0.113.9, 10.0.0.2, 172.18.0.5"))
      == "203.0.113.9")
check("a client-spoofed header loses to the address the proxy appended",
      # attacker sends 'X-Forwarded-For: 9.9.9.9'; the proxy appends the real IP
      ratelimit.client_ip(req("172.18.0.5", "9.9.9.9, 203.0.113.9")) == "203.0.113.9")
check("a trusted peer with no header falls back to the peer",
      ratelimit.client_ip(req("127.0.0.1")) == "127.0.0.1")
check("a missing client doesn't explode",
      ratelimit.client_ip(types.SimpleNamespace(client=None, headers={})) == "unknown")
check("a non-IP peer (test client) is untrusted but still keyable",
      ratelimit.client_ip(req("testclient", "1.2.3.4")) == "testclient")

section("TRUSTED_PROXIES=none disables X-Forwarded-For entirely")
saved = ratelimit.TRUSTED_PROXIES
ratelimit.TRUSTED_PROXIES = ratelimit._parse_nets("none")
check("even a private peer's header is ignored",
      ratelimit.client_ip(req("172.18.0.5", "203.0.113.9")) == "172.18.0.5")
ratelimit.TRUSTED_PROXIES = ratelimit._parse_nets("203.0.113.0/24")
check("an explicit CIDR is trusted",
      ratelimit.client_ip(req("203.0.113.7", "198.51.100.4")) == "198.51.100.4")
check("and a peer outside it is not",
      ratelimit.client_ip(req("198.51.100.9", "1.2.3.4")) == "198.51.100.9")
ratelimit.TRUSTED_PROXIES = saved

# ------------------------------------------------------------ lockout
section("escalating lockout (3 free attempts, 1s base)")
ratelimit.reset()
IP, USER = "203.0.113.50", "admin"
check("a fresh caller is allowed", ratelimit.locked_for(IP, USER) == 0)
check("1st failure is free", ratelimit.record_failure(IP, USER) == 0)
check("2nd failure is free", ratelimit.record_failure(IP, USER) == 0)
check("still allowed after 2", ratelimit.locked_for(IP, USER) == 0)
check("3rd failure locks", ratelimit.record_failure(IP, USER) == 1)
check("now they must wait", ratelimit.locked_for(IP, USER) >= 1)

time.sleep(1.05)
check("the lock expires on its own", ratelimit.locked_for(IP, USER) == 0)
check("4th failure locks for twice as long", ratelimit.record_failure(IP, USER) == 2)
check("5th failure doubles again", ratelimit.record_failure(IP, USER) == 4)

section("a lock is per-caller, not global")
check("a different IP is unaffected", ratelimit.locked_for("198.51.100.1", "bob") == 0)
check("but the same username is soft-limited elsewhere (distributed guessing)",
      ratelimit.locked_for("198.51.100.1", USER) > 0)

section("signing in successfully clears the record")
ratelimit.record_success(IP, USER)
check("the IP is free again", ratelimit.locked_for(IP, USER) == 0)
check("and so is the username", ratelimit.locked_for("198.51.100.1", USER) == 0)

section("the username cap stays gentle (no locking a housemate out for long)")
ratelimit.reset()
for _ in range(12):
    ratelimit.record_failure("203.0.113.77", "kid")
by_user_only = ratelimit.locked_for("198.51.100.2", "kid")
check(f"a username can't be locked past {ratelimit.USER_MAX_LOCK_S}s "
      f"(got {by_user_only}s)", 0 < by_user_only <= ratelimit.USER_MAX_LOCK_S)
check("while the hammering IP is locked much harder",
      ratelimit.locked_for("203.0.113.77") > ratelimit.USER_MAX_LOCK_S)

section("an attempt with no username still limits by IP")
ratelimit.reset()
for _ in range(3):
    ratelimit.record_failure("203.0.113.88", "")
check("locked by IP alone", ratelimit.locked_for("203.0.113.88", "") >= 1)

section("memory is bounded")
ratelimit.reset()
for i in range(ratelimit.MAX_TRACKED + 500):
    ratelimit.record_failure(f"198.51.{i // 256}.{i % 256}", "")
check(f"tracked records stay at or under {ratelimit.MAX_TRACKED} "
      f"(got {len(ratelimit._fails)})", len(ratelimit._fails) <= ratelimit.MAX_TRACKED)
ratelimit.reset()
check("reset clears everything", len(ratelimit._fails) == 0)

print(f"\n{N[0] - len(FAILS)}/{N[0]} checks passed")
for f in FAILS:
    print("  -", f)
sys.exit(1 if FAILS else 0)
