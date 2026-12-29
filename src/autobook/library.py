"""The shelf: which books there are, and naming, copying and deleting them.

A deleted book first goes into .trash in the library, where it can be brought back for KEEP_DAYS days. A book
outside the library (made with the command line) is only taken off the shelf: its folder may be anything, so
autobook never deletes it. Nor does it delete a folder that holds original photos.
"""

from __future__ import annotations

import errno
import logging
import os
import re
import secrets
import shutil
import sqlite3
from collections.abc import Callable
from contextlib import closing, nullcontext
from datetime import datetime, timedelta
from pathlib import Path

from autobook.catalog import Catalog
from autobook.files import read_json, remove_tree, replace, set_aside, warn_once, write_json
from autobook.jobs import unstoppable
from autobook.pipeline.relocate import MARKER
from autobook.settings import Work

log = logging.getLogger("autobook.library")

REGISTRY = "books.json"  # in the library: extra work directories outside it
BAD_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
FOLDER_LENGTH = 60  # characters of a book's folder name (Windows allows only short paths)
SHELF_NAME = "shelf.json"  # in a work dir: the name on the shelf, when it is not the title
RELEASE = "release.json"  # in a work dir: the last print-file check (written by export.release.release)

TRASH = ".trash"  # in the library
DELETED = "deleted.json"  # in a deleted book: what it was called, where it was, when it was deleted
GONE = "gone-"  # in .trash: being removed for good
TRASH_ID = re.compile(r"^[0-9a-f]{12}$")
KEEP_DAYS = 30

COPYING = "copy-"  # in .cache of the library: a copy that is not finished
SPARE_BYTES = 200_000_000  # what a copy leaves free on the drive
NOT_COPIED = {SHELF_NAME, DELETED, "pages"}  # pages: page pictures of older versions
MADE_GROUPS = ("00_cover", "zz_autobook")  # staged images made by autobook (as in export/fotobuch.py)


class HoldsPhotos(RuntimeError):
    """The book's folder also holds original photos: it is not deleted."""


class NoSpace(RuntimeError):
    def __init__(self, need: int):
        super().__init__(f"not enough space on the drive: {need / 1e6:.0f} MB are needed")
        self.need = need


# ── which books there are ────────────────────────────────────────────────────
def _registry(library: Path) -> dict:
    """{extra: [path], removed: [{id, path, at}]}: work directories outside the library, and those that
    were taken off the shelf."""
    data = read_json(library / REGISTRY)
    if not isinstance(data, dict):
        if (library / REGISTRY).exists():
            set_aside(library / REGISTRY)
        data = {}
    return {**data, "extra": data.get("extra", []), "removed": data.get("removed", [])}


def register_book(library: Path, work: Path) -> None:
    """Remember a work directory outside the library (e.g. made with the CLI)."""
    data, path = _registry(library), str(Path(work).resolve())
    removed = [r for r in data["removed"] if r["path"] != path]
    if path not in data["extra"] or removed != data["removed"]:
        data.update(extra=[*(p for p in data["extra"] if p != path), path], removed=removed)
        write_json(library / REGISTRY, data)


def list_books(library: Path) -> dict[str, Work]:
    """Book name -> work dir: folders in the library with a catalog, plus registered ones."""
    books: dict[str, Work] = {}
    for d in sorted(library.iterdir()) if library.exists() else []:
        if d.is_dir() and ((d / "catalog.sqlite").exists() or (d / MARKER).exists()):
            books[d.name] = Work(d)
    for path in (read_json(library / REGISTRY) or {}).get("extra", []):
        p = Path(path)
        if p.is_dir() and (p / "catalog.sqlite").exists():
            name, k = p.name, 2
            while name in books and books[name].root != p:
                name, k = f"{p.name} ({k})", k + 1
            books[name] = Work(p)
    return books


def made_from(work: Work) -> list[Path]:
    """The folder a book was made from, or those of `autobook scan`."""
    marker = work.root / MARKER
    return [Path(marker.read_text(encoding="utf-8").strip())] if marker.exists() else _roots(work)


def photo_folders(work: Work) -> list[Path]:
    """Where the photos of a book are: the folder it was made from, and those that photos were added from."""
    return [*made_from(work)[:1], *_roots(work)[1:]]


def _roots(work: Work) -> list[Path]:
    if not work.catalog.exists():
        return []
    try:
        cat = Catalog(work.catalog)
        try:
            return [Path(r) for r in cat.kv_get("roots", [])]
        finally:
            cat.close()
    except sqlite3.DatabaseError as e:
        warn_once(log, "cannot read %s: %s", work.catalog, e)
        return []


def outside(library: Path, work: Work) -> bool:
    return work.root.parent != Path(library).resolve()


def free_name(library: Path, wanted: str) -> str:
    """A folder name for a book that is not taken yet: "Portugal", "Portugal (2)", …"""
    base = BAD_NAME.sub("", wanted)[:FOLDER_LENGTH].strip(" .") or "book"
    name, k, existing = base, 2, list_books(library)
    while name in existing or (library / name).exists():
        name, k = f"{base} ({k})", k + 1
    return name


# ── the name on the shelf ────────────────────────────────────────────────────
def shelf_name(work: Work) -> str | None:
    """The name you gave the book on the shelf; None: it goes by its title. The folder keeps its name (the
    layout and links to the book depend on it)."""
    data = read_json(work.root / SHELF_NAME)
    return data.get("name") if isinstance(data, dict) else None


def set_shelf_name(work: Work, name: str | None) -> None:
    if name:
        write_json(work.root / SHELF_NAME, {"name": name})
    else:
        (work.root / SHELF_NAME).unlink(missing_ok=True)


def shown_name(work: Work, name: str) -> str:
    """What the book is called on the shelf: the name you gave it, its title, else its folder."""
    plan = read_json(work.plan)
    title = (plan.get("book") or {}).get("title") if isinstance(plan, dict) else None
    return shelf_name(work) or title or name


# ── a copy of a book ─────────────────────────────────────────────────────────
def copy_book(library: Path, work: Work, shown: str, progress: Callable[[str, int, int], None] = lambda *a: None,
              naming=None) -> str:
    """The same book once more, under another name; returns its folder name. Pages, texts, Undo steps and the
    answers of the AI come along, so nothing has to be made (or paid for) again.
    naming: a lock held while the copy gets its folder name, so that no other book takes it."""
    from autobook.export.fotobuch import undo_unfinished

    undo_unfinished(work)
    cache = library / ".cache"
    for old in cache.glob(f"{COPYING}*") if cache.exists() else []:  # left when autobook was closed while copying
        if datetime.now().timestamp() - old.stat().st_mtime > 86400:
            remove_tree(old)
    linked, copied = [], []
    for f in _files_of(work.root):
        (linked if _never_rewritten(f) else copied).append(f)
    need = sum(os.stat(work.root / f).st_size for f in copied) + SPARE_BYTES
    if shutil.disk_usage(library).free < need:
        raise NoSpace(need)
    tmp = cache / f"{COPYING}{secrets.token_hex(4)}"
    try:
        total = len(linked) + len(copied)
        for i, f in enumerate([*copied, *linked]):
            if i % 20 == 0:
                progress("copy", i, total)
            (tmp / f).parent.mkdir(parents=True, exist_ok=True)
            if f == Path(work.catalog.name):
                _copy_database(work.catalog, tmp / f)
            elif i < len(copied):
                shutil.copy2(work.root / f, tmp / f)
            else:
                _link(work.root / f, tmp / f)
        with unstoppable(progress), naming or nullcontext():
            name = free_name(library, shown)
            repath(tmp, work.root, library.resolve() / name)
            if shown != shown_name(Work(tmp), name):
                set_shelf_name(Work(tmp), shown)
            replace(tmp, library / name)  # only a complete copy appears on the shelf
    except OSError as e:
        remove_tree(tmp)
        if e.errno == errno.ENOSPC or getattr(e, "winerror", None) == 112:
            raise NoSpace(need) from e
        raise
    except BaseException:
        remove_tree(tmp)
        raise
    log.info("%s copied to %s (%d files, %d of them linked)", work.root, name, total, len(linked))
    return name


def _files_of(root: Path) -> list[Path]:
    """The files that make up a book, relative to its folder."""
    out = []
    for d, dirs, files in os.walk(root):
        rel = Path(d).relative_to(root)
        dirs[:] = [x for x in dirs if not (rel == Path() and (x in NOT_COPIED or x.startswith("layout.dropped-")))
                   and not (x == "log" and rel.parts[:1] == ("fotobuch",))]
        out += [rel / f for f in files if not f.endswith(".tmp") and not f.startswith("catalog.sqlite-")
                and not (rel == Path() and f in NOT_COPIED)]
    return out


def _never_rewritten(f: Path) -> bool:
    """Files that are only ever replaced as a whole, so two books can share them without needing the space
    twice: thumbnails, page pictures, and the staged photos (links to the originals already)."""
    return (f.parts[0] in ("thumbs", "previews") and len(f.parts) > 1
            or f.parts[0] == "staging" and len(f.parts) > 2 and f.parts[1] not in MADE_GROUPS)


def _link(src: Path, dst: Path) -> None:
    try:
        os.link(src, dst)
    except OSError:  # FAT, network drives
        shutil.copy2(src, dst)


def _copy_database(src: Path, dst: Path) -> None:
    with closing(sqlite3.connect(src)) as a, closing(sqlite3.connect(dst)) as b:
        a.backup(b)  # complete, whatever is open at the moment


def repath(folder: Path, old: Path, new: Path) -> None:
    """The book in folder was made in old and is going to be in new: Fotobuch's project, the manifest and the
    list of print files name their files with the full path."""
    from autobook.export.fotobuch import PROJECT, load_state, project_sha, save_state

    def moved(path: str) -> str:
        try:
            return str(new / Path(path).relative_to(old))
        except ValueError:
            return path

    work = Work(folder)
    manifest = read_json(work.manifest)
    if manifest:
        project = work.project_parent / PROJECT
        if (project / f"{PROJECT}.yaml").exists():
            as_laid_out = manifest.get("project_sha") == project_sha(project)
            data = load_state(project)
            for g in data["photos"]:
                for f in g["files"]:
                    f["source"] = moved(str(f["source"]))
            save_state(project, data)
            if as_laid_out:  # otherwise it was edited in Fotobuch, and that must still be noticed
                manifest["project_sha"] = project_sha(project)
        manifest["project_dir"] = moved(manifest["project_dir"])
        write_json(work.manifest, manifest, indent=2)
    release = read_json(work.root / RELEASE)
    if release:
        files, report = release.get("files", []), release.get("report", "")
        for f in files:  # the Print step shows the report, which names them too
            report = report.replace(f, moved(f))
        write_json(work.root / RELEASE, {**release, "files": [moved(f) for f in files], "report": report})


# ── deleting, and bringing back ──────────────────────────────────────────────
def delete_book(library: Path, name: str, work: Work) -> str:
    """Into the trash of the library; returns the id to bring it back with. PermissionError: a file of the book
    is open in another program (Windows); nothing has changed then."""
    now, tid = datetime.now().isoformat(timespec="seconds"), secrets.token_hex(6)
    if outside(library, work):
        data = _registry(library)
        rest = [p for p in data["extra"] if Work(Path(p)).root != work.root]
        if len(rest) == len(data["extra"]):
            raise RuntimeError(f"{library / name} is a link to {work.root}: remove the link yourself")
        data["extra"] = rest
        data["removed"].append({"id": tid, "path": str(work.root), "at": now})
        write_json(library / REGISTRY, data)
        log.info("%s taken off the shelf", work.root)
        return tid
    if inside := originals_inside(work):
        raise HoldsPhotos(inside)
    (library / TRASH).mkdir(exist_ok=True)
    write_json(work.root / DELETED, {"name": name, "root": str(work.root), "at": now})
    try:
        replace(work.root, library / TRASH / tid)
    except OSError:
        (work.root / DELETED).unlink(missing_ok=True)
        raise
    log.info("%s deleted (in the trash as %s)", work.root, tid)
    return tid


def originals_inside(work: Work) -> str | None:
    """An original photo (or the photo folder) that lies in the book's own folder."""
    paths = [str(f) for f in photo_folders(work)] + _original_paths(work)
    return next((p for p in paths if Path(p).is_relative_to(work.root)), None)


def _original_paths(work: Work) -> list[str]:
    try:
        with closing(sqlite3.connect(work.catalog)) as db:
            return [r[0] for r in db.execute("SELECT path FROM photos")]
    except sqlite3.Error:
        return []


def trash(library: Path) -> list[dict]:
    """The deleted books, the last one first: [{id, name, at, days, bytes, folder}]. days: how long it stays;
    None: a book outside the library, whose folder is still where it was."""
    out = []
    for tid, info in _trashed(library).items():
        d = library / TRASH / tid
        out.append({"id": tid, "name": shown_name(Work(d), info["name"]), "at": info["at"], "folder": None,
                    "days": max(0, KEEP_DAYS - (datetime.now() - datetime.fromisoformat(info["at"])).days),
                    "bytes": _own_bytes(d)})
    for r in _registry(library)["removed"]:
        if (p := Path(r["path"])).is_dir():
            out.append({"id": r["id"], "name": shown_name(Work(p), p.name), "at": r["at"], "days": None, "bytes": 0,
                        "folder": r["path"]})
    return sorted(out, key=lambda b: b["at"], reverse=True)


def trash_count(library: Path) -> int:
    removed = (read_json(library / REGISTRY) or {}).get("removed", [])
    return len(_trashed(library)) + sum(1 for r in removed if Path(r["path"]).is_dir())


def _trashed(library: Path) -> dict[str, dict]:
    """id -> {name, root, at}: only folders autobook itself put there."""
    folder, out = library / TRASH, {}
    for d in sorted(folder.iterdir()) if folder.is_dir() else []:
        info = read_json(d / DELETED) if TRASH_ID.match(d.name) else None
        if isinstance(info, dict) and all(isinstance(info.get(k), str) for k in ("name", "root", "at")):
            out[d.name] = info
    return out


def _own_bytes(root: Path) -> int:
    """What removing the folder frees: not the files that are also somewhere else (links to the originals)."""
    total = 0
    for d, _, files in os.walk(root):
        for f in files:
            try:
                st = os.stat(os.path.join(d, f))
            except OSError:
                continue
            total += st.st_size if st.st_nlink < 2 else 0
    return total


def bring_back(library: Path, tid: str) -> str:
    """The deleted book is on the shelf again; returns its name. KeyError: there is no such book."""
    info, d = _trashed(library).get(tid), library / TRASH / tid
    if info is None:
        path = next((Path(r["path"]) for r in _registry(library)["removed"] if r["id"] == tid), None)
        if path is None:
            raise KeyError(tid)
        register_book(library, path)
        return next(n for n, w in list_books(library).items() if w.root == Work(path).root)
    name = info["name"]
    if (library / name).exists():  # there is another book with this name by now
        name = free_name(library, name)
    new = library.resolve() / name
    if str(new) != info["root"]:
        repath(d, Path(info["root"]), new)
        write_json(d / DELETED, {**info, "name": name, "root": str(new)})  # should the next step fail
    replace(d, new)
    (new / DELETED).unlink(missing_ok=True)
    log.info("%s is back from the trash", new)
    return name


def remove_for_good(library: Path, tid: str) -> None:
    """KeyError: there is no such book. A book outside the library only leaves the list."""
    if tid in _trashed(library):
        half = library / TRASH / f"{GONE}{tid}"  # from here on it cannot be brought back, even if this stops halfway
        replace(library / TRASH / tid, half)
        _remove_book(half)
        return
    data = _registry(library)
    if all(r["id"] != tid for r in data["removed"]):
        raise KeyError(tid)
    data["removed"] = [r for r in data["removed"] if r["id"] != tid]
    write_json(library / REGISTRY, data)


def empty_old_trash(library: Path) -> None:
    """Remove what was deleted more than KEEP_DAYS days ago, and what could not be removed completely before."""
    if not (library / TRASH).is_dir():
        return
    until = (datetime.now() - timedelta(days=KEEP_DAYS)).isoformat(timespec="seconds")
    for tid, info in _trashed(library).items():
        if info["at"] < until:
            log.info("%s was deleted %d days ago: removed for good", tid, KEEP_DAYS)
            _try(remove_for_good, library, tid)
    for d in (library / TRASH).glob(f"{GONE}*"):
        _try(_remove_book, d)


def _try(fn, *args) -> None:
    try:
        fn(*args)
    except (OSError, KeyError):  # tried again next time
        log.warning("could not remove %s", args[-1], exc_info=True)


def _remove_book(folder: Path) -> None:
    originals = _original_paths(Work(folder))
    remove_tree(folder, originals)
    log.info("%s removed", folder)
