"""HTTP-level smoke test: drives the real FastAPI app with real cookies.

This is the layer the module tests can't see — a route missing its identity
dependency, or middleware that lets an anonymous request through, would only show
up here. The TTS/GPU/ebook stack is stubbed; everything about accounts, sessions
and per-user scoping is the real code.

Run:  python3 tests/test_api.py
"""
import json
import os
import shutil
import sys
import tempfile
import types

DATA = tempfile.mkdtemp(prefix="vellichor-http-")
os.environ["VELLICHOR_DATA"] = DATA
os.environ["VELLICHOR_PASSWORD"] = "admin-secret"
os.environ["SECRET_KEY"] = "http-test-secret"
APP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
sys.path.insert(0, APP)


def stub(name, **attrs):
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    sys.modules[name] = m
    return m


# --- stub only the heavy/hardware bits -------------------------------------
stub("numpy", zeros=lambda *a, **k: [], float32="float32", concatenate=lambda *a: [])
stub("soundfile", info=lambda p: types.SimpleNamespace(frames=0, samplerate=24000),
     write=lambda *a, **k: None, SoundFile=object)
stub("requests", Session=object, RequestException=Exception, get=lambda *a, **k: None)
stub("extract", SUPPORTED_EXTS={".txt", ".md", ".epub"},
     extract=lambda p: ([{"title": "One", "text": "hello"}], "Stub"))
stub("tts", ENGINE=types.SimpleNamespace(device="cpu", prewarm=lambda *a: None,
                                        ensure_sample=lambda v: "/dev/null",
                                        chunk_text=lambda t: [t],
                                        synth_chunk=lambda *a, **k: []),
     SAMPLE_RATE=24000)


class _Cancelled(Exception):
    pass


stub("convert", Cancelled=_Cancelled,
     run=lambda job, progress: {"outputs": [], "duration_ms": 1000, "chapters": 1,
                                "exported_to": None, "export_error": None},
     render_preview=lambda *a, **k: "/dev/null")
stub("ambience", ensure_builtins=lambda: None, ensure_soundpack=lambda: None,
     list_beds=lambda: [{"id": "rain", "label": "Rain", "builtin": True}],
     path_for=lambda b: None, AUDIO_EXTS=(".mp3",), mix=lambda *a, **k: None)
stub("smartcast", available=lambda: False, MODEL="stub",
     analyze=lambda t: {"tagged": t, "characters": []})
stub("cast", detect_characters=lambda t: [], has_markup=lambda t: False,
     build_segments=lambda *a: [])
stub("gpu", GpuBusy=type("GpuBusy", (Exception,), {}), busy_guard=None,
     release_ollama=lambda: None)
stub("chatterbox_engine", ENGINE=None)

import main            # noqa: E402  (imports app, runs migrate)
from fastapi.testclient import TestClient  # noqa: E402

FAILS, N = [], [0]


def check(label, cond):
    N[0] += 1
    print(("  ok   " if cond else "  FAIL ") + label)
    if not cond:
        FAILS.append(label)


def section(s):
    print(f"\n=== {s} ===")


client = lambda: TestClient(main.app)   # noqa: E731

# ------------------------------------------------------------- anonymous
section("an anonymous visitor")
with client() as c:
    r = c.get("/api/stories")
    check("api requests are 401", r.status_code == 401)
    r = c.get("/api/jobs")
    check("the job list is 401", r.status_code == 401)
    r = c.get("/api/users")
    check("user admin is 401", r.status_code == 401)
    r = c.get("/", follow_redirects=False)
    check("the app page redirects to /login", r.status_code in (302, 307)
          and r.headers.get("location") == "/login")
    r = c.get("/login")
    check("the login page is reachable", r.status_code == 200 and "Username" in r.text)
    r = c.get("/healthz")
    check("healthz stays public", r.status_code == 200)
    r = c.post("/api/login", json={"username": "admin", "password": "wrong"})
    check("bad credentials are 401", r.status_code == 401)
    r = c.post("/api/login", json={"username": "admin", "password": "admin-secret"})
    check("good credentials sign in", r.status_code == 200)

# ------------------------------------------------------------- admin session
section("signed in as admin")
admin = client()
r = admin.post("/api/login", json={"username": "admin", "password": "admin-secret"})
assert r.status_code == 200, r.text
me = admin.get("/api/me").json()
check("/api/me reports the admin", me["user"]["username"] == "admin"
      and me["user"]["role"] == "admin" and me["auth"] is True)

r = admin.post("/api/stories", json={"title": "Admin Tale", "text": "secret words"})
sid_admin = r.json()["id"]
check("a story saves", r.status_code == 200)
check("it comes back in the list",
      [s["title"] for s in admin.get("/api/stories").json()["stories"]] == ["Admin Tale"])
r = admin.post("/api/pronunciations", json={"from": "Hermione", "to": "Her-my-oh-nee"})
check("a pronunciation rule saves", r.status_code == 200)
r = admin.post("/api/presets", json={"name": "Bedtime", "settings": {"voice": "af_bella"}})
check("a preset saves", r.status_code == 200)

r = admin.post("/api/convert", data={"voice": "af_heart", "text": "hello there",
                                     "title": "Admin Book", "formats": "mp3"})
check("a conversion queues", r.status_code == 200)
jid_admin = r.json()["id"]
check("it shows in the admin's conversions",
      any(j["id"] == jid_admin for j in admin.get("/api/jobs").json()["jobs"]))

# ------------------------------------------------------------- creating a user
section("adding a person")
r = admin.post("/api/users", json={"username": "kid", "password": "kid-password",
                                   "role": "user"})
check("admin can create an account", r.status_code == 200, )
r = admin.post("/api/users", json={"username": "kid", "password": "another-one"})
check("a duplicate is rejected", r.status_code == 400)
r = admin.post("/api/users", json={"username": "x", "password": "short"})
check("a bad password is rejected", r.status_code == 400)
check("both accounts are listed",
      sorted(u["username"] for u in admin.get("/api/users").json()["users"]) == ["admin", "kid"])

# ------------------------------------------------------------- the other user
section("signed in as kid")
kid = client()
r = kid.post("/api/login", json={"username": "kid", "password": "kid-password"})
check("kid can sign in", r.status_code == 200)
check("/api/me reports kid as a plain user",
      kid.get("/api/me").json()["user"] == {"username": "kid", "name": "",
                                            "role": "user", "has_password": True})
check("kid starts with no stories", kid.get("/api/stories").json()["stories"] == [])
check("kid starts with no conversions", kid.get("/api/jobs").json()["jobs"] == [])
check("kid starts with no pronunciations", kid.get("/api/pronunciations").json()["rules"] == [])
check("kid starts with no presets", kid.get("/api/presets").json()["presets"] == [])
check("kid starts with no books", kid.get("/api/books").json()["books"] == [])

section("kid cannot reach the admin's things")
check("story by id is 404", kid.get(f"/api/stories/{sid_admin}").status_code == 404)
check("deleting it is 404", kid.delete(f"/api/stories/{sid_admin}").status_code == 404)
check("job by id is 404", kid.get(f"/api/jobs/{jid_admin}").status_code == 404)
check("cancelling it is 404", kid.post(f"/api/jobs/{jid_admin}/cancel").status_code == 404)
check("deleting it is 404", kid.delete(f"/api/jobs/{jid_admin}").status_code == 404)
check("downloading its output is 404",
      kid.get(f"/api/download/{jid_admin}/audiobook.mp3").status_code == 404)
check("the admin's story is still there",
      admin.get(f"/api/stories/{sid_admin}").status_code == 200)

section("kid cannot do admin things")
check("listing people is 403", kid.get("/api/users").status_code == 403)
check("creating a person is 403",
      kid.post("/api/users", json={"username": "sneak", "password": "password1"}).status_code == 403)
check("resetting the admin's password is 403",
      kid.post("/api/users/admin/password", json={"password": "hijacked"}).status_code == 403)
check("promoting themselves is 403",
      kid.post("/api/users/kid/role", json={"role": "admin"}).status_code == 403)
check("deleting the admin is 403", kid.delete("/api/users/admin").status_code == 403)
check("the admin's password still works",
      client().post("/api/login", json={"username": "admin",
                                        "password": "admin-secret"}).status_code == 200)

section("kid's own data is their own")
r = kid.post("/api/stories", json={"title": "Kid Tale", "text": "dragons"})
sid_kid = r.json()["id"]
check("kid can save a story", r.status_code == 200)
check("kid sees only their own",
      [s["title"] for s in kid.get("/api/stories").json()["stories"]] == ["Kid Tale"])
check("the admin doesn't see kid's story",
      [s["title"] for s in admin.get("/api/stories").json()["stories"]] == ["Admin Tale"])
check("the admin can't read it by id either",
      admin.get(f"/api/stories/{sid_kid}").status_code == 404)
r = kid.post("/api/books", files=[("files", ("Kid Book.txt", b"once upon", "text/plain"))])
check("kid can add a book", r.status_code == 200 and len(r.json()["added"]) == 1)
check("the admin's library is unaffected", admin.get("/api/books").json()["books"] == [])

# ------------------------------------------------------------- password change
section("changing your own password")
r = kid.post("/api/password", json={"current": "wrong-one", "new": "new-kid-password"})
check("the wrong current password is refused", r.status_code == 403)
r = kid.post("/api/password", json={"current": "kid-password", "new": "new-kid-password"})
check("the right one is accepted", r.status_code == 200)
check("the session keeps working (fresh cookie issued)",
      kid.get("/api/stories").status_code == 200)
check("the old password no longer signs in",
      client().post("/api/login", json={"username": "kid",
                                        "password": "kid-password"}).status_code == 401)
check("the new one does",
      client().post("/api/login", json={"username": "kid",
                                        "password": "new-kid-password"}).status_code == 200)

section("an admin reset ends the other session")
stale = client()
stale.post("/api/login", json={"username": "kid", "password": "new-kid-password"})
check("kid's second session works", stale.get("/api/stories").status_code == 200)
r = admin.post("/api/users/kid/password", json={"password": "reset-by-admin"})
check("the admin can reset it", r.status_code == 200)
check("kid's live session is now 401", stale.get("/api/stories").status_code == 401)
check("and the reset password signs in",
      client().post("/api/login", json={"username": "kid",
                                        "password": "reset-by-admin"}).status_code == 200)

# ------------------------------------------------------------- deletion
section("deleting a person")
check("an admin can't delete themselves", admin.delete("/api/users/admin").status_code == 400)
kid_dir = os.path.join(DATA, "users", "kid")
check("kid's folder exists before", os.path.isdir(kid_dir))
r = admin.delete("/api/users/kid")
check("the admin can delete kid", r.status_code == 200)
check("kid's folder is gone", not os.path.isdir(kid_dir))
check("kid can no longer sign in",
      client().post("/api/login", json={"username": "kid",
                                        "password": "reset-by-admin"}).status_code == 401)
check("only the admin remains",
      [u["username"] for u in admin.get("/api/users").json()["users"]] == ["admin"])
check("the admin's story survived", admin.get(f"/api/stories/{sid_admin}").status_code == 200)
check("the admin's conversion survived",
      any(j["id"] == jid_admin for j in admin.get("/api/jobs").json()["jobs"]))

# ------------------------------------------------------------- logout
section("signing out")
r = admin.post("/api/logout")
check("logout succeeds", r.status_code == 200)
check("the session is dead", admin.get("/api/stories").status_code == 401)

# ------------------------------------------------------------- brute force
section("hammering the login form")
import ratelimit  # noqa: E402

ratelimit.reset()
statuses = []
with client() as c:
    for _ in range(ratelimit.FREE_ATTEMPTS + 2):
        statuses.append(c.post("/api/login",
                               json={"username": "admin", "password": "guess"}).status_code)
check(f"the first {ratelimit.FREE_ATTEMPTS} guesses are plain 401s",
      statuses[:ratelimit.FREE_ATTEMPTS - 1] == [401] * (ratelimit.FREE_ATTEMPTS - 1))
check("then it turns into 429 Too Many Requests", statuses[-1] == 429)
r = client().post("/api/login", json={"username": "admin", "password": "guess"})
check("the 429 carries Retry-After", r.status_code == 429 and "retry-after" in r.headers)
check("the wait is a sane number of seconds",
      0 < int(r.headers["retry-after"]) <= ratelimit.MAX_LOCK_S)
check("the message tells you how long to wait", "Try again in" in r.json()["detail"])
check("even the CORRECT password is refused while locked out",
      client().post("/api/login", json={"username": "admin",
                                        "password": "admin-secret"}).status_code == 429)

ratelimit.reset()
check("after the lockout clears, the right password works again",
      client().post("/api/login", json={"username": "admin",
                                        "password": "admin-secret"}).status_code == 200)

section("a successful sign-in wipes the failure count")
ratelimit.reset()
c = client()
for _ in range(ratelimit.FREE_ATTEMPTS - 1):        # right up to the edge
    c.post("/api/login", json={"username": "admin", "password": "guess"})
check("still allowed one more try",
      c.post("/api/login", json={"username": "admin",
                                 "password": "admin-secret"}).status_code == 200)
check("and the slate is clean afterwards",
      c.post("/api/login", json={"username": "admin",
                                 "password": "guess"}).status_code == 401)
ratelimit.reset()

print(f"\n{N[0] - len(FAILS)}/{N[0]} checks passed")
for f in FAILS:
    print("  -", f)
shutil.rmtree(DATA, ignore_errors=True)
sys.exit(1 if FAILS else 0)
