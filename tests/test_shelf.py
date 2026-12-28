"""The shelf: naming, copying and deleting books, and bringing deleted ones back."""

import json
import os
import shutil
import stat
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from autobook import library as shelf
from autobook.brief.models import Brief
from autobook.export.fotobuch import export, load_state, project_sha
from autobook.files import remove_tree, write_json
from autobook.pipeline.select import build_plan
from autobook.plan.models import BookPlan
from autobook.settings import Work
from tests.conftest import requires_fotobuch
from tests.test_web import H, _app, _wait


@pytest.fixture
def lib(tmp_path, scanned) -> Path:
    """A library with one planned book, "Portugal"."""
    out = tmp_path / "lib"
    shutil.copytree(scanned.root, out / "Portugal")
    work = Work(out / "Portugal")
    build_plan(work, Brief(target_photos=24), profile="square-21").save(work.plan)
    return out


def _state(c, name):
    return c.get(f"/api/books/{name}/state", headers=H).json()


def _cards(c):
    return {b["name"]: b for b in c.get("/api/books", headers=H).json()["books"]}


def _trash(c):
    return c.get("/api/trash", headers=H).json()["books"]


def _files(root, *skip):
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file() and p.name not in skip}


def _titled(c, name, title):
    s = _state(c, name)
    s["plan"]["book"]["title"] = title
    r = c.post(f"/api/books/{name}/plan", params={"label": title, "base": s["version"]}, json=s["plan"], headers=H)
    assert r.status_code == 200, r.text


@pytest.fixture
def like_windows(monkeypatch):
    """Windows refuses to delete a read-only file."""
    real = os.unlink

    def unlink(path, *, dir_fd=None):
        if not os.stat(path, dir_fd=dir_fd, follow_symlinks=False).st_mode & stat.S_IWUSR:
            raise PermissionError(13, "read-only", str(path))
        real(path, dir_fd=dir_fd) if dir_fd is not None else real(path)

    monkeypatch.setattr(os, "unlink", unlink)


# ── names ────────────────────────────────────────────────────────────────────
def test_a_book_gets_another_name(lib):
    c = _app(lib)
    before = _state(c, "Portugal")
    title = before["plan"]["book"]["title"]
    url = "/api/books/Portugal/rename"
    assert c.post(url, json={"name": "  Für   Oma "}, headers=H).status_code == 200
    card = _cards(c)["Portugal"]  # the folder keeps its name, and so do links to the book
    assert card["label"] == "Für Oma" and card["title"] == title and _state(c, "Portugal")["version"] == before["version"]
    assert c.post(url, json={"name": " "}, headers=H).status_code == 422
    c.post(url, json={"name": title}, headers=H)
    assert _cards(c)["Portugal"]["label"] is None  # it goes by its title again

    c.post(url, json={"name": "Für Oma"}, headers=H)
    r = c.post(url, params={"label": "Titel geändert"}, json={"name": "Sommer am Meer", "cover": True}, headers=H)
    assert r.status_code == 200
    card, now = _cards(c)["Portugal"], _state(c, "Portugal")
    assert card["label"] is None and card["title"] == "Sommer am Meer" and now["version"] != before["version"]
    steps = c.get("/api/books/Portugal/history", headers=H).json()["steps"]
    assert [s["label"] for s in steps] == ["Titel geändert"]  # Undo brings the old title back
    assert c.get(f"/api/books/Portugal/history/{steps[0]['id']}", headers=H).json()["book"]["title"] == title


# ── copies ───────────────────────────────────────────────────────────────────
def test_a_copy_is_a_book_of_its_own(lib):
    c = _app(lib)
    _titled(c, "Portugal", "Eins")
    before, files = _state(c, "Portugal"), _files(lib / "Portugal")
    r = _wait(c, c.post("/api/books/Portugal/copy", json={"name": "Portugal: für Oma"}, headers=H))
    name = r["book"]
    assert name == "Portugal für Oma" and _cards(c)[name]["label"] == "Portugal: für Oma"
    copy = _state(c, name)
    same = ("plan", "version", "summary", "questions", "brief", "photos", "cost")
    assert {k: copy[k] for k in same} == {k: before[k] for k in same}
    assert [s["label"] for s in c.get(f"/api/books/{name}/history", headers=H).json()["steps"]] == ["Eins"]
    pid = before["plan"]["book"]["cover_photo"]
    assert c.get(f"/thumb/{name}/640/{pid}.jpg", headers=H).status_code == 200
    # no second copy of the thumbnails on the drive
    assert os.stat(lib / name / "thumbs" / "1024" / f"{pid}.jpg").st_nlink == 2

    _titled(c, name, "Zwei")
    assert _files(lib / "Portugal") == files
    assert not list((lib / ".cache").glob("copy-*")) and set(_cards(c)) == {"Portugal", name}
    again = _wait(c, c.post("/api/books/Portugal/copy", json={"name": "Portugal: für Oma"}, headers=H))
    assert again["book"] == "Portugal für Oma (2)"


def test_a_copy_that_fails_leaves_nothing_behind(lib, monkeypatch):
    c = _app(lib)
    monkeypatch.setattr(shelf, "SPARE_BYTES", 10**16)  # more than any drive has
    r = _wait(c, c.post("/api/books/Portugal/copy", json={"name": "B"}, headers=H))
    assert r["book"] is None and r["space"] > 10**16
    monkeypatch.undo()
    monkeypatch.setattr(shelf, "repath", lambda *a: (_ for _ in ()).throw(RuntimeError("stopped")))
    with pytest.raises(RuntimeError):
        shelf.copy_book(lib, Work(lib / "Portugal"), "B")
    assert set(_cards(c)) == {"Portugal"} and not list((lib / ".cache").glob("copy-*"))
    left = lib / ".cache" / "copy-0123"  # autobook was closed while copying
    left.mkdir()
    (left / "catalog.sqlite").write_bytes(b"")
    os.utime(left, (1_700_000_000, 1_700_000_000))
    monkeypatch.undo()
    assert set(_cards(c)) == {"Portugal"}  # half a copy is no book
    shelf.copy_book(lib, Work(lib / "Portugal"), "B")
    assert not left.exists() and set(_cards(c)) == {"Portugal", "B"}


@requires_fotobuch
def test_a_finished_book_is_copied_with_its_pages(lib):
    from autobook.export.release import release
    from autobook.web.previews import render_pages

    c = _app(lib)
    job = lambda name, what: _wait(c, c.post(f"/api/books/{name}/{what}", json={}, headers=H))  # noqa: E731
    work = Work(lib / "Portugal")
    assert job("Portugal", "export")["ok"] and job("Portugal", "release")["files"]
    pages = [p["file"] for p in render_pages(work)]
    assert not _state(c, "Portugal")["print_outdated"]
    before = _files(work.root)
    name = _wait(c, c.post("/api/books/Portugal/copy", json={"name": "Kopie"}, headers=H))["book"]
    copy = Work(lib / name)

    # nothing in the copy leads to the first book
    old = [str(work.root), json.dumps(str(work.root))[1:-1]]
    for rel, data in _files(copy.root).items():
        if ".git" not in Path(rel).parts and Path(rel).suffix != ".sqlite":
            assert not any(o.encode() in data for o in old), rel
    s = _state(c, name)
    assert not s["layout_outdated"] and not s["print_outdated"]  # it is just as finished
    assert all(Path(f).is_file() and Path(f).is_relative_to(copy.root) for f in s["release"]["files"])
    drawn = {f.name: f.stat().st_mtime_ns for f in (copy.root / "previews").iterdir()}
    assert [p["file"] for p in render_pages(copy)] == pages  # no page is drawn again
    assert {f.name: f.stat().st_mtime_ns for f in (copy.root / "previews").iterdir()} == drawn
    manifest = json.loads(copy.manifest.read_text(encoding="utf-8"))
    assert manifest["project_sha"] == project_sha(copy.project_parent / "book")

    # changing the copy leaves the first book as it is, and gives the pages the same change gives there
    def change(book):
        now = _state(c, book)
        p = now["plan"]
        p["chapters"][0]["photos"] = p["chapters"][0]["photos"][1:]
        p["book"]["title"] = "Für Oma"
        assert c.post(f"/api/books/{book}/plan", params={"base": now["version"]}, json=p, headers=H).status_code == 200
        r = job(book, "export")
        assert r["ok"] and r["mode"] == "update"
        return json.loads(Work(lib / book).manifest.read_text(encoding="utf-8"))["pages"]

    there = change(name)
    assert release(copy).ok
    assert _files(work.root) == before
    assert change("Portugal") == there


# ── deleting ─────────────────────────────────────────────────────────────────
def test_a_deleted_book_comes_back(lib, trip):
    c = _app(lib)
    c.post("/api/books/Portugal/rename", json={"name": "Unser Sommer"}, headers=H)
    before, photos = _files(lib / "Portugal"), _files(trip[0])
    tid = c.delete("/api/books/Portugal", headers=H).json()["id"]
    assert _cards(c) == {} and c.get("/api/books/Portugal/state", headers=H).status_code == 404
    assert c.get("/api/books", headers=H).json()["deleted"] == 1
    [b] = _trash(c)
    assert (b["id"], b["name"], b["days"], b["folder"]) == (tid, "Unser Sommer", 30, None) and b["bytes"] > 0
    assert c.post(f"/api/trash/{tid}/restore", headers=H).json() == {"book": "Portugal"}
    assert _files(lib / "Portugal") == before and _trash(c) == []
    assert c.post(f"/api/trash/{tid}/restore", headers=H).status_code == 404
    assert _files(trip[0]) == photos


@requires_fotobuch
def test_it_comes_back_next_to_a_new_book_with_the_same_name(lib):
    c, work = _app(lib), Work(lib / "Portugal")
    export(BookPlan.load(work.plan), work)
    tid = c.delete("/api/books/Portugal", headers=H).json()["id"]
    shutil.copytree(lib / ".trash" / tid, lib / "Portugal")
    (lib / "Portugal" / "deleted.json").unlink()
    new = _files(lib / "Portugal")
    assert c.post(f"/api/trash/{tid}/restore", headers=H).json() == {"book": "Portugal (2)"}
    back = Work(lib / "Portugal (2)")
    assert Path(json.loads(back.manifest.read_text(encoding="utf-8"))["project_dir"]) == back.project_parent / "book"
    sources = [Path(str(f["source"])) for g in load_state(back.project_parent / "book")["photos"] for f in g["files"]]
    assert sources and all(p.is_file() and p.is_relative_to(back.root) for p in sources)
    assert not _state(c, "Portugal (2)")["layout_outdated"] and _files(lib / "Portugal") == new


def test_removed_for_good_after_thirty_days_and_never_a_photo(lib, trip, like_windows):
    c = _app(lib)
    work = Work(lib / "Portugal")
    # as after a layout: a staged photo is a link to the original, and this one is read-only (from a CD)
    original = next(p for p in sorted(trip[0].rglob("*")) if p.suffix == ".jpg")
    staged = work.staging / "01_x" / "a.jpg"
    staged.parent.mkdir(parents=True)
    os.link(original, staged)
    mode = stat.S_IMODE(original.stat().st_mode)
    original.chmod(0o444)
    git = work.project_parent / "book/.git/objects/05/0cff8e"
    git.parent.mkdir(parents=True)
    git.write_bytes(b"x")
    git.chmod(0o444)
    photos = _files(trip[0])
    try:
        tid = c.delete("/api/books/Portugal", headers=H).json()["id"]
        info = lib / ".trash" / tid / "deleted.json"
        strange = lib / ".trash" / "Urlaub"  # not from autobook
        strange.mkdir()
        (strange / "a.txt").write_text("x")
        write_json(strange / "deleted.json", {"name": "Urlaub", "root": str(lib / "Urlaub"), "at": "2020-01-01T00:00:00"})
        at = lambda days: write_json(info, {**json.loads(info.read_text(encoding="utf-8")),  # noqa: E731
                                            "at": (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")})
        at(29)
        shelf.empty_old_trash(lib)
        assert _trash(c)[0]["days"] == 1
        at(31)
        shelf.empty_old_trash(lib)
        assert _trash(c) == [] and [d.name for d in (lib / ".trash").iterdir()] == ["Urlaub"]
        assert _files(trip[0]) == photos and not original.stat().st_mode & stat.S_IWUSR
    finally:
        original.chmod(mode)


def test_what_could_not_be_removed_completely_is_removed_later(lib, monkeypatch):
    c = _app(lib)
    tid = c.delete("/api/books/Portugal", headers=H).json()["id"]
    monkeypatch.setattr(shelf, "remove_tree", lambda *a: (_ for _ in ()).throw(PermissionError("open")))
    with pytest.raises(PermissionError):
        shelf.remove_for_good(lib, tid)
    assert _trash(c) == []  # half a book is not offered any more
    shelf.empty_old_trash(lib)
    assert (lib / ".trash" / f"gone-{tid}").exists()
    monkeypatch.undo()
    shelf.empty_old_trash(lib)
    assert not list((lib / ".trash").iterdir())


def test_removing_a_deleted_book_at_once(lib):
    c = _app(lib)
    tid = c.delete("/api/books/Portugal", headers=H).json()["id"]
    assert c.delete(f"/api/trash/{tid}").status_code == 403
    assert c.delete("/api/trash/..%2f..", headers=H).status_code == 404
    assert c.delete(f"/api/trash/{tid}", headers=H).status_code == 200
    assert c.delete(f"/api/trash/{tid}", headers=H).status_code == 404
    assert not list((lib / ".trash").iterdir())


def test_a_book_with_originals_in_its_folder_is_not_deleted(lib, trip):
    c, folder = _app(lib), lib / "Portugal"
    pics = folder / "Bilder"
    pics.mkdir()
    shutil.copy2(next(p for p in trip[0].rglob("*") if p.suffix == ".jpg"), pics / "a.jpg")
    (folder / ".autobook-book").write_text(str(pics))
    r = c.delete("/api/books/Portugal", headers=H)
    assert r.status_code == 409 and r.json()["detail"]["photos"] == str(pics)
    assert (pics / "a.jpg").is_file() and set(_cards(c)) == {"Portugal"}


def test_a_book_outside_the_library_only_leaves_the_shelf(tmp_path, work_copy):
    lib = tmp_path / "lib"
    lib.mkdir()
    shelf.register_book(lib, work_copy.root)
    c, name = _app(lib), work_copy.root.name
    assert _cards(c)[name]["outside"] == str(work_copy.root)
    before = _files(work_copy.root)
    tid = c.delete(f"/api/books/{name}", headers=H).json()["id"]
    [b] = _trash(c)
    assert _cards(c) == {} and b["folder"] == str(work_copy.root) and b["days"] is None
    assert c.post(f"/api/trash/{tid}/restore", headers=H).json() == {"book": name} and set(_cards(c)) == {name}
    tid = c.delete(f"/api/books/{name}", headers=H).json()["id"]
    assert c.delete(f"/api/trash/{tid}", headers=H).status_code == 200
    assert _trash(c) == [] and _cards(c) == {} and _files(work_copy.root) == before
    shelf.register_book(lib, work_copy.root)  # `autobook ui --add` shows it again
    assert set(_cards(c)) == {name}


def test_not_while_autobook_works_on_it(lib, monkeypatch):
    from autobook.pipeline import select

    c, go = _app(lib), threading.Event()
    monkeypatch.setattr(select, "build_plan", lambda *a, **k: go.wait(20) and (_ for _ in ()).throw(RuntimeError("x")))
    c.post("/api/books/Portugal/settings", json={"answers": {}, "settings": {"ai": False, "photos": 12}}, headers=H)
    c.post("/api/books/Portugal/select", headers=H)
    for r in (c.delete("/api/books/Portugal", headers=H), c.post("/api/books/Portugal/copy", json={"name": "B"}, headers=H),
              c.post("/api/books/Portugal/rename", json={"name": "B", "cover": True}, headers=H)):
        assert r.status_code == 409 and r.json()["detail"]["busy"]
    go.set()
    for _ in range(100):
        if not _state(c, "Portugal")["job"]:
            break
        time.sleep(0.05)
    assert c.delete("/api/books/Portugal", headers=H).status_code == 200


def test_another_window_cannot_bring_back_half_a_book(lib):
    c = _app(lib)
    s = _state(c, "Portugal")
    c.delete("/api/books/Portugal", headers=H)
    assert c.post("/api/books/Portugal/plan", json=s["plan"], headers=H).status_code == 404
    assert c.post("/api/books/Portugal/export", json={}, headers=H).status_code == 404
    assert c.post("/api/books/Portugal/rename", json={"name": "B"}, headers=H).status_code == 404
    assert not (lib / "Portugal").exists()


def test_a_file_that_is_open_elsewhere(lib, monkeypatch):
    def refuse(*a):
        raise PermissionError(13, "in use")

    c, before = _app(lib), _files(lib / "Portugal")
    monkeypatch.setattr(shelf, "replace", refuse)
    r = c.delete("/api/books/Portugal", headers=H)
    assert r.status_code == 409 and r.json()["detail"]["open"]
    assert _files(lib / "Portugal") == before and _trash(c) == []


def test_read_only_files_are_removed_and_originals_stay_read_only(tmp_path, like_windows):
    original, folder = tmp_path / "Foto.jpg", tmp_path / "staging"
    original.write_bytes(b"photo")
    folder.mkdir()
    os.link(original, folder / "a.jpg")
    original.chmod(0o444)
    remove_tree(folder, [str(original), str(tmp_path / "weg.jpg")])
    assert not folder.exists() and original.read_bytes() == b"photo"
    assert not original.stat().st_mode & stat.S_IWUSR
    remove_tree(folder)  # nothing there: fine
