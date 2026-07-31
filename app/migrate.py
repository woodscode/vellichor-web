"""One-time migration from the single-password install to per-user accounts.

Everything that used to be one global library — stories, presets, the
pronunciation dictionary, saved voices, the book folder, the job history — moves
into the bootstrap admin's folder and is stamped as theirs. Runs on every start
and does nothing once the marker file is in place, so a restart (or a rebuilt
container against the same appdata volume) is safe.
"""
import json
import os
import shutil

import paths
import users

MARKER = os.path.join(paths.DATA_DIR, ".multiuser-migrated")

# (old global path, name inside the user's folder)
FILES = [("stories.json", "stories.json"),
         ("presets.json", "presets.json"),
         ("pronunciations.json", "pronunciations.json")]
DIRS = [("voices", "voices"), ("books", "books")]


def _log(msg: str):
    print(f"[migrate] {msg}", flush=True)


def _move_file(src: str, dest: str) -> bool:
    if not os.path.exists(src):
        return False
    if os.path.exists(dest):
        # Both present: a previous run was interrupted, or someone has already
        # populated the new location. Leave both alone rather than guess.
        _log(f"skipped {src} — {dest} already exists")
        return False
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    shutil.move(src, dest)
    _log(f"moved {src} → {dest}")
    return True


def _move_dir(src: str, dest: str) -> bool:
    """Move a folder's contents into `dest`, entry by entry.

    A plain move won't do: creating an account lays out its empty books/ and
    voices/ folders up front (so the share is usable immediately), so the
    destination normally already exists by the time we get here. Existing files
    are never overwritten — anything that collides is left where it is and
    reported.
    """
    if not os.path.isdir(src):
        return False
    os.makedirs(dest, exist_ok=True)
    moved, kept = 0, []
    for name in sorted(os.listdir(src)):
        target = os.path.join(dest, name)
        if os.path.exists(target):
            kept.append(name)
            continue
        shutil.move(os.path.join(src, name), target)
        moved += 1
    if kept:
        _log(f"WARNING: left {len(kept)} item(s) in {src} — already present in "
             f"{dest}: {', '.join(kept[:5])}")
    else:
        try:
            os.rmdir(src)               # empty now; tidy the old location away
        except OSError as e:
            _log(f"note: kept {src} ({e})")
    if moved:
        _log(f"moved {moved} item(s) {src} → {dest}")
    return moved > 0


def _adopt_voice_index(uid: str):
    """The saved-voice index used to store absolute clip paths, which the move
    invalidates. Paths are now derived from the owner + voice id, so drop the
    stale key."""
    index = paths.user_file(uid, "voices", "voices.json")
    try:
        with open(index, "r", encoding="utf-8") as f:
            items = json.load(f)
    except (OSError, json.JSONDecodeError):
        return
    changed = False
    for v in items:
        if isinstance(v, dict) and v.pop("path", None) is not None:
            changed = True
    if changed:
        tmp = index + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(items, f, indent=2)
        os.replace(tmp, index)
        _log(f"rewrote {index} ({len(items)} saved voices)")


def _adopt_jobs(uid: str):
    """Stamp the existing job history as the admin's. Done as a raw edit of
    jobs.json because this runs before the job manager loads it."""
    if not os.path.exists(paths.JOBS_DB):
        return
    try:
        with open(paths.JOBS_DB, "r", encoding="utf-8") as f:
            jobs = json.load(f)
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(jobs, dict):
        return
    n = 0
    for job in jobs.values():
        if isinstance(job, dict) and not job.get("owner"):
            job["owner"] = uid
            n += 1
    if n:
        tmp = paths.JOBS_DB + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(jobs, f)
        os.replace(tmp, paths.JOBS_DB)
        _log(f"assigned {n} existing conversion(s) to “{uid}”")


def run() -> dict:
    """Ensure an admin exists, then migrate any single-user data into its
    folder. Returns the admin record."""
    admin = users.ensure_bootstrap()
    if os.path.exists(MARKER):
        return admin
    uid = admin["id"]
    _log(f"migrating single-user data into “{uid}”")
    for src_name, dest_name in FILES:
        _move_file(os.path.join(paths.DATA_DIR, src_name),
                   paths.user_file(uid, dest_name))
    for src_name, dest_name in DIRS:
        _move_dir(os.path.join(paths.DATA_DIR, src_name),
                  paths.user_dir(uid, dest_name))
    _adopt_voice_index(uid)
    _adopt_jobs(uid)
    try:
        with open(MARKER, "w", encoding="utf-8") as f:
            f.write(f"migrated to per-user data; admin={uid}\n")
    except OSError as e:
        _log(f"WARNING: could not write {MARKER}: {e}")
    _log("done")
    return admin
