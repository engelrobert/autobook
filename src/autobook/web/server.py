"""Local web UI: book library, new book from a folder, questions and settings, AI run, review
with page previews, export and print file.

Binds to 127.0.0.1 only and requires a random one-time token (passed in the URL once, then kept
in a cookie), so other local users or web pages cannot drive it. A book is a work directory in the
library folder (default ~/autobook); other work directories can be added with `autobook ui --add`.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import secrets
import sqlite3
import string
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from importlib import resources
from pathlib import Path

from fastapi import Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response

from autobook.brief.models import Brief, Question, read_brief
from autobook.brief.questions import (
    apply_answers,
    build_questions,
    favourite_counter,
    suggested_target,
)
from autobook.catalog import Catalog
from autobook.cluster.folders import clean_label
from autobook.discover.favourites import FOLDER_WORDS
from autobook.discover.walk import IMAGE_EXTS
from autobook.export.profile import load_profile
from autobook.files import read_json, remove_tree, set_aside, warn_once, write_json, write_text
from autobook.jobs import Jobs, Stopped, unstoppable
from autobook.library import (
    KEEP_DAYS,
    RELEASE,
    HoldsPhotos,
    NoSpace,
    bring_back,
    copy_book,
    delete_book,
    empty_old_trash,
    free_name,
    list_books,
    made_from,
    outside,
    photo_folders,
    register_book,  # noqa: F401 - used by the command line and the tests from here
    remove_for_good,
    set_shelf_name,
    shelf_name,
    shown_name,
    trash,
    trash_count,
)
from autobook.pipeline.relocate import MARKER
from autobook.plan import history
from autobook.plan.models import BookPlan
from autobook.settings import Work
from autobook.thumbs import MID_SIZE, ensure_thumb, preview_of

log = logging.getLogger("autobook.web")

PID = re.compile(r"^p[0-9a-f]{15}$")
COOKIE = "autobook_token"
UPDATE_EVERY_S = 6 * 3600  # how often the running app looks for a new version
TRASH_EVERY_S = 24 * 3600  # how often it looks for deleted books that have been in the trash long enough
NEW_PHOTOS_USD = 0.25  # the AI looks at new photos by itself when that costs no more than this
NAME_LENGTH = 120  # characters of a book's name on the shelf
QUESTIONS_META = "questions_meta.json"  # language of the saved questions, and whether the AI wrote them
STATIC = re.compile(r"^(?:[a-z0-9_-]+/){0,2}[a-z0-9_.-]+\.(js|css|json|woff2|svg)$")
MEDIA = {"js": "text/javascript", "css": "text/css", "json": "application/json", "woff2": "font/woff2",
         "svg": "image/svg+xml"}
PAGE_FILE = re.compile(r"^pg-[0-9a-fx-]+\.jpg$")
THUMB_SIZES = (320, MID_SIZE, 1024)
DATE_NAME = re.compile(r"^\s*(\d{4})[-_.]?(\d{2})(?:[-_.]?(\d{2}))?"
                       r"(?:\s*(?:bis|to|–|-)\s*(?:(\d{4})[-_.]?)?(\d{2})(?:[-_.]?(\d{2}))?)?")
WALK_LIMIT = 6000  # files looked at per folder tile (photo count and previews)


def plan_damage(work: Work) -> str | None:
    """Why the book's plan cannot be read, or None. The plan is the person's own work: a damaged one must
    never look like a book without a plan, or the next step would replace it."""
    if not work.plan.exists():
        return None
    try:
        BookPlan.load(work.plan)
    except ValueError as e:  # not JSON, or not a plan
        return f"{work.plan.name}: {str(e).splitlines()[0]}"
    return None


def _mtime(p: Path) -> float:
    return p.stat().st_mtime if p.exists() else 0.0


def freshness(work: Work) -> dict:
    """Whether the pages and the print file still match the plan (both are made again on demand)."""
    from autobook.export.fotobuch import BEFORE, template_current

    manifest = read_json(work.manifest)
    if not manifest or (work.root / BEFORE).exists():  # there is none, or it is being made (or was never finished)
        return {"layout_outdated": True, "print_outdated": True}

    project = Path(manifest["project_dir"])
    pdf, final = _mtime(project / "book.pdf"), _mtime(project / "book_final.pdf")
    layout_outdated = not pdf or _mtime(work.plan) > pdf or not template_current(project)
    return {"layout_outdated": layout_outdated,
            "print_outdated": layout_outdated or not final or final < pdf or not (work.root / RELEASE).exists()}


def plan_now(work: Work) -> dict | None:
    """The saved plan, with the pages as they are laid out now (they are not written into the plan
    after each layout: that would make the layout look out of date)."""
    plan, manifest = read_json(work.plan), read_json(work.manifest)
    if plan and manifest and manifest.get("pages") and not freshness(work)["layout_outdated"]:
        for ch in plan.get("chapters", []):
            if ch["id"] in manifest["pages"]:
                ch["laid_out"] = manifest["pages"][ch["id"]]
    return plan


def book_info(name: str, work: Work) -> dict:
    summary = read_json(work.summary)
    plan = read_json(work.plan)
    manifest = read_json(work.manifest)
    fresh = freshness(work)
    printed = manifest and not fresh["print_outdated"]
    state = ("printed" if printed else "exported" if manifest else "planned" if plan
             else "scanned" if summary else "new")
    cat = Catalog(work.catalog) if work.catalog.exists() else None
    roots = cat.kv_get("roots", []) if cat else []
    if cat:
        cat.close()
    profile = (plan or {}).get("book", {}).get("profile") or read_json(work.brief, {}).get("profile") or "square-21"
    in_book = sum(len(c.get("photos", [])) + (1 if (c.get("divider") or {}).get("photo") else 0)
                  for c in (plan or {}).get("chapters", []))
    return {"name": name, "state": state, "folder": roots[0] if roots else None, "profile": profile,
            "in_book": in_book,
            "layout_outdated": fresh["layout_outdated"], "print_outdated": fresh["print_outdated"],
            "photos": (summary or {}).get("photos"), "date_from": (summary or {}).get("date_from"),
            "date_to": (summary or {}).get("date_to"),
            "title": (plan or {}).get("book", {}).get("title"), "label": shelf_name(work),
            "cover": (plan or {}).get("book", {}).get("cover_photo") or _sample_photo(summary),
            "updated": max((p.stat().st_mtime for p in (work.plan, work.summary, work.brief) if p.exists()),
                           default=0)}


def shelf_card(name: str, work: Work) -> dict:
    """book_info for the shelf: a book that cannot be read says so and leaves the others alone."""
    try:
        info, why = book_info(name, work), plan_damage(work)
    except Exception as e:  # noqa: BLE001 - whatever is wrong with this one book
        info, why = {}, f"{type(e).__name__}: {e}"
    if why:
        warn_once(log, "the book %r cannot be read: %s", name, why)
        info = {"name": name, "profile": "square-21", "in_book": 0, "photos": 0, "date_from": None, "date_to": None,
                "title": None, "label": None, "cover": None, "updated": _mtime(work.plan), "folder": None, "layout_outdated": True,
                "print_outdated": True, **info, "state": "damaged"}
    return info


def _sample_photo(summary: dict | None) -> str | None:
    """A photo for the card of a book without a plan yet: the first sample of its biggest event."""
    events = [e for e in (summary or {}).get("events", []) if e.get("sample")]
    return max(events, key=lambda e: e["n"])["sample"][0] if events else None


def fs_roots() -> list[dict]:
    home = Path.home()
    roots = [home] + [home / n for n in ("Pictures", "Bilder", "Photos", "Fotos") if (home / n).is_dir()]
    if sys.platform == "win32":
        roots += [Path(f"{d}:\\") for d in string.ascii_uppercase if Path(f"{d}:\\").exists()]
    return [{"name": str(r), "path": str(r)} for r in roots]


def name_dates(name: str) -> tuple[str | None, str | None]:
    """'2025-08-30 bis 09-06 Urlaub' -> ('2025-08-30', '2025-09-06'); '2026-07 Portugal' -> ('2026-07', '2026-07')."""
    m = DATE_NAME.match(name)
    if not m:
        return None, None
    y, mo, d, y2, mo2, d2 = m.groups()
    if not (1 <= int(mo) <= 12):
        return None, None
    start = f"{y}-{mo}" + (f"-{d}" if d else "")
    end = f"{y2 or y}-{mo2}" + (f"-{d2}" if d2 else "") if mo2 and 1 <= int(mo2) <= 12 else start
    return start, end


def folder_card(d: Path) -> dict:
    """What a folder tile shows: photos below it (bounded), 3 previews, favourite marks, name and dates."""
    photos, previews, favs, subs, seen, more = 0, [], False, 0, 0, False
    for root, dirnames, files in os.walk(d):
        dirnames[:] = sorted(n for n in dirnames if not n.startswith("."))
        if root == str(d):
            subs = len(dirnames)
        if any(FOLDER_WORDS.search(n) for n in dirnames):
            favs = True
        for f in sorted(files):
            seen += 1
            if Path(f).suffix.lower() in IMAGE_EXTS:
                photos += 1
                favs = favs or f.startswith("+")
                if len(previews) < 3 and photos % 7 == 1:  # spread out a little instead of a burst
                    previews.append(str(Path(root) / f))
        if seen > WALK_LIMIT:
            more = True
            break
    start, end = name_dates(d.name)
    return {"name": d.name, "label": clean_label(d.name) or d.name, "path": str(d), "photos": photos,
            "more": more, "subfolders": subs, "previews": previews, "favourites": favs,
            "date_from": start, "date_to": end}


def _folder_key(path) -> str:
    """A folder as a comparable key (resolved; case-insensitive on Windows)."""
    p = Path(path).expanduser()
    try:
        p = p.resolve()
    except OSError:
        pass
    return os.path.normcase(str(p))


def book_folders(library: Path) -> dict[str, str]:
    """Photo folder -> the book made from it, to recognise a folder that is picked again."""
    out: dict[str, str] = {}
    for name, work in list_books(library).items():
        for r in made_from(work):
            out.setdefault(_folder_key(r), name)
    return out


def plan_version(work: Work) -> str | None:
    """What a page's plan is based on, to notice that the book was changed somewhere else meanwhile."""
    return history.signature(BookPlan.load(work.plan)) if work.plan.exists() else None


NOT_WORTH_MENTIONING = ("duplicate of", "too small")  # the same file twice, icons
SKIPPED_NAMES = 30  # names shown per reason


def skipped_photos(errors: list) -> list[dict]:
    """The photos a scan left out, by reason: [{why: cloud | large | broken, n, files}]."""
    found: dict[str, list[str]] = {}
    for path, why in errors:
        if not why.startswith(NOT_WORTH_MENTIONING):
            kind = "cloud" if why.startswith("cloud-only") else "large" if why.startswith("larger than") else "broken"
            found.setdefault(kind, []).append(Path(path).name)
    return [{"why": k, "n": len(found[k]), "files": sorted(found[k])[:SKIPPED_NAMES]}
            for k in ("cloud", "broken", "large") if k in found]


def list_dir(path: Path) -> dict:
    """Sub-folders as tiles for the folder picker, and the photos directly inside this folder."""
    dirs = []
    for d in sorted(path.iterdir(), key=lambda x: x.name.lower()):
        if not d.is_dir() or d.name.startswith("."):
            continue
        try:
            dirs.append(folder_card(d))
        except OSError:
            continue
    here = sum(1 for f in path.iterdir() if f.suffix.lower() in IMAGE_EXTS)
    return {"path": str(path), "name": path.name or str(path), "label": clean_label(path.name) or path.name,
            "parent": str(path.parent) if path.parent != path else None, "photos_here": here, "dirs": dirs}


def create_app(library: Path, token: str, *, ai_factory: Callable | None = None, updater=None,
               key_check: Callable[[str], str] | None = None) -> FastAPI:
    """ai_factory(work, effort) -> AIClient, or None while no API key is set; ai_factory.ready()
    (optional) says whether one is set. updater: autobook.update.Updater (None: no updates).
    key_check(key) -> "ok" | "invalid" | "unchecked" (default: ask OpenAI)."""
    from autobook.update import Updater

    updater = updater or Updater()
    key_check = key_check or check_key
    library = Path(library)
    library.mkdir(parents=True, exist_ok=True)
    app = FastAPI(title="autobook", docs_url=None, redoc_url=None, openapi_url=None)
    locks: dict[str, threading.Lock] = {}
    jobs = app.state.jobs = Jobs()
    making = threading.Lock()  # book folders appear and disappear one at a time
    refilled: dict[str, str] = {}  # book -> version of its plan before autobook itself added photos
    static = resources.files("autobook.web").joinpath("static")

    def auth(request: Request) -> None:
        got = (request.cookies.get(COOKIE) or request.headers.get("x-autobook-token")
               or request.query_params.get("t"))
        if not got or not secrets.compare_digest(got, token):
            raise HTTPException(403, "missing or wrong token: open the URL printed by `autobook ui`")

    def book(name: str) -> Work:
        books = list_books(library)
        if name not in books:
            raise HTTPException(404, f"no book called {name!r}")
        return books[name]

    def lock(name: str) -> threading.Lock:
        """Held while the book's plan or photos change."""
        return locks.setdefault(name, threading.Lock())

    def project_lock(name: str) -> threading.Lock:
        """Held while Fotobuch works on the book: changes can be saved while the print file is being made."""
        return locks.setdefault(f"{name}/project", threading.Lock())

    def start_job(fn: Callable, book_name: str | None = None, kind: str = "", once=None) -> dict:
        """Run fn(progress) in a thread; the page polls GET /api/job/{id} (browsers give up on
        responses after ~5 minutes, and AI runs can take longer). A page opened later finds the
        book's running job in its state and follows it. once: see Jobs.start."""
        with jobs.starting:
            if book_name is not None:
                book(book_name)  # deleted a moment ago, in another window
            if jobs.closed:
                raise HTTPException(503, "autobook is closing")
            return {"job": jobs.start(fn, book_name, kind, once)}

    def running_job(name: str) -> dict | None:
        """The job a page of this book follows; one that was asked to stop is only finishing."""
        found = [j for j in jobs.running(name) if not j["stopping"]]
        return {k: found[-1][k] for k in ("id", "kind", "stage", "done", "total", "can_stop")} if found else None

    def not_busy(name: str, but: str = "") -> None:
        """Not while autobook is working on this book (except for a job of this kind)."""
        if any(j["kind"] != but for j in jobs.running(name)):
            raise HTTPException(409, {"busy": True, "message": "autobook is working on this book"})

    def at_work() -> list[str]:
        """The books autobook is working on, as the shelf calls them ("" for a new version being downloaded)."""
        books = list_books(library)
        return list(dict.fromkeys(shown_name(books[j["book"]], j["book"]) if j["book"] in books else j["book"] or ""
                                  for j in jobs.running()))

    app.state.at_work = at_work

    def ai_ready() -> bool:
        """An AI client can be made now (a key entered in the page counts at once)."""
        return ai_factory is not None and bool(getattr(ai_factory, "ready", lambda: True)())

    def ai_for(work: Work, effort: str, progress):
        ai = ai_factory(work, effort) if ai_ready() else None
        if ai is not None:
            ai.check = progress.check
        return ai

    def check_now_and_then():  # at start, then every 6 hours (autobook may run for days in the tray)
        while True:
            updater.check()
            time.sleep(UPDATE_EVERY_S)

    if updater.enabled:
        threading.Thread(target=check_now_and_then, daemon=True, name="autobook-update-check").start()

    def empty_trash_now_and_then():
        while True:
            with making:
                empty_old_trash(library)
            time.sleep(TRASH_EVERY_S)

    threading.Thread(target=empty_trash_now_and_then, daemon=True, name="autobook-trash").start()

    # ── app: alive check, OpenAI key, updates ────────────────────────────
    @app.get("/api/ping")
    def ping():
        """No token needed: a second start of the app finds this one and only opens the browser."""
        return {"app": "autobook"}

    @app.get("/api/key")
    def key_status(_=Depends(auth)):
        from autobook.settings import get_api_key

        return {"set": bool(get_api_key()), "from_env": bool(os.environ.get("OPENAI_API_KEY")),
                "ai_available": ai_ready()}

    @app.post("/api/key")
    def key_set(body: dict = Body(...), _=Depends(auth)):
        from autobook.settings import set_api_key

        key = str(body.get("key", "")).strip()
        if not key.startswith("sk-") or len(key) < 20 or any(c.isspace() for c in key):
            raise HTTPException(422, "not an OpenAI key")
        verdict = key_check(key)
        if verdict == "invalid":
            raise HTTPException(422, "OpenAI did not accept this key")
        set_api_key(key)
        return {"ok": True, "checked": verdict == "ok", "ai_available": ai_ready()}

    @app.delete("/api/key")
    def key_delete(_=Depends(auth)):
        from autobook.settings import delete_api_key

        delete_api_key()
        return {"ok": True, "ai_available": ai_ready()}

    @app.get("/api/update")
    def update_status(check: bool = False, _=Depends(auth)):
        return updater.check() if check else updater.status()

    @app.post("/api/update/apply")
    def update_apply(_=Depends(auth)):
        """Download the new version, then restart into it. Never while autobook is working."""
        if not updater.status()["available"]:
            raise HTTPException(409, "no update available")
        if jobs.running():
            raise HTTPException(409, "autobook is busy; try again when it is done")

        def make(progress):
            updater.download(lambda done, total: progress("download", done, total))
            # answer the page first, then end this process: the new version starts in its place
            threading.Timer(1.5, updater.apply_and_restart).start()
            return {"restarting": True, "version": updater.status()["version"]}
        return start_job(make, None, "update")

    # ── page and static files ────────────────────────────────────────────
    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        if request.query_params.get("t") != token and request.cookies.get(COOKIE) != token:
            return HTMLResponse("<p>Open the link printed by <code>autobook ui</code>.</p>", 403)
        blob = json.dumps(_global(), ensure_ascii=False).replace("</", "<\\/")  # cannot close the tag
        html = static.joinpath("index.html").read_text(encoding="utf-8").replace(
            '<script type="module" src="/static/js/main.js">',
            f'<script id="initial-state" type="application/json">{blob}</script>\n'
            '<script type="module" src="/static/js/main.js">')
        resp = HTMLResponse(html)
        resp.set_cookie(COOKIE, token, httponly=True, samesite="strict")
        return resp

    @app.get("/static/{path:path}")
    def static_file(path: str, _=Depends(auth)):
        m = STATIC.match(path)
        if not m:
            raise HTTPException(404)
        f = static.joinpath(*path.split("/"))
        if not f.is_file():
            raise HTTPException(404)
        return Response(f.read_bytes(), media_type=MEDIA[m.group(1)], headers={"Cache-Control": "no-cache"})

    @app.get("/thumb/{name}/{size}/{pid}.jpg")
    def thumb(name: str, size: int, pid: str, _=Depends(auth)):
        if size not in THUMB_SIZES or not PID.match(pid):
            raise HTTPException(404)
        p = ensure_thumb(book(name).root / "thumbs", pid, size)
        if p is None:
            raise HTTPException(404)
        return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "max-age=86400"})

    def _global() -> dict:
        from autobook.export.profile import available_profiles, load_profile
        from autobook.export.style import FRAME_MM, SWATCHES, ink_for

        return {"books": [{**shelf_card(n, w), "job": running_job(n),
                           "outside": str(w.root) if outside(library, w) else None}
                          for n, w in list_books(library).items()],
                "deleted": trash_count(library), "keep_days": KEEP_DAYS,
                "library": str(library), "ai_available": ai_ready(),
                "version": updater.status()["current"], "updates": updater.enabled or bool(updater.status()["feed"]),
                "swatches": [{"key": k, "bg": v, "ink": ink_for(v)} for k, v in SWATCHES.items()],
                "frames": list(FRAME_MM),
                "profiles": [{"name": n, "description": prof.description, "printer": prof.printer,
                              "width": prof.page_width_mm, "height": prof.page_height_mm,
                              "min_pages": int(prof.print.get("page_count_min", 0) or 0),
                              "max_pages": int(prof.print.get("page_count_max", 0) or 0),
                              "max_file_mb": float(prof.print.get("max_file_mb", 0) or 0),
                              "separate_files": prof.separate_files, "cover_typed": prof.cover_typed,
                              "calculator": prof.cover.get("calculator"),
                              "bindings": prof.cover.get("bindings", ["hardcover"]),
                              "margins": {b: prof.cover.get(f"margin_{b}_mm", prof.bleed_mm)
                                          for b in ("hardcover", "softcover")}}
                             for n, prof in ((n, load_profile(n)) for n in available_profiles())]}

    @app.get("/api/job/{jid}")
    def job_status(jid: str, _=Depends(auth)):
        job = jobs.get(jid)
        if job is None:
            raise HTTPException(404, "unknown job")
        return job

    @app.post("/api/job/{jid}/stop")
    def job_stop(jid: str, _=Depends(auth)):
        """Ask a job to stop. {stopping: false}: too late, it is finishing or has ended."""
        if jobs.get(jid) is None:
            raise HTTPException(404, "unknown job")
        return {"stopping": jobs.stop(jid)}

    # ── library ──────────────────────────────────────────────────────────
    @app.get("/api/books")
    def books_list(_=Depends(auth)):
        return _global()

    @app.get("/api/fs")
    def fs(path: str | None = None, _=Depends(auth)):
        if not path:
            return {"path": None, "parent": None, "roots": fs_roots(), "dirs": []}
        p = Path(path).expanduser()
        if not p.is_dir():
            raise HTTPException(404, "not a folder")
        out = list_dir(p)
        made = book_folders(library)  # folders that already have a book say so
        out["book"] = made.get(_folder_key(p))
        for d in out["dirs"]:
            d["book"] = made.get(_folder_key(d["path"]))
        return out

    @app.get("/api/fs/preview")
    def fs_preview(path: str, _=Depends(auth)):
        import autobook.discover.metadata  # noqa: F401 - registers the HEIC opener

        p = Path(path)
        if p.suffix.lower() not in IMAGE_EXTS or not p.is_file():
            raise HTTPException(404)
        try:
            out = preview_of(p, library / ".cache" / "folder-previews")
        except Exception as e:
            raise HTTPException(404, "no preview") from e
        return FileResponse(out, media_type="image/jpeg", headers={"Cache-Control": "max-age=86400"})

    @app.post("/api/books")
    def new_book(body: dict = Body(...), _=Depends(auth)):
        from autobook.pipeline.scan import run_scan

        folder = Path(str(body.get("folder", ""))).expanduser()
        if not folder.is_dir():
            raise HTTPException(422, "pick a folder with photos")
        with making:  # two clicks make one book
            made = book_folders(library).get(_folder_key(folder))
            if made and not body.get("again"):  # the same folder again: open that book (a second one on request)
                raise HTTPException(409, {"book": made, "message": f"{folder} already has a book: {made}"})
            name = free_name(library, str(body.get("name") or folder.name))
            work = Work(library / name).ensure()
            write_text(work.root / MARKER, str(folder))

        def scan(progress):
            with lock(name):
                try:
                    return run_scan([folder], work, progress=progress)
                except Stopped as e:
                    if not e.quitting:  # a new book nobody wants: nothing of it stays on the shelf
                        try:
                            remove_tree(work.root)
                        except OSError:
                            log.warning("cannot remove the unfinished book %s", name, exc_info=True)
                    raise
        return {**start_job(scan, name, "scan"), "book": name}

    @app.post("/api/books/{name}/scan")
    def scan_on(name: str, body: dict = Body(default={}), _=Depends(auth)):
        """Go on with a scan that did not finish (autobook was closed): what it had found is still there.
        again: look once more, for photos that could not be read before. Only until there is a selection."""
        from autobook.pipeline.scan import run_scan

        work = book(name)
        folders = photo_folders(work)
        if not folders or work.plan.exists() or (work.summary.exists() and not body.get("again")):
            raise HTTPException(409, "this book has no unfinished scan")
        if gone := [f for f in folders if not f.is_dir()]:
            raise HTTPException(422, {"message": f"the folder is not there: {gone[0]}", "folder": str(gone[0])})

        def scan(progress):
            with lock(name):
                summary = run_scan(folders, work, progress=progress)
                work.questions.unlink(missing_ok=True)  # they follow from what the scan found
            return summary
        return start_job(scan, name, "scan", once=True)

    @app.post("/api/books/{name}/move")
    def move(name: str, body: dict = Body(...), _=Depends(auth)):
        """The photos lie in another folder now. The job answers {ok, found, gone}; ok False: it was the wrong
        folder, nothing has changed."""
        from autobook.pipeline.relocate import relocate

        work, folder = book(name), Path(str(body.get("folder", ""))).expanduser()
        if not folder.is_dir():
            raise HTTPException(422, "pick a folder with photos")

        def look(progress):
            with lock(name):
                if work.summary.exists():
                    return relocate(work, folder, progress)
                write_text(work.root / MARKER, str(folder))  # the scan did not finish: it goes on in there
                return {"ok": True, "found": 0, "gone": 0}
        return start_job(look, name, "move", once=_folder_key(folder))

    # ── new photos for a book that is already made ────────────────────────
    def _made(name: str) -> tuple[Work, BookPlan, Brief | None]:
        work = book(name)
        if not work.plan.exists() or plan_damage(work):
            raise HTTPException(409, "no selection yet")
        return work, BookPlan.model_validate(plan_now(work)), read_brief(work.brief)

    @app.post("/api/books/{name}/add")
    def add_look(name: str, body: dict = Body(default={}), _=Depends(auth)):
        """Look for new photos: in the book's folders, or in `folder`. The job answers {found, moved, skipped, ai};
        what was found waits until something is decided about it (GET, DELETE and /place below)."""
        from autobook.pipeline.newphotos import ask_ai, look

        work, _plan, brief = _made(name)
        if body.get("folder"):
            folders = [Path(str(body["folder"])).expanduser()]
            if not folders[0].is_dir():
                raise HTTPException(422, "pick a folder with photos")
        else:
            folders = photo_folders(work)
            if not folders or not folders[0].is_dir():
                gone = str(folders[0]) if folders else ""
                raise HTTPException(422, {"message": f"the folder is not there: {gone}", "folder": gone})
            folders = [f for f in folders if f.is_dir()]
        books = [w.root for w in list_books(library).values()]  # their copies of photos are not new photos

        def make(progress):
            with lock(name):
                r = look(work, folders, exclude=books, progress=progress)
            asked_ai = None  # not under the lock: changes to the book are saved while the AI is at work
            if r["found"] and brief and brief.use_ai and ai_ready():
                try:
                    plan = BookPlan.load(work.plan)
                    asked_ai = plan.selection == "ai" and ask_ai(
                        ai_for(work, brief.effort, progress), work, plan, brief, max_usd=NEW_PHOTOS_USD, progress=progress)
                except Exception:  # noqa: BLE001 - the suggestion then follows the scores without AI
                    log.warning("the AI did not look at the new photos of %s", name, exc_info=True)
                    asked_ai = "failed"
            return {"found": r["found"], "moved": r["moved"], "skipped": skipped_photos(r["errors"]),
                    "ai": asked_ai or None}
        return start_job(make, name, "add", once=_folder_key(folders[0]) if body.get("folder") else "")

    @app.get("/api/books/{name}/add")
    def add_suggestion(name: str, _=Depends(auth)):
        """The new photos that wait, by the chapter they would go to, with the suggested ones ticked."""
        from autobook.ai.client import estimate_scoring
        from autobook.pipeline.newphotos import suggest

        work, plan, brief = _made(name)
        ai = plan.selection == "ai" and brief is not None and brief.use_ai and ai_ready()
        return {**suggest(work, plan, brief), "folders": [str(f) for f in photo_folders(work)],
                "usd_per_100": estimate_scoring(100, brief.effort) if ai else None}

    @app.post("/api/books/{name}/add/place")
    def add_place(name: str, body: dict = Body(...), _=Depends(auth)):
        """The plan with the chosen photos. Nothing is saved: the page saves it as a normal change (with Undo)."""
        from autobook.pipeline.newphotos import place

        work, plan, brief = _made(name)
        groups = body.get("groups") or []
        known = {c.id for c in plan.chapters}
        if any(g.get("to") is not None and g["to"] not in known for g in groups):
            raise HTTPException(422, "unknown chapter")
        new, added = place(work, plan, brief, groups)
        return {"plan": new.model_dump(mode="json", by_alias=True), "added": added}

    @app.delete("/api/books/{name}/add")
    def add_forget(name: str, _=Depends(auth)):
        """None of them: the book forgets the new photos that wait."""
        from autobook.pipeline.newphotos import forget

        work = _made(name)[0]
        not_busy(name)
        with lock(name):
            return {"forgotten": forget(work)}

    @app.post("/api/books/{name}/restore")
    def restore(name: str, _=Depends(auth)):
        """The last good version of a damaged plan takes its place. The damaged file is kept under another name."""
        work = book(name)
        with lock(name):
            if plan_damage(work) is None:
                raise HTTPException(409, "this book is not damaged")
            good = history.last_good(work.plan_history)
            log.warning("restoring %r: damaged plan kept as %s", name, set_aside(work.plan).name)
            if good:
                good[0].save(work.plan)
                history.back_to(work.plan_history, good[0])
        return {"restored": good is not None}

    # ── the shelf: name, copy, delete ────────────────────────────────────
    def _name_from(body: dict) -> str:
        name = " ".join(str(body.get("name") or "").split())[:NAME_LENGTH]
        if not name:
            raise HTTPException(422, "a book needs a name")
        return name

    @app.post("/api/books/{name}/rename")
    def rename(name: str, body: dict = Body(...), label: str = "", _=Depends(auth)):
        """The name on the shelf. cover: it also becomes the title on the cover (label: what Undo calls that)."""
        work, new = book(name), _name_from(body)
        if not body.get("cover"):
            title = ((read_json(work.plan) or {}).get("book") or {}).get("title")
            set_shelf_name(work, None if new == title else new)
            return {"ok": True}
        not_busy(name)
        with lock(name):
            if not work.plan.exists() or plan_damage(work):
                raise HTTPException(409, "this book has no title yet")
            before = plan_now(work)
            plan = BookPlan.model_validate(before)
            if plan.book.title != new:
                history.push(work.plan_history, before, label)
                plan.book.title = new
                plan.save(work.plan)
            set_shelf_name(work, None)
        return {"ok": True}

    @app.post("/api/books/{name}/copy")
    def copy(name: str, body: dict = Body(...), _=Depends(auth)):
        """The same book once more. The job answers {book}, or {space: bytes} when the drive is too full."""
        work, new = book(name), _name_from(body)
        not_busy(name, but="copy")
        if not work.summary.exists() or plan_damage(work):
            raise HTTPException(409, "this book cannot be copied")

        def make(progress):
            with lock(name), project_lock(name):
                try:
                    return {"book": copy_book(library, work, new, progress, making)}
                except NoSpace as e:
                    return {"book": None, "space": e.need}
        return start_job(make, name, "copy", once=new)

    @app.delete("/api/books/{name}")
    def delete(name: str, _=Depends(auth)):
        """Into the trash; the answer's id brings it back. A book outside the library only leaves the shelf."""
        with jobs.starting:  # no job for it can start meanwhile
            work = book(name)
            not_busy(name)
            with lock(name), making:
                try:
                    tid = delete_book(library, name, work)
                except HoldsPhotos as e:
                    raise HTTPException(409, {"photos": str(e), "message": "original photos are in the book's folder"}) from e
                except PermissionError as e:
                    log.warning("cannot delete %r: %s", name, e)
                    raise HTTPException(409, {"open": True, "message": f"a file of this book is open: {e}"}) from e
                except RuntimeError as e:
                    raise HTTPException(409, str(e)) from e
        refilled.pop(name, None)
        return {"id": tid}

    @app.get("/api/trash")
    def trash_list(_=Depends(auth)):
        return {"books": trash(library)}

    @app.post("/api/trash/{tid}/restore")
    def trash_restore(tid: str, _=Depends(auth)):
        with making:
            try:
                return {"book": bring_back(library, tid)}
            except KeyError:
                raise HTTPException(404, "no such deleted book") from None

    @app.delete("/api/trash/{tid}")
    def trash_remove(tid: str, _=Depends(auth)):
        with making:
            try:
                remove_for_good(library, tid)
            except KeyError:
                raise HTTPException(404, "no such deleted book") from None
        return {"ok": True}

    # ── one book ─────────────────────────────────────────────────────────
    @app.get("/api/books/{name}/state")
    def state(name: str, _=Depends(auth)):
        from autobook.discover.favourites import level
        from autobook.pipeline.newphotos import waiting

        work = book(name)
        if why := plan_damage(work):
            good = history.last_good(work.plan_history)
            raise HTTPException(409, {"damaged": True, "message": why, "last_good": good and {
                "time": good[1].isoformat(timespec="seconds"), "photos": good[0].photo_count(),
                "chapters": len(good[0].chapters)}})
        brief = read_json(work.brief, {})
        markers = brief.get("favourite_markers", []) if brief.get("favourites_mode") != "ignore" else []
        try:
            cat = Catalog(work.catalog)
            try:
                blur = set(cat.kv_get("blur", []))
                roots = cat.kv_get("roots", [])
                photos = {p["id"]: {"taken": p["taken"], "event": p["event_id"], "dup": p["dup_group"],
                                    "local": p["local_score"], "blur": p["id"] in blur,
                                    "w": p["width"], "h": p["height"], "fav": level(p["path"], roots, markers)}
                          for p in cat.joined()}
                cost = cat.total_cost()
                skipped = skipped_photos(cat.kv_get("scan_errors", []))
                wait = len(waiting(cat, BookPlan.load(work.plan))) if work.plan.exists() else 0
            finally:
                cat.close()
        except sqlite3.DatabaseError as e:
            if isinstance(e, sqlite3.OperationalError):  # busy, disk full, …: not damaged
                raise
            warn_once(log, "cannot read %s: %s", work.catalog, e)
            raise HTTPException(409, {"damaged": True, "catalog": True, "folder": str(work.root),
                                      "message": f"{work.catalog.name}: {e}"}) from e
        manifest = read_json(work.manifest)
        summary = read_json(work.summary)
        if summary is None and work.summary.exists():
            from autobook.pipeline.scan import summary_again

            summary = summary_again(work)
        info = book_info(name, work)
        suggest = ({"highlights": suggested_target(summary, "highlights"),
                    "complete": suggested_target(summary, "complete"),
                    "favourites": (summary.get("favourites") or {}).get("any", 0)} if summary else {})
        return {"name": name, "info": info, "summary": summary, "suggest": suggest,
                "questions": read_json(work.questions), "brief": read_json(work.brief),
                "questions_meta": read_json(work.root / QUESTIONS_META, {}),
                "plan": plan_now(work), "version": plan_version(work), "photos": photos, "skipped": skipped,
                "waiting": wait, "cost": round(cost, 4),
                "gold": read_json(work.root / "gold.json", {"favourites": []}),
                "exported": manifest is not None, "ai_available": ai_ready(),
                "job": running_job(name), "layout_outdated": info["layout_outdated"],
                "print_outdated": info["print_outdated"],
                "release": None if info["print_outdated"] else read_json(work.root / RELEASE),
                "focus": _focus_points(work), **_sizes(work)}

    def _focus_points(work: Work) -> dict:
        """Where the faces are in the book's photos (for the cut editor's starting point)."""
        from autobook.ai.focus import book_photo_ids, known_focus

        if not work.plan.exists():
            return {}
        cat = Catalog(work.catalog)
        try:
            known = known_focus(cat)
        finally:
            cat.close()
        return {i: known[i] for i in book_photo_ids(BookPlan.load(work.plan)) if i in known}

    def _sizes(work: Work) -> dict:
        """How far the photo-count slider goes, and the counts that fill whole pages."""
        from autobook.pipeline.resize import estimate_pages, favourite_ids, fit_points, reserve

        if not work.plan.exists():
            return {"capacity": 0, "least": 0, "fit_points": [], "pages_estimate": 0}
        plan, brief = BookPlan.load(work.plan), read_brief(work.brief)
        count = sum(len(c.photos) for c in plan.chapters)
        capacity = count + sum(len(v) for v in reserve(work, plan, brief).values())
        favs = favourite_ids(work, plan, brief)  # must-haves and photos put in by hand never go
        least = sum(max(1, sum(1 for p in c.photos if p.by_user or p.id in favs)) for c in plan.chapters)
        prof = load_profile(plan.book.profile)
        most = int(prof.print.get("page_count_max", 0) or 0)
        if most:  # no more than the printer's thickest book holds
            capacity = min(capacity, max(count, round((most - 1 - len(plan.chapters)) * plan.book.photos_per_page)))
        return {"capacity": capacity, "least": min(least, count),
                "fit_points": fit_points(plan, capacity, int(prof.print.get("page_count_min", 0) or 0),
                                         int(prof.print.get("page_count_step", 1) or 1),
                                         int(prof.print.get("page_count_max", 0) or 0)),
                "pages_estimate": estimate_pages([len(c.photos) for c in plan.chapters], plan.book.photos_per_page,
                                                 int(prof.print.get("page_count_min", 0) or 0),
                                                 int(prof.print.get("page_count_step", 1) or 1))}

    @app.post("/api/books/{name}/resize")
    def resize_plan(name: str, body: dict = Body(...), _=Depends(auth)):
        """More or fewer photos (whole book: target; one chapter: chapter + delta). Nothing is
        saved: the page shows the result and saves it as a normal change (with Undo)."""
        from autobook.pipeline.resize import estimate_pages, favourite_ids, reserve, resize

        work = book(name)
        if not work.plan.exists():
            raise HTTPException(409, "no selection yet")
        plan, brief = BookPlan.model_validate(plan_now(work)), read_brief(work.brief)
        chapter = body.get("chapter")
        if chapter is not None and chapter not in {c.id for c in plan.chapters}:
            raise HTTPException(422, "unknown chapter")
        new, added, removed = resize(plan, reserve(work, plan, brief), favourite_ids(work, plan, brief),
                                     target=body.get("target"), chapter=chapter, delta=int(body.get("delta", 0)))
        counts = [len(c.photos) for c in new.chapters]
        prof = load_profile(new.book.profile)
        pages = estimate_pages(counts, new.book.photos_per_page, int(prof.print.get("page_count_min", 0) or 0),
                               int(prof.print.get("page_count_step", 1) or 1))
        return {"plan": new.model_dump(mode="json", by_alias=True), "added": added, "removed": removed,
                "count": sum(counts), "pages": pages}

    @app.post("/api/books/{name}/questions")
    def make_questions(name: str, body: dict = Body(default={}), _=Depends(auth)):
        work = book(name)
        if not work.summary.exists():
            raise HTTPException(409, "the folder has not been scanned yet")
        summary = read_json(work.summary)
        lang = body.get("ui_language", "en")
        use_ai = bool(body.get("ai"))

        def make(progress):
            with lock(name):
                ai = ai_for(work, body.get("effort", "high"), progress) if use_ai else None
                qs = build_questions(summary, work, ai, lang)
            with unstoppable(progress):
                write_json(work.questions, [q.model_dump() for q in qs], indent=2)
                write_json(work.root / QUESTIONS_META, {"lang": lang, "ai": use_ai})
            return [q.model_dump() for q in qs]
        return start_job(make, name, "questions", once=(lang, use_ai))

    @app.post("/api/books/{name}/settings")
    def settings(name: str, body: dict = Body(...), _=Depends(auth)):
        """Answers + run settings -> brief.json (no AI run yet)."""
        work = book(name)
        summary = read_json(work.summary)
        qs = [Question(**q) for q in read_json(work.questions, [])]
        brief = apply_answers(qs, body.get("answers", {}), summary, favourite_counter(work))
        s = body.get("settings", {})
        if s.get("profile"):
            brief.profile = str(s["profile"])
        if s.get("per_page"):
            brief.photos_per_page = float(s["per_page"])
        if s.get("photos") and brief.favourites_mode != "only":
            brief.target_from_user = True
            brief.target_photos = max(int(s["photos"]), 1)
            if brief.favourites_mode == "best" and brief.favourite_markers:
                brief.target_photos = min(brief.target_photos, favourite_counter(work)(brief.favourite_markers))
        brief.subtitles = bool(s.get("subtitles", brief.subtitles))
        brief.use_ai = bool(s.get("ai", brief.use_ai)) and ai_ready()
        if s.get("effort"):
            brief.effort = str(s["effort"])
        brief.target_pages = max(24, round(brief.target_photos / brief.photos_per_page))
        write_text(work.brief, brief.dump())
        return json.loads(brief.dump())

    @app.get("/api/books/{name}/estimate")
    def estimate(name: str, _=Depends(auth)):
        from autobook.ai.client import estimate_book

        work = book(name)
        summary = read_json(work.summary, {})
        brief = read_brief(work.brief) or Brief()
        chapters = max(1, len({e["days"][0] for e in summary.get("events", []) if e.get("days")}))
        n = summary.get("photos", 0)
        if brief.favourites_mode == "best" and brief.favourite_markers:
            n = favourite_counter(work)(brief.favourite_markers)  # only the favourites are looked at
        est = estimate_book(n, chapters, brief.effort,
                            score=brief.favourites_mode != "only" or not brief.favourite_markers)
        prof = load_profile(brief.profile)
        photo_pages = max(1, round(brief.target_photos / brief.photos_per_page))
        return {**est, "photos": n, "pages": photo_pages, "chapters": chapters,
                "min_pages": int(prof.print.get("page_count_min", 0) or 0),
                "target_photos": brief.target_photos, "ai": brief.use_ai}

    @app.post("/api/books/{name}/select")
    def select(name: str, _=Depends(auth)):
        from autobook.pipeline.select import build_plan

        work = book(name)
        brief = read_brief(work.brief)
        if brief is None:
            raise HTTPException(409, "no wishes yet")

        def make(progress):
            with lock(name):
                ai = ai_for(work, brief.effort, progress) if brief.use_ai else None
                plan = build_plan(work, brief, ai=ai, profile=brief.profile, batch=False, progress=progress)
                with unstoppable(progress):  # until here the book is the one it was
                    plan.save(work.plan, work.plan_history)
                    history.clear(work.plan_history)
            return json.loads(work.plan.read_text(encoding="utf-8"))
        return start_job(make, name, "select", once=brief.model_dump(exclude={"created"}))

    @app.post("/api/books/{name}/plan")
    def save_plan(name: str, body: dict = Body(...), label: str = "", undo: bool = False, base: str = "",
                  _=Depends(auth)):
        """label: what was changed (for Undo). undo: the plan is an earlier version again. base: the version the
        change was made to; when the book is another one by now (a second tab), nothing is saved and the page
        asks. Without base the plan is saved in any case; Undo still reaches the version it replaces."""
        work = book(name)
        cat = Catalog(work.catalog)
        try:  # photos added in the UI arrive as {id, ...}; fill the rest from the catalog
            for ch in body.get("chapters", []):
                for p in ch.get("photos", []):
                    row = cat.photo(p.get("id", ""))
                    if row is None:
                        raise HTTPException(422, f"unknown photo id {p.get('id')!r}")
                    if p.get("path"):
                        p["path"] = row["path"]  # an older version may name the folder before a move
                    else:
                        p.update(path=row["path"], ts=row["taken"], ts_source=row["ts_source"],
                                 width=row["width"], height=row["height"],
                                 gps=[row["lat"], row["lon"]] if row["lat"] is not None else None)
        finally:
            cat.close()
        try:
            plan = BookPlan.model_validate(body)
        except Exception as e:
            raise HTTPException(422, f"invalid plan: {e}") from e
        new = history.signature(plan)
        with lock(name):
            book(name)  # not deleted meanwhile
            before = plan_now(work)
            now = plan_version(work)
            # photos that autobook added itself while the page went on changing are added again by the next layout
            if base and now and now not in (base, new) and refilled.get(name) != base:
                raise HTTPException(409, {"changed": True, "message": "this book was changed in another window"})
            refilled.pop(name, None)
            if undo:
                history.back_to(work.plan_history, plan)
            elif before and now != new:
                history.push(work.plan_history, before, label)
            plan.save(work.plan)
        return {"ok": True, "photos": plan.photo_count(), "version": new}

    @app.get("/api/books/{name}/version")
    def version_now(name: str, _=Depends(auth)):
        """Asked when a tab comes to the front again: is what it shows still the book?"""
        return {"version": plan_version(book(name)), "busy": bool(jobs.running(name))}

    @app.get("/api/books/{name}/history")
    def undo_steps(name: str, _=Depends(auth)):
        return {"steps": history.steps(book(name).plan_history)}

    @app.get("/api/books/{name}/history/{entry}")
    def undo_version(name: str, entry: str, _=Depends(auth)):
        plan = history.version(book(name).plan_history, entry)
        if plan is None:
            raise HTTPException(404, "no such version")
        return plan

    @app.post("/api/books/{name}/export")
    def do_export(name: str, body: dict = Body(default={}), _=Depends(auth)):
        from autobook.export.fotobuch import ExportConflict, PhotosMissing, export

        work = book(name)

        def make(progress):
            from autobook.pipeline.resize import favourite_ids, reserve, resize

            filled = 0  # photos added instead of blank pages: the page reloads the plan
            for j in jobs.running(name):
                if j["kind"] == "release":  # the print file of the pages that are replaced now
                    jobs.stop(j["id"])
            with lock(name), project_lock(name):
                try:
                    plan = BookPlan.load(work.plan)
                    _focus(work, plan, progress)
                    r = export(plan, work, profile=None, fresh=bool(body.get("fresh")), progress=progress)
                    brief = read_brief(work.brief)
                    for _ in range(3):  # too short for the printer: more photos instead of blank pages
                        if not (r.blank_pages and plan.book.auto_fit):
                            break
                        target = sum(len(c.photos) for c in plan.chapters) + \
                            math.ceil(r.blank_pages * plan.book.photos_per_page)
                        plan, added, _ = resize(plan, reserve(work, plan, brief), favourite_ids(work, plan, brief),
                                                target=target)
                        if not added:  # nothing left to add: the blank pages stay
                            break
                        with unstoppable(progress):
                            if not filled:
                                refilled[name] = plan_version(work)
                            history.push(work.plan_history, read_json(work.plan), "")
                            plan.save(work.plan)
                        r = export(plan, work, profile=None, progress=progress)
                        filled += len(added)
                    if filled:
                        r.warnings.insert(0, f"{filled} photos added instead of blank pages")
                except ExportConflict as e:
                    return {"ok": False, "conflict": True, "error": str(e)}
                except PhotosMissing as e:
                    folders = photo_folders(work)
                    return {"ok": False, "missing": e.ids, "folder": next((str(f) for f in folders if not f.is_dir()), None),
                            "error": "\n".join([str(e), *map(str, folders)])}
            return {"ok": True, "pages": r.pages, "mode": r.mode, "warnings": r.warnings, "pdf": str(r.pdf),
                    "blank_pages": r.blank_pages, "filled": filled}
        return start_job(make, name, "export")

    def _focus(work: Work, plan: BookPlan, progress) -> None:
        """Where the faces are, for photos the AI hasn't looked at yet (added later, older books).
        Only for books made with AI; without it the photos are simply centred."""
        from autobook.ai.focus import book_photo_ids, find_focus, missing_focus

        brief = read_brief(work.brief)
        if not ai_ready() or plan.selection != "ai" or (brief is not None and not brief.use_ai):
            return
        cat = Catalog(work.catalog)
        try:
            todo = missing_focus(cat, book_photo_ids(plan))
        finally:
            cat.close()
        if not todo:
            return
        progress("focus", 0, 1)
        try:
            find_focus(ai_for(work, brief.effort if brief else "high", progress), work, todo, batch=False)
        except Exception:  # noqa: BLE001 - the layout goes on with centred photos
            log.warning("no focus points for %d photos of %s", len(todo), work.root.name, exc_info=True)

    @app.post("/api/books/{name}/titles")
    def suggest_titles(name: str, body: dict = Body(default={}), _=Depends(auth)):
        """Other titles to choose from, in a tone of your choice: for the book and every chapter, or for
        one chapter. Nothing is changed; the page applies what you pick as a normal plan change."""
        from collections import Counter

        from autobook.ai.titles import book_title, chapter_titles
        from autobook.brief.questions import ALLOWED
        from autobook.cluster.folders import chapter_folder, clean_label, folder_hints
        from autobook.pipeline.select import title_inputs

        work = book(name)
        if not work.plan.exists():
            raise HTTPException(404, "no book plan yet")
        if not ai_ready():
            raise HTTPException(422, "no OpenAI key")
        brief = read_brief(work.brief)
        tone = str(body.get("tone") or (brief.title_tone if brief else "warm"))
        if tone not in ALLOWED["title_tone"]:
            raise HTTPException(422, f"unknown tone {tone!r}")
        subtitles, fresh, only = bool(body.get("subtitles", True)), int(body.get("fresh") or 0), body.get("chapter")

        def make(progress):
            plan = BookPlan.load(work.plan)
            chs = [c for c in plan.chapters if not only or c.id == only]
            if not chs:
                raise ValueError(f"unknown chapter {only!r}")
            cat = Catalog(work.catalog)
            try:
                roots = cat.kv_get("roots", [])
            finally:
                cat.close()
            ai = ai_for(work, brief.effort if brief else "high", progress)
            progress("titles", 0, 2 if not only else 1)
            others = [c.title for c in plan.chapters if only and c.id != only]
            chapters = chapter_titles(ai, work, title_inputs(chs, roots), language=plan.book.language, tone=tone,
                                      subtitles=subtitles, variants=3, fresh=fresh, others=others or None)
            book_opts = []
            if not only:
                progress("titles", 1, 2)
                covers = plan.book.cover_candidates or ([plan.book.cover_photo] if plan.book.cover_photo else [])
                book_opts = book_title(ai, work, [c.model_dump() for c in plan.chapters], covers,
                                       language=plan.book.language, tone=tone, date_from=plan.book.date_from,
                                       date_to=plan.book.date_to, subtitles=subtitles, variants=3, fresh=fresh,
                                       folders=folder_hints([ph.path for c in plan.chapters for ph in c.photos],
                                                            roots)) or []
            folders = {}  # chapters by folder: the folder's name is always one of the choices
            if brief and brief.chaptering == "folder":
                for c in chs:
                    top = Counter(chapter_folder(ph.path, roots) for ph in c.photos).most_common(1)
                    if top and top[0][0]:
                        folders[c.id] = clean_label(top[0][0]) or top[0][0]
            return {"tone": tone, "subtitles": subtitles, "book": book_opts, "chapters": chapters, "folders": folders}
        return start_job(make, name, "titles", once=(tone, subtitles, fresh, only))

    @app.post("/api/books/{name}/release")
    def do_release(name: str, _=Depends(auth)):
        from autobook.export.release import release

        work = book(name)

        def make(progress):
            progress("release", 0, 1)
            with project_lock(name):
                return release(work, progress=progress).as_dict()
        return start_job(make, name, "release", once=(_mtime(work.plan), _mtime(work.manifest)))

    def _project(work: Work) -> Path:
        m = read_json(work.manifest)
        if not m:
            raise HTTPException(404, "not exported yet")
        return Path(m["project_dir"])

    @app.get("/api/books/{name}/pdf")
    def pdf(name: str, final: int = 0, _=Depends(auth)):
        p = _project(book(name)) / ("book_final.pdf" if final else "book.pdf")
        if not p.exists():
            raise HTTPException(404)
        return FileResponse(p, media_type="application/pdf", filename=f"{name}{'-druck' if final else ''}.pdf")

    def _print_files(work: Work) -> list[Path]:
        return [Path(f) for f in (read_json(work.root / RELEASE) or {}).get("files", [])]

    @app.get("/api/books/{name}/print-file/{i}")
    def print_file(name: str, i: int, _=Depends(auth)):
        """One of the files to upload to the printer (the inner pages, the cover)."""
        files = _print_files(book(name))
        if not 0 <= i < len(files) or not files[i].exists():
            raise HTTPException(404)
        f = files[i]
        return FileResponse(f, media_type="application/pdf" if f.suffix == ".pdf" else "image/jpeg", filename=f.name)

    @app.post("/api/books/{name}/open-folder")
    def open_folder(name: str, _=Depends(auth)):
        work = book(name)
        files = [f for f in _print_files(work) if f.exists()]
        folder = files[0].parent if files else _project(work)  # where the files to upload are
        if sys.platform == "win32":
            os.startfile(folder)  # noqa: S606 - local folder of this book
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(folder)])
        return {"ok": True, "folder": str(folder)}

    @app.get("/api/books/{name}/pages")
    def pages(name: str, _=Depends(auth)):
        from urllib.parse import quote

        from autobook.web.previews import page_index, render_pages

        work = book(name)
        with lock(name):
            drawn = render_pages(work)
            idx = page_index(work, drawn) if drawn else []
        for p, d in zip(idx, drawn):  # the address changes only when the page does
            p["image"] = f"/api/books/{quote(name)}/page/{d['file']}"
        return {"pages": idx}

    @app.get("/api/books/{name}/page/{file}")
    def page_image(name: str, file: str, _=Depends(auth)):
        from autobook.web.previews import PREVIEWS

        p = book(name).root / PREVIEWS / file
        if not PAGE_FILE.match(file) or not p.exists():
            raise HTTPException(404)
        return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "max-age=86400, immutable"})

    @app.get("/api/books/{name}/siblings/{pid}")
    def sibling_shots(name: str, pid: str, _=Depends(auth)):
        from autobook.web.previews import siblings

        if not PID.match(pid):
            raise HTTPException(404)
        return {"siblings": siblings(book(name), pid)}

    @app.post("/api/books/{name}/gold")
    def save_gold(name: str, body: dict = Body(...), _=Depends(auth)):
        work = book(name)
        favs = [f for f in body.get("favourites", []) if isinstance(f, str) and PID.match(f)]
        write_json(work.root / "gold.json", {"favourites": sorted(set(favs))})
        return {"ok": True, "count": len(set(favs))}

    return app


def check_key(key: str) -> str:
    """Ask OpenAI whether the key works (listing models costs nothing): ok | invalid | unchecked (offline)."""
    try:
        import openai

        openai.OpenAI(api_key=key, timeout=15, max_retries=0).models.list()
        return "ok"
    except Exception as e:  # noqa: BLE001
        import openai

        if isinstance(e, (openai.AuthenticationError, openai.PermissionDeniedError)):
            return "invalid"
        return "unchecked"


def free_port(preferred: int = 0) -> int:
    """preferred if it is free, otherwise any free port."""
    import socket

    for p in ([preferred] if preferred else []) + [0]:
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
            except OSError:
                continue
            return s.getsockname()[1]
    raise OSError("no free port")


def make_server(library: Path, token: str, port: int, *, ai_factory=None, updater=None, console: bool = True):
    """The app as a uvicorn server object (run() blocks; should_exit = True stops it).
    console=False: no console logging of uvicorn's own (the desktop app has no console; its
    messages go to the log file set up by the app)."""
    import uvicorn
    from uvicorn.config import LOGGING_CONFIG

    config = uvicorn.Config(create_app(library, token, ai_factory=ai_factory, updater=updater),
                            host="127.0.0.1", port=port, log_level="warning",
                            log_config=LOGGING_CONFIG if console else None)
    return uvicorn.Server(config)


def serve(library: Path, *, port: int = 0, open_browser: bool = True, ai_factory=None,
          open_book: str | None = None) -> None:
    import webbrowser
    from urllib.parse import quote

    token = secrets.token_urlsafe(18)
    port = port or free_port()
    url = f"http://127.0.0.1:{port}/?t={token}" + (f"#/b/{quote(open_book)}/selection" if open_book else "")
    print(f"autobook: {url}\n(Ctrl+C to stop)", flush=True)  # visible at once, also when piped
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    server = make_server(library, token, port, ai_factory=ai_factory)
    try:
        server.run()
    finally:
        server.config.app.state.jobs.close()
