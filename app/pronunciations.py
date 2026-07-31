"""User pronunciation dictionary.

A simple word → spoken-form map applied to the text just before synthesis, so
character names and odd words come out right (e.g. "Hermione" → "Her-my-oh-nee").
Whole-word, case-insensitive. Private per user, in
/data/users/<uid>/pronunciations.json — a conversion applies its own owner's
rules (the owner travels on the job).
"""
import json
import os
import re

import paths


def _path(uid: str) -> str:
    return paths.user_file(uid, "pronunciations.json")


def _load(uid: str):
    try:
        with open(_path(uid), "r", encoding="utf-8") as f:
            items = json.load(f)
        return [i for i in items if isinstance(i, dict) and i.get("from")]
    except (OSError, json.JSONDecodeError):
        return []


def _write(uid: str, items):
    path = _path(uid)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=2)
    os.replace(tmp, path)


def list_all(uid: str):
    return _load(uid)


def save(uid: str, frm: str, to: str):
    """Add or update a rule (matched case-insensitively by `from`)."""
    frm = (frm or "").strip()
    to = (to or "").strip()
    if not frm:
        raise ValueError("Empty 'from' word")
    items = [i for i in _load(uid) if i["from"].lower() != frm.lower()]
    items.append({"from": frm, "to": to})
    items.sort(key=lambda i: i["from"].lower())
    _write(uid, items)
    return items


def delete(uid: str, frm: str) -> bool:
    items = _load(uid)
    keep = [i for i in items if i["from"].lower() != (frm or "").lower()]
    if len(keep) == len(items):
        return False
    _write(uid, keep)
    return True


def apply(text: str, uid: str) -> str:
    """Replace each of `uid`'s dictionary words (whole-word, case-insensitive)."""
    if not text or not uid:
        return text
    for it in _load(uid):
        frm, to = it["from"], it.get("to", "")
        # \b doesn't hug non-alphanumerics well; guard with lookarounds on word chars.
        text = re.sub(r"(?<!\w)" + re.escape(frm) + r"(?!\w)", to, text,
                      flags=re.IGNORECASE)
    return text
