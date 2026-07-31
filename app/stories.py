"""Saved story drafts — a "My Stories" library so a good story isn't lost.
Private per user, in /data/users/<uid>/stories.json:
[{id, title, text, created, updated}]."""
import json
import os
import time
import uuid

import paths


def _path(uid: str) -> str:
    return paths.user_file(uid, "stories.json")


def _load(uid: str):
    try:
        with open(_path(uid), "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return []


def _write(uid: str, items):
    path = _path(uid)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=2)
    os.replace(tmp, path)


def list_all(uid: str):
    """Metadata only (no full text) — newest first."""
    return [{"id": s["id"], "title": s.get("title") or "Untitled",
             "chars": len(s.get("text", "")), "updated": s.get("updated", 0)}
            for s in sorted(_load(uid), key=lambda x: x.get("updated", 0), reverse=True)]


def get(uid: str, sid: str):
    for s in _load(uid):
        if s["id"] == sid:
            return s
    return None


def save(uid: str, sid: str, title: str, text: str) -> dict:
    text = (text or "").strip()
    if not text:
        raise ValueError("Nothing to save")
    title = (title or "").strip()[:120] or "Untitled"
    items = _load(uid)
    now = int(time.time())
    # Update in place — by explicit id, else by matching title (case-insensitive)
    # — so re-saving doesn't pile up duplicate drafts.
    target = None
    if sid:
        target = next((s for s in items if s["id"] == sid), None)
    if target is None:
        target = next((s for s in items
                       if s.get("title", "").lower() == title.lower()), None)
    if target is not None:
        target.update(title=title, text=text, updated=now)
        _write(uid, items)
        return {"id": target["id"], "title": title, "updated": now, "created_new": False}
    sid = uuid.uuid4().hex[:12]             # new
    items.append({"id": sid, "title": title, "text": text,
                  "created": now, "updated": now})
    _write(uid, items)
    return {"id": sid, "title": title, "updated": now, "created_new": True}


def delete(uid: str, sid: str) -> bool:
    items = _load(uid)
    keep = [s for s in items if s["id"] != sid]
    if len(keep) == len(items):
        return False
    _write(uid, keep)
    return True
