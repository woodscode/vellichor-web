"""Vellichor — FastAPI app: routes, uploads, conversion jobs, downloads.

Every request runs as a signed-in account (see auth.py / users.py) and every
route below is scoped to that account: stories, presets, pronunciations, saved
voices, the book library and the conversion history are all private. The TTS
models, voice samples and ambience beds are shared, because they're impersonal
and expensive.
"""
import os
import shutil
import threading
import time
import uuid

from fastapi import (FastAPI, Request, UploadFile, File, Form, HTTPException,
                     Depends)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import (JSONResponse, FileResponse, HTMLResponse,
                               RedirectResponse, Response)
from fastapi.staticfiles import StaticFiles

import auth
import users
import migrate
import paths
import ratelimit
import voices as voicecat
import cast as castmod
import ambience as amb
import smartcast
import engines
import myvoices
import books
import presets
import stories
import pronunciations as pron
import convert
import gpu
from tts import ENGINE

# Accounts and the single-user → per-user data move have to be settled before
# the job manager reads /data/jobs.json, so this runs between the imports.
migrate.run()

from jobs import MANAGER  # noqa: E402

DATA_DIR = paths.DATA_DIR
UPLOAD_DIR = paths.UPLOAD_DIR
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
os.makedirs(UPLOAD_DIR, exist_ok=True)

app = FastAPI(title="Vellichor")

# Pre-generate samples for the story-recommended voices in the background.
_PREWARM = [v["id"] for v in voicecat.VOICES if v["story"]]
threading.Thread(target=ENGINE.prewarm, args=(_PREWARM,), daemon=True).start()
# Generate the procedural ambience beds, and fetch the recording soundpack
# (lazy, idempotent — retries any beds a previous run couldn't download).
threading.Thread(target=amb.ensure_builtins, daemon=True).start()
threading.Thread(target=amb.ensure_soundpack, daemon=True).start()


# ---- auth middleware ----------------------------------------------------
PUBLIC_PATHS = {"/login", "/api/login", "/favicon.ico", "/healthz"}


@app.middleware("http")
async def auth_guard(request: Request, call_next):
    """Resolve the caller once per request and hang them off request.state, so
    the route dependencies below don't each re-check the cookie."""
    path = request.url.path
    if path.startswith("/static/"):
        # Static assets are public, but tell the browser to revalidate every
        # load (cheap 304s via ETag). Without this, browsers heuristically cache
        # app.js/style.css and serve stale UI after a deploy.
        resp = await call_next(request)
        resp.headers["Cache-Control"] = "no-cache"
        return resp
    request.state.user = auth.current_user(request)
    if path in PUBLIC_PATHS:
        return await call_next(request)
    if request.state.user is None:
        if path.startswith("/api/"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return RedirectResponse("/login")
    return await call_next(request)


# ---- request identity ---------------------------------------------------
def current_user(request: Request) -> dict:
    """The signed-in account. The middleware has already turned "nobody" into a
    401/redirect, so this only guards routes reached another way."""
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(401, "Not signed in")
    return user


def admin_user(request: Request) -> dict:
    user = current_user(request)
    if user.get("role") != "admin":
        raise HTTPException(403, "Admins only")
    return user


# ---- pages --------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/login", response_class=HTMLResponse)
def login_page():
    if not auth.enabled():
        return RedirectResponse("/")     # no passwords set — nothing to sign in to
    return FileResponse(os.path.join(STATIC_DIR, "login.html"))


@app.post("/api/login")
async def login(request: Request):
    body = await request.json()
    username = body.get("username", "")
    ip = ratelimit.client_ip(request)

    # Rate-limit *before* hashing. scrypt deliberately costs ~50ms, and that runs
    # in the threadpool — checking first means a flood of guesses is answered
    # instantly instead of tying up a worker per attempt.
    wait = ratelimit.locked_for(ip, username)
    if wait:
        raise HTTPException(429, detail=f"Too many failed attempts. Try again in "
                                       f"{_human_wait(wait)}.",
                            headers={"Retry-After": str(wait)})

    user = await run_in_threadpool(auth.check_credentials, username,
                                  body.get("password", ""))
    if not user:
        locked = ratelimit.record_failure(ip, username)
        print(f"[auth] failed sign-in for {username!r} from {ip}"
              + (f" — locked out for {locked}s" if locked else ""), flush=True)
        if locked:
            raise HTTPException(429, detail=f"Too many failed attempts. Try again "
                                           f"in {_human_wait(locked)}.",
                                headers={"Retry-After": str(locked)})
        raise HTTPException(status_code=401, detail="Wrong username or password")
    ratelimit.record_success(ip, username)
    return auth.set_session(JSONResponse({"ok": True}), user)


def _human_wait(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} second{'' if seconds == 1 else 's'}"
    mins = seconds // 60
    return f"{mins} minute{'' if mins == 1 else 's'}"


@app.post("/api/logout")
def logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE)
    return resp


# ---- account ------------------------------------------------------------
@app.get("/api/me")
def whoami(user: dict = Depends(current_user)):
    return {"user": {"username": user["username"], "name": user.get("name", ""),
                     "role": user.get("role", "user"),
                     "has_password": bool(user.get("pw"))},
            "auth": auth.enabled()}


@app.post("/api/password")
async def change_password(request: Request, user: dict = Depends(current_user)):
    """Change your own password. The current one is required — unless you don't
    have one yet, which is how a passwordless install turns on sign-in."""
    body = await request.json()
    new = body.get("new", "")
    # scrypt blocks for ~50ms; keep both hashes off the event loop.
    if user.get("pw") and not await run_in_threadpool(
            users.verify, user["username"], body.get("current", "")):
        raise HTTPException(403, "Current password is wrong")
    try:
        await run_in_threadpool(users.set_password, user["id"], new)
    except ValueError as e:
        raise HTTPException(400, str(e))
    # The old session cookie is dead the moment the hash changes, so hand back a
    # fresh one rather than bouncing the user to the login page.
    fresh = users.get(user["id"])
    return auth.set_session(JSONResponse({"ok": True, "auth": auth.enabled()}), fresh)


# ---- user management (admins only) --------------------------------------
@app.get("/api/users")
def users_list(admin: dict = Depends(admin_user)):
    return {"users": users.list_all(), "me": admin["username"]}


@app.post("/api/users")
async def users_create(request: Request, admin: dict = Depends(admin_user)):
    body = await request.json()
    if not admin.get("pw"):
        # Adding a passworded account switches sign-in on for everyone; an admin
        # without a password would lock themselves out.
        raise HTTPException(400, "Set a password on your own account first — "
                                 "otherwise you'll be locked out once sign-in "
                                 "turns on.")
    try:
        rec = await run_in_threadpool(users.create, body.get("username", ""),
                                      body.get("password", ""),
                                      body.get("name", ""),
                                      body.get("role", "user"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return rec


@app.post("/api/users/{uid}/password")
async def users_set_password(uid: str, request: Request,
                             admin: dict = Depends(admin_user)):
    """Admin password reset — no current password needed, and it signs that user
    out of every existing session."""
    body = await request.json()
    if not users.get(uid):
        raise HTTPException(404, "No such user")
    try:
        await run_in_threadpool(users.set_password, uid, body.get("password", ""))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/users/{uid}/role")
async def users_set_role(uid: str, request: Request,
                         admin: dict = Depends(admin_user)):
    body = await request.json()
    if not users.get(uid):
        raise HTTPException(404, "No such user")
    try:
        users.set_role(uid, body.get("role", "user"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.delete("/api/users/{uid}")
def users_delete(uid: str, admin: dict = Depends(admin_user)):
    """Delete an account along with everything it owns: its private folder
    (stories, presets, voices, books) and its conversion history."""
    if uid == admin["id"]:
        raise HTTPException(400, "You can't delete your own account")
    if not users.get(uid):
        raise HTTPException(404, "No such user")
    MANAGER.purge_owner(uid)
    try:
        users.delete(uid)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


# ---- voices -------------------------------------------------------------
@app.get("/api/voices")
def list_voices():
    return {"voices": voicecat.VOICES, "default": voicecat.DEFAULT_VOICE,
            "device": ENGINE.device}


@app.get("/api/engines")
def list_engines():
    """TTS backends the UI can offer (Kokoro always; Chatterbox if installed)."""
    return engines.list_ui()


# ---- saved "My Voices" (cloning references) -----------------------------
@app.get("/api/myvoices")
def myvoices_list(user: dict = Depends(current_user)):
    return {"voices": myvoices.list_all(user["id"])}


@app.post("/api/myvoices")
async def myvoices_add(name: str = Form(...), audio: UploadFile = File(...),
                       user: dict = Depends(current_user)):
    """Save a recorded/uploaded clip as a reusable cloning voice."""
    if not audio or not audio.filename:
        raise HTTPException(400, "No audio provided")
    tmp = os.path.join(UPLOAD_DIR, f"rec_{uuid.uuid4().hex}")
    with open(tmp, "wb") as f:
        shutil.copyfileobj(audio.file, f)
    try:
        return await run_in_threadpool(myvoices.save, user["id"], name, tmp)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"Could not save voice: {e}")
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


@app.delete("/api/myvoices/{vid}")
def myvoices_delete(vid: str, user: dict = Depends(current_user)):
    if not myvoices.delete(user["id"], vid):
        raise HTTPException(404, "No such voice")
    return {"ok": True}


@app.get("/api/myvoices/{vid}/sample")
def myvoices_sample(vid: str, user: dict = Depends(current_user)):
    path = myvoices.path_for(user["id"], vid)
    if not path:
        raise HTTPException(404, "No such voice")
    return FileResponse(path, media_type="audio/wav")


# ---- book library (import folder / batch conversion) -------------------
@app.get("/api/books")
def books_list(user: dict = Depends(current_user)):
    return {"books": books.list_all(user["id"])}


@app.post("/api/books")
async def books_add(files: list[UploadFile] = File(...),
                    user: dict = Depends(current_user)):
    """Import one or more source files into the library. Unsupported files in
    the batch are skipped, not fatal (so a whole-folder upload just works)."""
    from extract import SUPPORTED_EXTS
    added, skipped = [], []
    for uf in files:
        if not uf or not uf.filename:
            continue
        ext = os.path.splitext(uf.filename)[1].lower()
        if ext not in SUPPORTED_EXTS:
            skipped.append(uf.filename)
            continue
        tmp = os.path.join(UPLOAD_DIR, f"bk_{uuid.uuid4().hex}{ext}")
        with open(tmp, "wb") as f:
            shutil.copyfileobj(uf.file, f)
        try:
            added.append(await run_in_threadpool(books.save, user["id"], tmp,
                                                 uf.filename))
        except Exception:  # noqa: BLE001
            skipped.append(uf.filename)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
    return {"added": added, "skipped": skipped}


@app.delete("/api/books/{bid}")
def books_delete(bid: str, user: dict = Depends(current_user)):
    if not books.delete(user["id"], bid):
        raise HTTPException(404, "No such book")
    return {"ok": True}


# ---- pronunciation dictionary -------------------------------------------
@app.get("/api/pronunciations")
def pron_list(user: dict = Depends(current_user)):
    return {"rules": pron.list_all(user["id"])}


@app.post("/api/pronunciations")
async def pron_add(request: Request, user: dict = Depends(current_user)):
    body = await request.json()
    try:
        rules = pron.save(user["id"], body.get("from", ""), body.get("to", ""))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"rules": rules}


@app.delete("/api/pronunciations/{frm}")
def pron_delete(frm: str, user: dict = Depends(current_user)):
    from urllib.parse import unquote
    if not pron.delete(user["id"], unquote(frm)):
        raise HTTPException(404, "No such rule")
    return {"ok": True}


# ---- setting presets ----------------------------------------------------
@app.get("/api/presets")
def presets_list(user: dict = Depends(current_user)):
    return {"presets": presets.list_all(user["id"])}


@app.post("/api/presets")
async def presets_add(request: Request, user: dict = Depends(current_user)):
    body = await request.json()
    try:
        rec = presets.save(user["id"], body.get("name", ""),
                           body.get("settings", {}), body.get("id"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return rec


@app.delete("/api/presets/{pid}")
def presets_delete(pid: str, user: dict = Depends(current_user)):
    if not presets.delete(user["id"], pid):
        raise HTTPException(404, "No such preset")
    return {"ok": True}


# ---- saved stories (My Stories) -----------------------------------------
@app.get("/api/stories")
def stories_list(user: dict = Depends(current_user)):
    return {"stories": stories.list_all(user["id"])}


@app.get("/api/stories/{sid}")
def stories_get(sid: str, user: dict = Depends(current_user)):
    s = stories.get(user["id"], sid)
    if not s:
        raise HTTPException(404, "No such story")
    return {"id": s["id"], "title": s.get("title", ""), "text": s.get("text", "")}


@app.post("/api/stories")
async def stories_save(request: Request, user: dict = Depends(current_user)):
    body = await request.json()
    try:
        return stories.save(user["id"], body.get("id"), body.get("title", ""),
                            body.get("text", ""))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.delete("/api/stories/{sid}")
def stories_delete(sid: str, user: dict = Depends(current_user)):
    if not stories.delete(user["id"], sid):
        raise HTTPException(404, "No such story")
    return {"ok": True}


@app.get("/api/voice-sample/{voice}")
def voice_sample(voice: str):
    if not voicecat.is_valid(voice):
        raise HTTPException(404, "Unknown voice")
    try:
        path = ENGINE.ensure_sample(voice)
    except gpu.GpuBusy as e:
        raise HTTPException(503, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"Sample generation failed: {e}")
    return FileResponse(path, media_type="audio/mpeg")


@app.post("/api/analyze")
async def analyze_cast(request: Request):
    """Detect speaking characters in pasted text for the cast panel."""
    body = await request.json()
    text = (body.get("text") or "").strip()
    if not text:
        return {"characters": [], "has_markup": False}
    characters = await run_in_threadpool(castmod.detect_characters, text)
    return {"characters": characters,
            "has_markup": castmod.has_markup(text)}


@app.get("/api/smartcast/status")
def smartcast_status():
    return {"available": smartcast.available(), "model": smartcast.MODEL}


@app.post("/api/smartcast")
async def smartcast_analyze(request: Request):
    """AI speaker attribution: returns [Name]-tagged text + characters."""
    body = await request.json()
    text = (body.get("text") or "").strip()
    if not text:
        return {"tagged": "", "characters": []}
    # Both calls do blocking network/inference work; run them off the event loop
    # (in the threadpool) so one Smart cast can't freeze the whole server.
    if not await run_in_threadpool(smartcast.available):
        raise HTTPException(503, "AI model not ready yet (Ollama still loading or "
                                 "the model is downloading). Try again shortly.")
    try:
        return await run_in_threadpool(smartcast.analyze, text)
    except gpu.GpuBusy as e:
        raise HTTPException(503, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"Smart cast failed: {e}")


def _extract_blocking(file_obj, ext):
    """Copy an upload to a temp file and extract chapters (blocking)."""
    from extract import extract as do_extract
    tmp = os.path.join(UPLOAD_DIR, f"ex_{uuid.uuid4().hex}{ext}")
    with open(tmp, "wb") as f:
        shutil.copyfileobj(file_obj, f)
    try:
        return do_extract(tmp)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


@app.post("/api/extract")
async def extract_endpoint(file: UploadFile = File(...)):
    """Extract an uploaded file to [#-chaptered] plain text for cast analysis."""
    if not file or not file.filename:
        raise HTTPException(400, "No file provided")
    from extract import SUPPORTED_EXTS
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in SUPPORTED_EXTS:
        raise HTTPException(400, f"Unsupported file type: {ext}")
    # File parsing (epub/pdf) is blocking — keep it off the event loop.
    chapters, title = await run_in_threadpool(_extract_blocking, file.file, ext)
    text = "\n\n".join(f"# {c['title']}\n{c['text']}" for c in chapters)
    return {"text": text, "title": title, "chapters": len(chapters)}


@app.get("/api/ambience")
def ambience_list():
    return {"beds": amb.list_beds()}


@app.get("/api/ambience-sample/{bed_id}")
def ambience_sample(bed_id: str):
    path = amb.path_for(bed_id)
    if not path:
        raise HTTPException(404, "Unknown ambience bed")
    return FileResponse(path, media_type="audio/wav")


@app.post("/api/preview")
async def preview(
    voice: str = Form(...),
    engine: str = Form("kokoro"),
    reference_voice: str = Form(""),
    speed: float = Form(1.0),
    exaggeration: float = Form(0.5),
    loudness: float = Form(0.0),
    text: str = Form(""),
    reference_file: UploadFile = File(None),
    user: dict = Depends(current_user),
):
    """Preview a short snippet with the *exact* engine/voice/loudness/reference
    the user has selected — so a slow Chatterbox render isn't a surprise."""
    if not voicecat.is_valid(voice):
        raise HTTPException(400, "Unknown voice")
    text = (text or "").strip()
    if not text:
        raise HTTPException(400, "Nothing to preview")
    out_dir = os.path.join(UPLOAD_DIR, "prev_" + uuid.uuid4().hex)
    os.makedirs(out_dir, exist_ok=True)
    ref_path = None
    if reference_file is not None and reference_file.filename:
        rext = os.path.splitext(reference_file.filename)[1].lower()
        if rext in (".wav", ".mp3", ".m4a", ".ogg", ".flac", ".webm"):
            ref_path = os.path.join(out_dir, "reference" + rext)
            with open(ref_path, "wb") as f:
                shutil.copyfileobj(reference_file.file, f)
    job_like = {
        "owner": user["id"],
        "engine": engine, "voice": voice, "speed": speed,
        "exaggeration": exaggeration, "loudness": loudness,
        "reference_path": ref_path, "reference_voice": reference_voice or "",
    }
    try:
        mp3 = await run_in_threadpool(convert.render_preview, job_like, text, out_dir)
    except gpu.GpuBusy as e:
        raise HTTPException(503, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"Preview failed: {e}")
    return FileResponse(mp3, media_type="audio/mpeg",
                        background=_cleanup_dir(out_dir))


def _cleanup(path):
    from starlette.background import BackgroundTask

    def rm():
        time.sleep(30)
        try:
            os.remove(path)
        except OSError:
            pass
    return BackgroundTask(lambda: threading.Thread(target=rm, daemon=True).start())


def _cleanup_dir(path):
    from starlette.background import BackgroundTask

    def rm():
        time.sleep(60)
        shutil.rmtree(path, ignore_errors=True)
    return BackgroundTask(lambda: threading.Thread(target=rm, daemon=True).start())


# ---- conversion ---------------------------------------------------------
@app.post("/api/convert")
async def convert_endpoint(
    request: Request,
    voice: str = Form(...),
    engine: str = Form("kokoro"),
    reference_voice: str = Form(""),
    speed: float = Form(1.0),
    exaggeration: float = Form(0.5),
    loudness: float = Form(-16.0),
    title: str = Form(""),
    author: str = Form("Vellichor"),
    formats: str = Form("m4b,mp3"),
    export_abs: bool = Form(False),
    text: str = Form(""),
    multivoice: bool = Form(False),
    cast: str = Form(""),
    book_id: str = Form(""),
    ambience: str = Form(""),
    ambience_volume: float = Form(0.12),
    ducking: bool = Form(True),
    file: UploadFile = File(None),
    cover: UploadFile = File(None),
    ambience_file: UploadFile = File(None),
    reference_file: UploadFile = File(None),
    user: dict = Depends(current_user),
):
    if not voicecat.is_valid(voice):
        raise HTTPException(400, "Unknown voice")

    cast_map = {}
    if multivoice and cast:
        import json as _json
        try:
            raw = _json.loads(cast)
            cast_map = {k: v for k, v in raw.items() if voicecat.is_valid(v)}
        except Exception:
            cast_map = {}

    jid = uuid.uuid4().hex
    workdir = os.path.join(DATA_DIR, "jobs", jid)
    os.makedirs(workdir, exist_ok=True)

    source = None
    if file is not None and file.filename:
        ext = os.path.splitext(file.filename)[1].lower()
        from extract import SUPPORTED_EXTS
        if ext not in SUPPORTED_EXTS:
            raise HTTPException(400, f"Unsupported file type: {ext}")
        source = os.path.join(workdir, "input" + ext)
        with open(source, "wb") as f:
            shutil.copyfileobj(file.file, f)
        if not title:
            title = os.path.splitext(file.filename)[0]
    elif book_id:
        bpath = books.path_for(user["id"], book_id)
        if not bpath:
            raise HTTPException(404, "No such book in the library")
        ext = os.path.splitext(bpath)[1].lower()
        source = os.path.join(workdir, "input" + ext)
        shutil.copyfile(bpath, source)
        if not title:
            rec = books.get(user["id"], book_id)
            title = (rec or {}).get("name") or os.path.splitext(os.path.basename(bpath))[0]
    elif not text.strip():
        raise HTTPException(400, "Provide some text or a file to convert.")

    cover_path = None
    if cover is not None and cover.filename:
        cext = os.path.splitext(cover.filename)[1].lower()
        if cext in (".jpg", ".jpeg", ".png"):
            cover_path = os.path.join(workdir, "cover" + cext)
            with open(cover_path, "wb") as f:
                shutil.copyfileobj(cover.file, f)

    # Uploaded ambience track takes precedence over a built-in/library bed id
    ambience_path = None
    if ambience_file is not None and ambience_file.filename:
        aext = os.path.splitext(ambience_file.filename)[1].lower()
        if aext in amb.AUDIO_EXTS:
            ambience_path = os.path.join(workdir, "ambience" + aext)
            with open(ambience_path, "wb") as f:
                shutil.copyfileobj(ambience_file.file, f)

    # Optional custom reference clip for a cloning engine (e.g. Chatterbox)
    reference_path = None
    if reference_file is not None and reference_file.filename:
        rext = os.path.splitext(reference_file.filename)[1].lower()
        if rext in (".wav", ".mp3", ".m4a", ".ogg", ".flac", ".webm"):
            reference_path = os.path.join(workdir, "reference" + rext)
            with open(reference_path, "wb") as f:
                shutil.copyfileobj(reference_file.file, f)

    # Human-readable label for the Conversions list — reflects the engine and the
    # actual voice used (a cloned/recorded voice, not the underlying Kokoro pick).
    eng = engines.resolve(engine)
    vname = (voicecat.get(voice) or {}).get("name", voice)
    if eng == "chatterbox":
        if reference_voice:
            rv = next((x for x in myvoices.list_all(user["id"])
                       if x["id"] == reference_voice), None)
            src = (rv or {}).get("name") or "Saved voice"
        elif reference_path:
            src = "Custom clip"
        else:
            src = vname
        voice_label = f"{src} · Chatterbox"
    else:
        voice_label = vname

    spec = {
        "id": jid,
        "owner": user["id"],
        "source": source,
        "text": text,
        "title": title or "Story",
        "author": author or "Vellichor",
        "voice": voice,
        "engine": eng,
        "voice_label": voice_label,
        "speed": max(0.5, min(2.0, speed)),
        "exaggeration": max(0.0, min(1.0, exaggeration)),
        "reference_path": reference_path,
        "reference_voice": reference_voice or "",
        "loudness": max(-24.0, min(0.0, loudness)),   # LUFS target; 0 = off
        "formats": [f for f in formats.split(",") if f in ("m4b", "mp3")] or ["m4b"],
        "export_abs": bool(export_abs),
        "cover": cover_path,
        "multivoice": bool(multivoice),
        "cast": cast_map,
        "ambience_id": ambience or "",
        "ambience_path": ambience_path,
        "ambience_volume": max(0.0, min(1.0, ambience_volume)),
        "ducking": bool(ducking),
    }
    return MANAGER.create(spec)


@app.get("/api/jobs")
def jobs_list(user: dict = Depends(current_user)):
    return {"jobs": MANAGER.list(user["id"])}


@app.get("/api/jobs/{jid}")
def job_get(jid: str, user: dict = Depends(current_user)):
    job = MANAGER.get(jid, user["id"])
    if not job:
        raise HTTPException(404, "No such job")
    return job


@app.post("/api/jobs/{jid}/cancel")
def job_cancel(jid: str, user: dict = Depends(current_user)):
    if not MANAGER.cancel(jid, user["id"]):
        raise HTTPException(404, "No active job to cancel")
    return {"ok": True}


@app.delete("/api/jobs/{jid}")
def job_delete(jid: str, user: dict = Depends(current_user)):
    if not MANAGER.delete(jid, user["id"]):
        raise HTTPException(404, "No such job")
    return {"ok": True}


@app.get("/api/download/{jid}/{name}")
def download(jid: str, name: str, user: dict = Depends(current_user)):
    # Someone else's job id resolves to nothing here, so a guessed download URL
    # is a 404 rather than a copy of their audiobook.
    path = MANAGER.find_output(jid, name, user["id"])
    if not path:
        raise HTTPException(404, "File not found")
    return FileResponse(path, filename=name, media_type="application/octet-stream")


@app.get("/healthz")
async def health():
    # Async so the liveness probe answers off the event loop — a long conversion
    # holding the GPU can park every sync/threadpool worker, but this must not lie.
    return {"ok": True, "device": ENGINE.device}


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
