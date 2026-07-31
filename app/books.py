"""Server-side "Book library" — a managed folder of source files (epub, pdf,
txt, md, docx) that can be converted one-by-one or in a batch.

Each user gets their own folder under /data/users/<uid>/books, so the share stays
drop-in friendly: copying files straight into it over SMB works just as well as
uploading through the UI. list_all() reconciles the on-disk folder with a small
JSON index on every read, so drop-ins appear and deletions disappear
automatically.
"""
import json
import os
import re
import shutil
import time
import uuid

import paths
from extract import SUPPORTED_EXTS


def _dir(uid: str) -> str:
    return paths.user_dir(uid, "books")


def _index(uid: str) -> str:
    return os.path.join(_dir(uid), ".books.json")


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


def _public(it: dict) -> dict:
    return {"id": it["id"], "name": it["name"], "filename": it["filename"],
            "ext": os.path.splitext(it["filename"])[1].lower(),
            "size": it.get("size", 0), "added": it.get("added", 0),
            "chapters": it.get("chapters"), "dtitle": it.get("dtitle")}


def _probe(path: str) -> dict:
    """Best-effort: detect the chapter count and embedded title so the UI can
    show them. Never fatal — an unparseable file just shows without them."""
    try:
        import extract as extractor
        chapters, dtitle = extractor.extract(path)
        return {"chapters": len(chapters), "dtitle": (dtitle or "").strip()[:200]}
    except Exception:  # noqa: BLE001
        return {}


def _reconcile(uid: str, items):
    """Sync the index against what's actually in this user's folder: keep ids for
    files still present, mint ids for new drop-ins, and forget entries whose file
    is gone."""
    books_dir = _dir(uid)
    by_name = {it["filename"]: it for it in items}
    out = []
    for fn in sorted(os.listdir(books_dir)):
        full = os.path.join(books_dir, fn)
        if fn.startswith(".") or not os.path.isfile(full):
            continue
        if os.path.splitext(fn)[1].lower() not in SUPPORTED_EXTS:
            continue
        it = by_name.get(fn) or {
            "id": uuid.uuid4().hex[:12], "filename": fn,
            "name": os.path.splitext(fn)[0][:120], "added": int(time.time())}
        it["size"] = os.path.getsize(full)
        out.append(it)
    return out


def list_all(uid: str):
    items = _load(uid)
    recon = _reconcile(uid, items)
    if recon != items:
        _write(uid, recon)
    return [_public(it) for it in
            sorted(recon, key=lambda x: x.get("name", "").lower())]


def _safe(filename: str) -> str:
    base, ext = os.path.splitext(os.path.basename(filename))
    base = re.sub(r"[^\w\s.-]", "", base).strip()
    base = re.sub(r"\s+", " ", base)[:120] or "book"
    return base + ext.lower()


def _unique(uid: str, filename: str) -> str:
    base, ext = os.path.splitext(filename)
    cand, n = filename, 1
    while os.path.exists(os.path.join(_dir(uid), cand)):
        n += 1
        cand = f"{base} ({n}){ext}"
    return cand


def save(uid: str, src_path: str, original_filename: str) -> dict:
    """Copy an uploaded file into the user's library under a safe, unique name
    and index it. Returns the public record. Raises ValueError on an unsupported
    extension."""
    ext = os.path.splitext(original_filename)[1].lower()
    if ext not in SUPPORTED_EXTS:
        raise ValueError(f"Unsupported file type: {ext}")
    fn = _unique(uid, _safe(original_filename))
    dest = os.path.join(_dir(uid), fn)
    shutil.copyfile(src_path, dest)
    items = _reconcile(uid, _load(uid))
    info = _probe(dest)
    for it in items:
        if it["filename"] == fn:
            it.update(info)
    _write(uid, items)
    rec = next((it for it in items if it["filename"] == fn), None)
    return _public(rec) if rec else {}


def get(uid: str, bid: str):
    if not bid:
        return None
    for it in _reconcile(uid, _load(uid)):
        if it["id"] == bid:
            return _public(it)
    return None


def path_for(uid: str, bid: str):
    """Resolve one of `uid`'s book ids to its source-file path (or None)."""
    if not bid:
        return None
    for it in _reconcile(uid, _load(uid)):
        p = os.path.join(_dir(uid), it["filename"])
        if it["id"] == bid and os.path.exists(p):
            return p
    return None


def delete(uid: str, bid: str) -> bool:
    items = _reconcile(uid, _load(uid))
    keep, removed = [], False
    for it in items:
        if it["id"] == bid:
            removed = True
            try:
                os.remove(os.path.join(_dir(uid), it["filename"]))
            except OSError:
                pass
        else:
            keep.append(it)
    if removed:
        _write(uid, keep)
    return removed
