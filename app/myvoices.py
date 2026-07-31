"""User-recorded / uploaded voice references ("My Voices").

Chatterbox clones a voice zero-shot from a short clip — there's no training. So a
"saved voice" is just a cleaned reference clip on disk plus a name. We normalize
every clip to mono 24 kHz with light loudness levelling (good, consistent cloning
input) and keep a small JSON index. Private per user, under
/data/users/<uid>/voices — someone else's recording of their own voice is not
yours to clone.

Clip paths are derived from the owner and the voice id rather than stored, so a
user's folder can be moved (or restored from a backup) without stale absolute
paths in the index.
"""
import json
import os
import subprocess
import time
import uuid

import paths

SR = 24000


def _dir(uid: str) -> str:
    return paths.user_dir(uid, "voices")


def _index(uid: str) -> str:
    return os.path.join(_dir(uid), "voices.json")


def _clip(uid: str, vid: str) -> str:
    return os.path.join(_dir(uid), f"{vid}.wav")


def _load(uid: str):
    try:
        with open(_index(uid), "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return []


def _write(uid: str, items):
    index = _index(uid)
    tmp = index + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=2)
    os.replace(tmp, index)


def list_all(uid: str):
    """Public list (no filesystem paths) for the UI."""
    return [{"id": v["id"], "name": v["name"], "created": v.get("created", 0)}
            for v in _load(uid)]


def path_for(uid: str, vid: str):
    """Resolve one of `uid`'s saved-voice ids to its clip path (or None)."""
    if not uid or not vid:
        return None
    for v in _load(uid):
        if v["id"] == vid:
            p = _clip(uid, vid)
            return p if os.path.exists(p) else None
    return None


def save(uid: str, name: str, src_path: str) -> dict:
    """Normalize `src_path` (any ffmpeg-readable audio, e.g. a webm recording) to
    a mono 24 kHz wav, store it, and index it. Returns the public record."""
    vid = uuid.uuid4().hex[:12]
    out = _clip(uid, vid)
    subprocess.run(
        ["ffmpeg", "-y", "-i", src_path, "-ac", "1", "-ar", str(SR),
         "-af", "highpass=f=60,loudnorm=I=-20:TP=-2", out],
        check=True, capture_output=True,
    )
    rec = {"id": vid, "name": (name or "My voice").strip()[:60] or "My voice",
           "created": int(time.time())}
    items = _load(uid)
    items.append(rec)
    _write(uid, items)
    return dict(rec)


def delete(uid: str, vid: str) -> bool:
    items = _load(uid)
    keep = [v for v in items if v["id"] != vid]
    if len(keep) == len(items):
        return False
    try:
        os.remove(_clip(uid, vid))
    except OSError:
        pass
    _write(uid, keep)
    return True
