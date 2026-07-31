"""Smoke test for Vellichor's per-user accounts, against a throwaway data dir.

Exercises what can run without the GPU/TTS stack: the account store, session
tokens, the single-user -> per-user migration, per-user isolation of every store,
and job ownership. ffmpeg-dependent paths (myvoices.save) are covered by
hand-placing a clip instead.

Run:  python3 tests/test_accounts.py
"""
import json
import os
import shutil
import sys
import tempfile
import types

DATA = tempfile.mkdtemp(prefix="vellichor-smoke-")
os.environ["VELLICHOR_DATA"] = DATA
os.environ["VELLICHOR_PASSWORD"] = "old-shared-secret"
os.environ["SECRET_KEY"] = "test-secret-key"
APP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
sys.path.insert(0, APP)

# extract/convert drag in the whole TTS + ebook stack; stub what we don't test.
_extract = types.ModuleType("extract")
_extract.SUPPORTED_EXTS = {".txt", ".md", ".epub", ".pdf", ".docx"}
_extract.extract = lambda path: ([{"title": "One", "text": "hi"}], "Stub Title")
sys.modules["extract"] = _extract

_convert = types.ModuleType("convert")


class _Cancelled(Exception):
    pass


_convert.Cancelled = _Cancelled
_convert.run = lambda job, progress: {"outputs": [], "duration_ms": 0, "chapters": 1}
sys.modules["convert"] = _convert

import paths            # noqa: E402
import users            # noqa: E402
import auth             # noqa: E402
import migrate          # noqa: E402
import stories          # noqa: E402
import presets          # noqa: E402
import pronunciations as pron   # noqa: E402
import myvoices         # noqa: E402
import books            # noqa: E402

FAILS = []
CHECKS = [0]


def check(label, cond):
    CHECKS[0] += 1
    if cond:
        print(f"  ok   {label}")
    else:
        print(f"  FAIL {label}")
        FAILS.append(label)


def section(name):
    print(f"\n=== {name} ===")


def raises(fn, *a, **k):
    try:
        fn(*a, **k)
        return None
    except Exception as e:  # noqa: BLE001
        return e


# ---------------------------------------------------------------- legacy data
section("seed a pre-accounts install")
os.makedirs(DATA, exist_ok=True)
with open(os.path.join(DATA, "stories.json"), "w") as f:
    json.dump([{"id": "s1", "title": "The Old Draft", "text": "Once upon a time",
                "created": 1, "updated": 2}], f)
with open(os.path.join(DATA, "presets.json"), "w") as f:
    json.dump([{"id": "p1", "name": "Bedtime", "settings": {"voice": "af_bella"}}], f)
with open(os.path.join(DATA, "pronunciations.json"), "w") as f:
    json.dump([{"from": "Hermione", "to": "Her-my-oh-nee"}], f)
os.makedirs(os.path.join(DATA, "voices"), exist_ok=True)
with open(os.path.join(DATA, "voices", "abc123.wav"), "wb") as f:
    f.write(b"RIFF....fake wav")
with open(os.path.join(DATA, "voices", "voices.json"), "w") as f:
    json.dump([{"id": "abc123", "name": "Dad reading",
                "path": "/data/voices/abc123.wav", "created": 5}], f)
os.makedirs(os.path.join(DATA, "books"), exist_ok=True)
with open(os.path.join(DATA, "books", "Old Book.txt"), "w") as f:
    f.write("chapter one")
os.makedirs(os.path.join(DATA, "jobs", "job1"), exist_ok=True)
with open(os.path.join(DATA, "jobs.json"), "w") as f:
    json.dump({"job1": {"id": "job1", "status": "done", "stage": "Done",
                        "title": "Legacy book", "created": 100,
                        "workdir": os.path.join(DATA, "jobs", "job1"),
                        "result": {"outputs": [{"label": "MP3", "name": "a.mp3",
                                                "kind": "mp3",
                                                "path": os.path.join(DATA, "jobs", "job1", "a.mp3")}]}}}, f)
with open(os.path.join(DATA, "jobs", "job1", "a.mp3"), "wb") as f:
    f.write(b"fake mp3")
print(f"  seeded {DATA}")

# ---------------------------------------------------------------- migration
section("migration")
admin = migrate.run()
uid = admin["id"]
check("admin bootstrapped from VELLICHOR_PASSWORD", uid == "admin" and bool(admin["pw"]))
check("admin has role admin", admin["role"] == "admin")
check("stories moved", os.path.exists(f"{DATA}/users/admin/stories.json")
      and not os.path.exists(f"{DATA}/stories.json"))
check("presets moved", os.path.exists(f"{DATA}/users/admin/presets.json"))
check("pronunciations moved", os.path.exists(f"{DATA}/users/admin/pronunciations.json"))
check("voices dir moved", os.path.exists(f"{DATA}/users/admin/voices/abc123.wav"))
check("books dir moved", os.path.exists(f"{DATA}/users/admin/books/Old Book.txt"))
check("marker written", os.path.exists(migrate.MARKER))

with open(f"{DATA}/users/admin/voices/voices.json") as f:
    vindex = json.load(f)
check("stale absolute clip path dropped from voice index", "path" not in vindex[0])
check("saved voice still resolves after the move",
      myvoices.path_for("admin", "abc123") is not None)
check("saved voices listed for admin", len(myvoices.list_all("admin")) == 1)

with open(f"{DATA}/jobs.json") as f:
    jdb = json.load(f)
check("legacy job stamped with the admin as owner", jdb["job1"]["owner"] == "admin")

check("migrated story readable through the store",
      stories.get("admin", "s1")["title"] == "The Old Draft")
check("migrated preset readable", presets.list_all("admin")[0]["name"] == "Bedtime")
check("migrated pronunciation applies",
      pron.apply("Hello Hermione", "admin") == "Hello Her-my-oh-nee")
check("migrated book listed", books.list_all("admin")[0]["name"] == "Old Book")

# a second run must be a no-op, not a crash or a double-move
with open(f"{DATA}/users/admin/stories.json") as f:
    before = f.read()
migrate.run()
with open(f"{DATA}/users/admin/stories.json") as f:
    check("re-running migration is a no-op", f.read() == before)

# ---------------------------------------------------------------- accounts
section("accounts")
check("sign-in is on once a password exists", auth.enabled() is True)
check("correct credentials verify", users.verify("admin", "old-shared-secret") is not None)
check("wrong password rejected", users.verify("admin", "nope") is None)
check("unknown username rejected", users.verify("ghost", "old-shared-secret") is None)

bob = users.create("bob", "bobs-password", name="Bob", role="user")
check("second account created", bob["username"] == "bob" and bob["role"] == "user")
check("its data folder exists", os.path.isdir(f"{DATA}/users/bob"))
check("its share folders are ready before first login",
      os.path.isdir(f"{DATA}/users/bob/books") and os.path.isdir(f"{DATA}/users/bob/voices"))
check("duplicate username refused", raises(users.create, "bob", "another-pw") is not None)
check("bad username refused", raises(users.create, "Bob Smith", "password1") is not None)
check("path-traversal username refused",
      raises(users.create, "../../etc", "password1") is not None)
check("short password refused", raises(users.create, "kid", "123") is not None)
check("unsafe uid refused at the filesystem boundary",
      raises(paths.user_dir, "../escape") is not None)

# ---------------------------------------------------------------- sessions
section("sessions")
tok = auth.make_token(users.by_username("bob"))
check("token round-trips to the right user",
      (auth.user_for_token(tok) or {}).get("id") == "bob")
check("garbage token rejected", auth.user_for_token("not-a-token") is None)
check("empty token rejected", auth.user_for_token("") is None)

users.set_password("bob", "brand-new-password")
check("password change kills old sessions", auth.user_for_token(tok) is None)
tok2 = auth.make_token(users.by_username("bob"))
check("a fresh token works", (auth.user_for_token(tok2) or {}).get("id") == "bob")
check("old password no longer verifies", users.verify("bob", "bobs-password") is None)
check("new password verifies", users.verify("bob", "brand-new-password") is not None)

# ---------------------------------------------------------------- isolation
section("per-user isolation")
stories.save("bob", None, "Bob's Tale", "A story only bob can see")
check("bob sees only his story", [s["title"] for s in stories.list_all("bob")] == ["Bob's Tale"])
check("admin does not see bob's story",
      [s["title"] for s in stories.list_all("admin")] == ["The Old Draft"])
check("admin cannot read bob's story by id",
      stories.get("admin", stories.list_all("bob")[0]["id"]) is None)
check("bob cannot delete admin's story", stories.delete("bob", "s1") is False)
check("admin's story survived", stories.get("admin", "s1") is not None)

pron.save("bob", "Hermione", "HER-MY-OWN")
check("each user's pronunciation rules are their own",
      pron.apply("Hermione", "bob") == "HER-MY-OWN"
      and pron.apply("Hermione", "admin") == "Her-my-oh-nee")

presets.save("bob", "Bob preset", {"voice": "am_michael"})
check("presets don't leak", len(presets.list_all("bob")) == 1
      and len(presets.list_all("admin")) == 1)

check("admin cannot resolve bob's saved-voice id",
      myvoices.path_for("bob", "abc123") is None)

# a book dropped straight into bob's folder over SMB should appear for bob only
with open(f"{DATA}/users/bob/books/Dropped In.txt", "w") as f:
    f.write("smb drop-in")
check("drop-in book appears for its owner",
      [b["name"] for b in books.list_all("bob")] == ["Dropped In"])
check("and not for anyone else",
      [b["name"] for b in books.list_all("admin")] == ["Old Book"])
check("cross-user book path lookup fails",
      books.path_for("bob", books.list_all("admin")[0]["id"]) is None)

# ---------------------------------------------------------------- jobs
section("job ownership")
import jobs as jobsmod     # noqa: E402  (after convert is stubbed)

M = jobsmod.MANAGER
check("existing job loaded with its owner", M.get("job1", "admin") is not None)
check("bob cannot see admin's job", M.get("job1", "bob") is None)
check("bob's job list is empty", M.list("bob") == [])
check("admin's job list has one", len(M.list("admin")) == 1)
check("bob cannot download from admin's job",
      M.find_output("job1", "a.mp3", "bob") is None)
check("admin can download from their own job",
      M.find_output("job1", "a.mp3", "admin") is not None)
check("bob cannot cancel admin's job", M.cancel("job1", "bob") is False)
check("bob cannot delete admin's job", M.delete("job1", "bob") is False)
check("admin's job still there after bob's attempts", M.get("job1", "admin") is not None)
check("an ownerless job is refused at creation",
      raises(M.create, {"id": "x1"}) is not None)

# a running job of bob's, injected directly so the stub worker can't race us
M.jobs["job2"] = {"id": "job2", "owner": "bob", "status": "running", "stage": "Narrating",
                  "created": 200, "workdir": os.path.join(DATA, "jobs", "job2"), "log": []}
check("admin cannot cancel bob's running job", M.cancel("job2", "admin") is False)
check("bob can cancel his own", M.cancel("job2", "bob") is True)
check("purge_owner removes a user's jobs", M.purge_owner("bob") == 1 and M.list("bob") == [])
check("and leaves everyone else's alone", len(M.list("admin")) == 1)

# ---------------------------------------------------------------- deletion
section("account deletion")
users.delete("bob")
check("bob's session is dead", auth.user_for_token(tok2) is None)
check("bob's data folder is gone", not os.path.exists(f"{DATA}/users/bob"))
check("bob can no longer sign in", users.verify("bob", "brand-new-password") is None)
check("the only admin cannot be deleted", raises(users.delete, "admin") is not None)
check("admin's data intact", stories.get("admin", "s1") is not None)

# ---------------------------------------------------------------- no-password mode
section("passwordless install (no VELLICHOR_PASSWORD)")
DATA2 = tempfile.mkdtemp(prefix="vellichor-smoke2-")
os.environ["VELLICHOR_DATA"] = DATA2
os.environ.pop("VELLICHOR_PASSWORD")
for mod in ("paths", "users", "auth", "migrate", "stories", "presets",
            "pronunciations", "myvoices", "books", "jobs"):
    sys.modules.pop(mod, None)
import paths            # noqa: E402,F811
import users            # noqa: E402,F811
import auth             # noqa: E402,F811
import migrate          # noqa: E402,F811

a2 = migrate.run()
check("admin exists with no password", a2["id"] == "admin" and not a2["pw"])
check("sign-in stays off", auth.enabled() is False)
check("requests run as the admin", (auth.current_user(None) or {}).get("id") == "admin")
check("a passwordless account can't be logged into", users.verify("admin", "") is None)

# setting a password is how you switch the install to multi-user
users.set_password("admin", "now-we-have-a-password")
check("sign-in switches on", auth.enabled() is True)
check("and now a cookie is required",
      auth.current_user(types.SimpleNamespace(cookies={})) is None)

# ---------------------------------------------------------------- results
print(f"\n{CHECKS[0] - len(FAILS)}/{CHECKS[0]} checks passed")
if FAILS:
    print("FAILURES:")
    for f in FAILS:
        print("  -", f)
shutil.rmtree(DATA, ignore_errors=True)
shutil.rmtree(DATA2, ignore_errors=True)
sys.exit(1 if FAILS else 0)
