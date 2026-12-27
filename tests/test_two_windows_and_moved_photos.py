"""Work that could get lost without a crash: two windows, double clicks, photos that moved or were skipped."""

import json
import os
import shutil
import threading
import time
from pathlib import Path

import pytest

from autobook.catalog import Catalog
from autobook.export import fotobuch as fb_module
from autobook.export.fotobuch import PhotosMissing, export
from autobook.pipeline.relocate import relocate
from autobook.pipeline.scan import run_scan
from autobook.plan import history
from autobook.plan.models import BookPlan
from autobook.settings import Work
from autobook.web.server import plan_version, skipped_photos
from tests.conftest import requires_fotobuch
from tests.test_web import H, _app, _planned, _wait


def _state(c, name):
    return c.get(f"/api/books/{name}/state", headers=H).json()


def _titled(plan, title):
    out = json.loads(json.dumps(plan))
    out["book"]["title"] = title
    return out


# ── two windows ──────────────────────────────────────────────────────────────
def test_a_second_window_does_not_overwrite_the_first(tmp_path, work_copy):
    _, c, name = _planned(tmp_path, work_copy)
    url = f"/api/books/{name}/plan"
    a = b = _state(c, name)
    assert a["version"] == c.get(f"/api/books/{name}/version", headers=H).json()["version"]
    r = c.post(url, params={"label": "A", "base": a["version"]}, json=_titled(a["plan"], "Fenster A"), headers=H)
    assert r.status_code == 200 and r.json()["version"] != a["version"]
    # the same window goes on: each save is based on the one before
    r = c.post(url, params={"label": "A2", "base": r.json()["version"]}, json=_titled(a["plan"], "Fenster A2"), headers=H)
    assert r.status_code == 200 and r.json()["version"] == _state(c, name)["version"]

    late = c.post(url, params={"label": "B", "base": b["version"]}, json=_titled(b["plan"], "Fenster B"), headers=H)
    assert late.status_code == 409 and late.json()["detail"]["changed"]
    assert _state(c, name)["plan"]["book"]["title"] == "Fenster A2"  # nothing was overwritten
    undo = c.post(url, params={"undo": 1, "base": b["version"]}, json=b["plan"], headers=H)
    assert undo.status_code == 409  # Undo in the late window neither

    # "keep my version": saved, and Undo leads to the other one
    assert c.post(url, params={"label": "B"}, json=_titled(b["plan"], "Fenster B"), headers=H).status_code == 200
    steps = c.get(f"/api/books/{name}/history", headers=H).json()["steps"]
    other = c.get(f"/api/books/{name}/history/{steps[0]['id']}", headers=H).json()
    assert other["book"]["title"] == "Fenster A2" and _state(c, name)["plan"]["book"]["title"] == "Fenster B"
    # both windows made the same change: that is no conflict
    same = _state(c, name)["plan"]
    assert c.post(url, params={"base": b["version"]}, json=same, headers=H).status_code == 200


def test_a_new_selection_in_another_window_counts_as_a_change(tmp_path, work_copy):
    _, c, name = _planned(tmp_path, work_copy)
    old = _state(c, name)
    c.post(f"/api/books/{name}/settings", json={"answers": {}, "settings": {"ai": False, "photos": 12}}, headers=H)
    _wait(c, c.post(f"/api/books/{name}/select", headers=H))
    r = c.post(f"/api/books/{name}/plan", params={"base": old["version"]}, json=_titled(old["plan"], "alt"), headers=H)
    assert r.status_code == 409


# ── double clicks ────────────────────────────────────────────────────────────
def test_the_same_run_is_not_started_twice(tmp_path, work_copy, monkeypatch):
    from autobook.pipeline import select

    _, c, name = _planned(tmp_path, work_copy)
    go, runs, real = threading.Event(), [], select.build_plan

    def slow(*a, **k):
        runs.append(1)
        go.wait(20)
        return real(*a, **k)

    monkeypatch.setattr(select, "build_plan", slow)
    answers, start = [], lambda: answers.append(c.post(f"/api/books/{name}/select", headers=H).json()["job"])
    clicks = [threading.Thread(target=start) for _ in range(5)]
    [t.start() for t in clicks]
    [t.join() for t in clicks]
    assert len(set(answers)) == 1
    # other wishes are another run (it waits for the first one)
    c.post(f"/api/books/{name}/settings", json={"answers": {}, "settings": {"ai": False, "photos": 12}}, headers=H)
    other = c.post(f"/api/books/{name}/select", headers=H)
    assert other.json()["job"] != answers[0]
    go.set()
    _wait(c, other)
    assert len(runs) == 2
    again = c.post(f"/api/books/{name}/select", headers=H)  # finished: the same wishes may run again
    assert again.json()["job"] not in (answers[0], other.json()["job"])
    _wait(c, again)


def test_two_clicks_make_one_book(tmp_path, trip):
    c = _app(tmp_path / "lib")
    out = []
    clicks = [threading.Thread(target=lambda: out.append(c.post("/api/books", json={"folder": str(trip[0])}, headers=H)))
              for _ in range(4)]
    [t.start() for t in clicks]
    [t.join() for t in clicks]
    assert sorted(r.status_code for r in out) == [200, 409, 409, 409]
    assert len(c.get("/api/books", headers=H).json()["books"]) == 1
    _wait(c, next(r for r in out if r.status_code == 200))


# ── photos that were left out ────────────────────────────────────────────────
def test_photos_left_out_are_listed_by_reason():
    got = skipped_photos([("/x/b.jpg", "cloud-only placeholder (not downloaded)"),
                          ("C:\\Fotos\\a.jpg" if os.name == "nt" else "/x/a.jpg", "cloud-only placeholder (not downloaded)"),
                          ("/x/icon.png", "too small"), ("/x/c.jpg", "duplicate of /x/d.jpg"),
                          ("/x/e.jpg", "larger than 300 megapixels: /x/e.jpg"), ("/x/f.jpg", "cannot open /x/f.jpg: no")])
    assert got == [{"why": "cloud", "n": 2, "files": ["a.jpg", "b.jpg"]}, {"why": "broken", "n": 1, "files": ["f.jpg"]},
                   {"why": "large", "n": 1, "files": ["e.jpg"]}]
    assert skipped_photos([("/x/c.jpg", "duplicate of /x/d.jpg")]) == []


def test_look_again_after_the_photos_were_downloaded(trip, tmp_path, monkeypatch):
    from autobook.discover import walk

    folder = tmp_path / "Reise"
    folder.mkdir()
    pics = sorted(x for x in trip[0].rglob("*") if x.suffix == ".jpg")[:14]
    for i, p in enumerate(pics):
        shutil.copy2(p, folder / f"{i:02d}.jpg")
    cloud = {folder / f"{i:02d}.jpg" for i in range(9, 14)}
    inodes = {p.stat().st_ino for p in cloud}
    monkeypatch.setattr(walk, "is_cloud_placeholder", lambda st: st.st_ino in inodes)
    c = _app(tmp_path / "lib")
    _wait(c, c.post("/api/books", json={"folder": str(folder)}, headers=H))
    s = _state(c, "Reise")
    assert s["summary"]["photos"] == 9
    assert s["skipped"] == [{"why": "cloud", "n": 5, "files": sorted(p.name for p in cloud)}]
    _wait(c, c.post("/api/books/Reise/questions", json={}, headers=H))
    inodes.clear()
    assert c.post("/api/books/Reise/scan", headers=H).status_code == 409  # only on request
    _wait(c, c.post("/api/books/Reise/scan", json={"again": True}, headers=H))
    s = _state(c, "Reise")
    assert s["summary"]["photos"] == 14 and s["skipped"] == [] and s["questions"] is None
    c.post("/api/books/Reise/settings", json={"answers": {}, "settings": {"ai": False}}, headers=H)
    _wait(c, c.post("/api/books/Reise/select", headers=H))
    assert c.post("/api/books/Reise/scan", json={"again": True}, headers=H).status_code == 409  # not under a selection


# ── the folder was moved ─────────────────────────────────────────────────────
@pytest.fixture
def moved(trip, tmp_path):
    """A book of its own folder, with a plan and two changes, whose folder then moves."""
    folder = tmp_path / "Bilder" / trip[0].name
    shutil.copytree(trip[0], folder)
    c = _app(tmp_path / "lib")
    _wait(c, c.post("/api/books", json={"folder": str(folder), "name": "B"}, headers=H))
    c.post("/api/books/B/settings", json={"answers": {}, "settings": {"ai": False, "photos": 20}}, headers=H)
    _wait(c, c.post("/api/books/B/select", headers=H))
    for title in ("Eins", "Zwei"):
        s = _state(c, "B")
        c.post("/api/books/B/plan", params={"label": title, "base": s["version"]}, json=_titled(s["plan"], title), headers=H)
    return c, Work(tmp_path / "lib/B"), folder


def _with_chapter_photo(work):
    """The first chapter opens with a full-page photo. Returns (plan, chapter)."""
    plan = BookPlan.load(work.plan)
    ch = max(plan.chapters, key=lambda x: len(x.photos))
    ch.divider.style, ch.divider.photo = "hero", ch.photos.pop().id
    plan.save(work.plan)
    return plan, ch


def _all_there(work):
    cat = Catalog(work.catalog)
    try:
        return all(Path(p["path"]).is_file() for p in cat.photos()) and \
            all(Path(p.path).is_file() for p in BookPlan.load(work.plan).all_photos())
    finally:
        cat.close()


def test_a_moved_folder_is_found_again(moved, tmp_path):
    c, work, folder = moved
    before, mtime = _state(c, "B"), work.plan.stat().st_mtime_ns
    new = tmp_path / "Externe Platte" / folder.name
    new.parent.mkdir()
    shutil.move(folder, new)
    assert not _all_there(work)

    r = _wait(c, c.post("/api/books/B/move", json={"folder": str(new.parent)}, headers=H))  # the folder above it will do
    assert r["ok"] and r["found"] == r["gone"] == before["summary"]["photos"]
    after = _state(c, "B")
    assert _all_there(work) and after["info"]["folder"] == str(new)  # the real one, so folder names still count
    assert (work.root / ".autobook-book").read_text() == str(new) and work.plan.stat().st_mtime_ns == mtime
    assert after["photos"] == before["photos"] and after["summary"] == before["summary"]

    # Undo still works, and its versions know the new folder too
    steps = c.get("/api/books/B/history", headers=H).json()["steps"]
    assert [s["label"] for s in steps] == ["Zwei", "Eins"]
    old = c.get(f"/api/books/B/history/{steps[0]['id']}", headers=H).json()
    assert old["book"]["title"] == "Eins"
    assert c.post("/api/books/B/plan", params={"undo": 1, "base": after["version"]}, json=old, headers=H).status_code == 200
    assert [s["label"] for s in c.get("/api/books/B/history", headers=H).json()["steps"]] == ["Eins"] and _all_there(work)
    # the folder is known as this book's
    assert c.post("/api/books", json={"folder": str(new)}, headers=H).json()["detail"]["book"] == "B"


def test_photos_are_recognised_by_their_content(moved, tmp_path):
    c, work, folder = moved
    new = tmp_path / "Sortiert"
    for i, p in enumerate(sorted(x for x in folder.rglob("*") if x.is_file())):  # other names, folders and times
        dst = new / f"Tag {i % 3}" / f"Foto {i:03d}{p.suffix}"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(p, dst)
        os.utime(dst, (1_700_000_000 + i, 1_700_000_000 + i))
    shutil.rmtree(folder)
    seen = []
    r = relocate(work, new, lambda *a: seen.append(a))
    assert r["ok"] and r["found"] == r["gone"] == len(seen) and _all_there(work)
    cat = Catalog(work.catalog)
    assert cat.kv_get("roots") == [str(new)]
    from autobook.discover.metadata import content_id
    assert all(content_id(Path(p["path"])) == p["id"] for p in cat.photos()[:8])
    cat.close()


def test_the_wrong_folder_changes_nothing(moved, tmp_path):
    c, work, folder = moved
    wrong = tmp_path / "Andere"
    wrong.mkdir()
    for p in sorted(x for x in folder.rglob("*") if x.suffix == ".jpg")[:3]:
        shutil.copy2(p, wrong)
    shutil.move(folder, tmp_path / "weg")
    files = {f: f.read_bytes() for f in [work.plan, work.root / ".autobook-book", *work.plan_history.glob("*.json")]}
    version = plan_version(work)
    r = _wait(c, c.post("/api/books/B/move", json={"folder": str(wrong)}, headers=H))
    assert not r["ok"] and r["found"] == 3 < r["gone"]
    assert all(f.read_bytes() == was for f, was in files.items()) and plan_version(work) == version
    assert c.post("/api/books/B/move", json={"folder": str(tmp_path / "nirgends")}, headers=H).status_code == 422
    assert c.post("/api/books/B/move", json={"folder": str(wrong)}).status_code == 403


def test_versions_of_undo_are_rewritten_as_a_whole(tmp_path, work_copy):
    _, c, name = _planned(tmp_path, work_copy)
    for title in ("Eins", "Zwei"):
        c.post(f"/api/books/{name}/plan", params={"label": title}, json=_titled(_state(c, name)["plan"], title), headers=H)
    damaged = work_copy.plan_history / "plan-20200101-000000-000000.json"
    damaged.write_text("{")
    before = history.steps(work_copy.plan_history)

    def change(plan):
        for p in plan.all_photos():
            p.path = "/neu/" + Path(p.path).name
        return plan

    history.rewrite(work_copy.plan_history, change)
    assert history.steps(work_copy.plan_history) == before and damaged.read_text() == "{"
    v = BookPlan.model_validate(history.version(work_copy.plan_history, before[0]["id"]))
    assert all(p.path.startswith("/neu/") for p in v.all_photos())
    history.back_to(work_copy.plan_history, v)  # its signature follows, so Undo still finds its place
    assert [s["label"] for s in history.steps(work_copy.plan_history)] == ["Eins"]


@requires_fotobuch
def test_a_layout_without_the_photo_folder(moved, tmp_path, monkeypatch):
    """Changes that need no original still work; the others say so before anything is changed."""
    c, work, folder = moved
    job = lambda **k: _wait(c, c.post("/api/books/B/export", json=k, headers=H))  # noqa: E731
    _with_chapter_photo(work)
    away = tmp_path / "abgesteckt"
    shutil.move(folder, away)
    r = job()
    assert not r["ok"] and r["folder"] == str(folder) and len(r["missing"]) >= 20 and not work.manifest.exists()
    shutil.move(away, folder)
    assert job()["ok"]
    pages = json.loads(work.manifest.read_text())["pages"]
    project = work.project_parent / "book/book.yaml"
    pictures = {p: p.stat().st_mtime_ns for p in work.render.glob("ab_div_*.jpg")}
    assert pictures

    shutil.move(folder, away)
    s = _state(c, "B")
    p = _titled(s["plan"], "Drei")
    p["book"]["frame"] = "wide"
    c.post("/api/books/B/plan", params={"base": s["version"]}, json=p, headers=H)
    r = job()
    assert r["ok"] and r["mode"] == "update"  # everything it needs was prepared before
    assert {p: p.stat().st_mtime_ns for p in pictures} == pictures  # the chapter photo stays (no plain page)
    assert json.loads(work.manifest.read_text())["pages"] == pages

    spare = next(i for ch in s["plan"]["chapters"] for i in ch["alternatives"])
    was, sha = _state(c, "B"), project.read_bytes()
    p = json.loads(json.dumps(was["plan"]))
    p["chapters"][0]["photos"].append({"id": spare, "path": "", "ts": ""})
    c.post("/api/books/B/plan", params={"base": was["version"]}, json=p, headers=H)
    r = job()
    assert not r["ok"] and r["missing"] == [spare] and project.read_bytes() == sha
    assert not job(fresh=True)["ok"] and project.read_bytes() == sha  # from scratch needs them all: the old one stays

    assert _wait(c, c.post("/api/books/B/move", json={"folder": str(away)}, headers=H))["ok"]
    r = job()
    assert r["ok"] and spare in json.loads(work.manifest.read_text())["photos"]


@requires_fotobuch
def test_a_failed_layout_does_not_leave_a_wrong_picture_behind(moved, monkeypatch):
    c, work, folder = moved
    plan, ch = _with_chapter_photo(work)
    export(plan, work)
    pic = work.render / f"ab_div_{ch.id}.jpg"
    good = pic.read_bytes()
    plan.book.crops[ch.divider.photo] = (0.05, 0.05)
    real = fb_module._finish
    monkeypatch.setattr(fb_module, "_finish", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stopped")))
    with pytest.raises(RuntimeError):
        export(plan, work)
    assert pic.read_bytes() != good
    monkeypatch.setattr(fb_module, "_finish", real)
    del plan.book.crops[ch.divider.photo]  # the change is undone
    export(plan, work)
    assert pic.read_bytes() == good


def test_missing_originals_are_named(moved):
    c, work, folder = moved
    plan = BookPlan.load(work.plan)
    gone = plan.chapters[0].photos[0]
    Path(gone.path).unlink()
    with pytest.raises(PhotosMissing) as e:
        fb_module._need_all(plan, work)
    assert e.value.ids == [gone.id]
    assert run_scan([folder], work)["photos"] and time.time()
