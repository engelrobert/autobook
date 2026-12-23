"""What happens when something goes wrong in the middle: autobook is closed, the computer goes down,
a photo is odd. Nothing that was paid for, found out or arranged by hand may be lost."""

import json
import logging
import shutil
import threading
from pathlib import Path

import pytest
from PIL import Image

from autobook import files
from autobook.ai.client import AIClient
from autobook.ai.score import score_photos
from autobook.brief.models import Brief
from autobook.catalog import Catalog
from autobook.discover import metadata
from autobook.pipeline import scan as scan_module
from autobook.pipeline.scan import SAVE_EVERY, run_scan
from autobook.pipeline.select import build_plan
from autobook.plan.models import BookPlan
from autobook.settings import Work
from autobook.web.server import register_book
from tests.conftest import FakeOpenAI, fake_answer
from tests.test_web import H, _app, _planned, _wait


class Closed(BaseException):
    """autobook is closed (or killed) at this moment."""


# ── the AI run ───────────────────────────────────────────────────────────────
@pytest.mark.parametrize("at_once", [1, 4])
def test_answers_that_were_paid_for_survive_a_stopped_run(work_copy, at_once):
    cat = Catalog(work_copy.catalog)
    photos, events = cat.joined(), {e["id"]: e for e in cat.events()}

    def stop(_stage, done, _total):
        if done == 3:
            raise Closed

    first = FakeOpenAI()
    with pytest.raises(Closed):
        score_photos(AIClient(cat, sdk_client=first, concurrency=at_once), work_copy, events, photos, chunk=6,
                     batch=False, progress=stop)
    cat.close()

    cat = Catalog(work_copy.catalog)  # started again
    paid = cat.db.execute("SELECT count(*) FROM cost_ledger").fetchone()[0]
    kept = cat.db.execute("SELECT count(*) FROM ai_results").fetchone()[0]
    assert paid == len(first.responses.calls) >= 3
    assert kept >= 3 * 5  # nearly 6 photos per answer (the last one of an event has fewer)
    second = FakeOpenAI()
    scores = score_photos(AIClient(cat, sdk_client=second), work_copy, events, photos, chunk=6, batch=False)
    assert set(scores) == {p["id"] for p in photos}
    whole = FakeOpenAI()
    fresh = Catalog(work_copy.root / "fresh.sqlite")
    score_photos(AIClient(fresh, sdk_client=whole), work_copy, events, photos, chunk=6, batch=False)
    assert len(second.responses.calls) <= len(whole.responses.calls) - 3  # only the rest was asked


def test_the_other_calls_go_on_when_one_fails(work_copy):
    def answer(params):
        if not failed.is_set():
            failed.set()
            raise ConnectionError("no network for a moment")
        return fake_answer(params)

    failed = threading.Event()
    cat = Catalog(work_copy.catalog)
    photos, events = cat.joined(), {e["id"]: e for e in cat.events()}
    sdk = FakeOpenAI()
    sdk.responses.answer = answer
    ai = AIClient(cat, sdk_client=sdk)
    scores = score_photos(ai, work_copy, events, photos, chunk=6, batch=False)
    assert len(ai.errors) == 1 and 0 < len(photos) - len(scores) <= 6
    assert len(cat.kv_get("score_errors")) == 1


def test_a_whole_plan_is_the_same_whether_the_run_was_stopped_or_not(work_copy, tmp_path):
    other = Work(tmp_path / "other")
    shutil.copytree(work_copy.root, other.root)
    brief = Brief(target_photos=24)

    def stop(stage, done, _total):
        if done == 2:
            raise Closed

    with pytest.raises(Closed):
        build_plan(work_copy, brief, ai=AIClient(Catalog(work_copy.catalog), sdk_client=FakeOpenAI(), concurrency=1),
                   batch=False, progress=stop)
    a, b = (build_plan(w, brief, ai=AIClient(Catalog(w.catalog), sdk_client=FakeOpenAI(), concurrency=1), batch=False)
            for w in (work_copy, other))
    assert [[p.id for p in c.photos] for c in a.chapters] == [[p.id for p in c.photos] for c in b.chapters]


# ── the scan ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("stage", ["metadata", "analysis"])
def test_a_stopped_scan_goes_on_where_it_was(trip, tmp_path, monkeypatch, stage):
    work = Work(tmp_path / "w")

    def stop(s, done, _total):
        if s == stage and done == SAVE_EVERY + 5:
            raise Closed

    with pytest.raises(Closed):
        run_scan([trip[0]], work, progress=stop, workers=2)
    assert not work.summary.exists()
    cat = Catalog(work.catalog)
    known, analysed = len(cat.photos()), len(cat.analysis())
    cat.close()
    assert known >= SAVE_EVERY and (stage == "metadata" or analysed >= SAVE_EVERY)

    read, looked = [], []
    monkeypatch.setattr(scan_module, "read_metadata", lambda p, i: read.append(p) or metadata.read_metadata(p, i))
    real = scan_module.analyze_image
    monkeypatch.setattr(scan_module, "analyze_image", lambda im, **k: looked.append(k["path"]) or real(im, **k))
    total = run_scan([trip[0]], work)["photos"]
    assert len(read) <= len(trip[1]) - known and len(looked) == total - analysed
    whole = Work(tmp_path / "whole")
    assert run_scan([trip[0]], whole)["photos"] == total
    assert json.loads(work.summary.read_text())["events"] == json.loads(whole.summary.read_text())["events"]


def test_a_killed_scan_leaves_what_it_had_saved(trip, tmp_path):
    """Killed without any chance to tidy up: at most the photos since the last save are lost."""
    import subprocess
    import sys

    work = tmp_path / "w"
    code = ("import os, sys\nfrom pathlib import Path\nfrom autobook.pipeline.scan import run_scan, SAVE_EVERY\n"
            "from autobook.settings import Work\n"
            "def p(stage, done, total):\n    if stage == 'analysis' and done == SAVE_EVERY + 3: os._exit(9)\n"
            "run_scan([Path(sys.argv[1])], Work(Path(sys.argv[2])), progress=p)\n")
    assert subprocess.run([sys.executable, "-c", code, str(trip[0]), str(work)]).returncode == 9
    cat = Catalog(work / "catalog.sqlite")
    assert len(cat.analysis()) == SAVE_EVERY and len(cat.photos()) >= SAVE_EVERY
    cat.close()


def test_one_odd_photo_does_not_stop_the_scan(trip, tmp_path, monkeypatch):
    folder = tmp_path / "photos"
    folder.mkdir()
    for p in sorted(x for x in trip[0].rglob("*") if x.suffix == ".jpg")[:4]:
        shutil.copy(p, folder)
    good = sorted(folder.iterdir())
    Image.new("1", (20000, 16000)).save(folder / "huge.png")  # 320 megapixels
    shutil.copy(good[0], folder / "strange.jpg")
    with open(folder / "strange.jpg", "ab") as f:
        f.write(b"x")  # its own content, not a duplicate

    def odd(p, i):
        if p.name == "strange.jpg":
            raise KeyError("something nobody thought of")
        return metadata.read_metadata(p, i)

    monkeypatch.setattr(scan_module, "read_metadata", odd)
    work = Work(tmp_path / "w")
    assert run_scan([folder], work)["photos"] == len(good)
    cat = Catalog(work.catalog)
    why = {Path(p).name: w for p, w in cat.kv_get("scan_errors")}
    cat.close()
    assert "300 megapixels" in why["huge.png"] and "KeyError" in why["strange.jpg"]


def test_photos_that_are_gone_no_longer_count(trip, tmp_path):
    folder = tmp_path / "photos"
    shutil.copytree(trip[0], folder)
    work = Work(tmp_path / "w")
    before = run_scan([folder], work)["photos"]
    first = sorted(x for x in folder.rglob("*") if x.suffix == ".jpg")[0]
    first.unlink()
    assert run_scan([folder], work)["photos"] == before - 1


def test_an_unfinished_scan_goes_on_in_the_browser(trip, tmp_path):
    lib = tmp_path / "lib"
    book = lib / "Trip"
    book.mkdir(parents=True)
    (book / ".autobook-book").write_text(str(trip[0]), encoding="utf-8")

    def stop(stage, done, _total):
        if stage == "analysis" and done == 30:
            raise Closed

    with pytest.raises(Closed):
        run_scan([trip[0]], Work(book), progress=stop)
    c = _app(lib)
    assert c.get("/api/books", headers=H).json()["books"][0]["state"] == "new"
    assert c.get("/api/books/Trip/state", headers=H).json()["summary"] is None
    assert c.post("/api/books/Trip/scan").status_code in (401, 403)
    _wait(c, c.post("/api/books/Trip/scan", headers=H))
    assert c.get("/api/books/Trip/state", headers=H).json()["summary"]["photos"] > 30
    assert c.post("/api/books/Trip/scan", headers=H).status_code == 409  # finished: nothing to go on with

    (book / "summary.json").unlink()
    (book / ".autobook-book").write_text(str(tmp_path / "unplugged"), encoding="utf-8")
    r = c.post("/api/books/Trip/scan", headers=H)
    assert r.status_code == 422 and r.json()["detail"]["folder"].endswith("unplugged")


# ── files ────────────────────────────────────────────────────────────────────
def test_a_failed_save_leaves_the_old_file(tmp_path, monkeypatch):
    f = tmp_path / "book_plan.json"
    files.write_json(f, {"a": "ä"})
    assert json.loads(f.read_text(encoding="utf-8")) == {"a": "ä"}
    with pytest.raises(TypeError):
        files.write_json(f, {"a": object()})

    def full(_fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(files.os, "fsync", full)
    with pytest.raises(OSError):
        files.write_json(f, {"a": "new"})
    assert json.loads(f.read_text(encoding="utf-8")) == {"a": "ä"} and [p.name for p in tmp_path.iterdir()] == [f.name]


def test_a_save_waits_for_a_reader_on_windows(tmp_path, monkeypatch):
    f, real, tries = tmp_path / "x.json", files.os.replace, []

    def busy(a, b):
        tries.append(a)
        if len(tries) < 3:
            raise PermissionError(13, "used by another process")
        real(a, b)

    monkeypatch.setattr(files.os, "replace", busy)
    files.write_text(f, "ok")
    assert f.read_text() == "ok" and len(tries) == 3
    monkeypatch.setattr(files, "RETRY_S", 0.1)
    monkeypatch.setattr(files.os, "replace", lambda a, b: (_ for _ in ()).throw(PermissionError(13, "locked")))
    with pytest.raises(PermissionError):
        files.write_text(f, "new")
    assert f.read_text() == "ok" and len(list(tmp_path.iterdir())) == 1


@pytest.mark.parametrize("content", ["", '{"schema": "autobook.plan/1", "book": {"ti', "\0" * 500, "[]", "{}"],
                         ids=["empty", "cut off", "zeros", "list", "no plan"])
def test_a_damaged_plan_is_restored(tmp_path, work_copy, content):
    lib, c, name = _planned(tmp_path, work_copy)
    state = lambda: c.get(f"/api/books/{name}/state", headers=H)  # noqa: E731
    first = state().json()["plan"]
    for title in ("Eins", "Zwei"):
        p = json.loads(json.dumps(first))
        p["book"]["title"] = title
        assert c.post(f"/api/books/{name}/plan", params={"label": title}, json=p, headers=H).status_code == 200
    (lib / "Good").mkdir()
    shutil.copy(work_copy.catalog, lib / "Good/catalog.sqlite")
    work_copy.plan.write_text(content, encoding="utf-8")

    shelf = {b["name"]: b for b in c.get("/api/books", headers=H).json()["books"]}
    assert shelf[name]["state"] == "damaged" and shelf["Good"]["state"] == "new"  # the others still work
    assert c.get("/?t=tok").status_code == 200
    r = state()
    assert r.status_code == 409 and r.json()["detail"]["damaged"] and work_copy.plan.read_text() == content
    assert r.json()["detail"]["last_good"]["photos"] == sum(len(ch["photos"]) for ch in first["chapters"])
    assert _app(lib).post(f"/api/books/{name}/restore").status_code in (401, 403)
    assert c.post(f"/api/books/{name}/restore", headers=H).json() == {"restored": True}
    assert state().json()["plan"]["book"]["title"] == "Eins"  # the version before the last change
    steps = c.get(f"/api/books/{name}/history", headers=H).json()["steps"]
    assert [s["label"] for s in steps] == ["Eins"]  # Undo goes on from there
    kept = list(work_copy.root.glob("book_plan.damaged-*.json"))
    assert len(kept) == 1 and kept[0].read_text() == content
    assert c.post(f"/api/books/{name}/restore", headers=H).status_code == 409  # nothing to repair any more


def test_a_damaged_plan_without_an_earlier_version(tmp_path, work_copy):
    _, c, name = _planned(tmp_path, work_copy)
    shutil.rmtree(work_copy.plan_history, ignore_errors=True)
    work_copy.plan.write_text("{", encoding="utf-8")
    assert c.get(f"/api/books/{name}/state", headers=H).json()["detail"]["last_good"] is None
    assert c.post(f"/api/books/{name}/restore", headers=H).json() == {"restored": False}
    s = c.get(f"/api/books/{name}/state", headers=H).json()
    assert s["plan"] is None and s["brief"]["target_photos"] == 24  # the wishes are still there
    _wait(c, c.post(f"/api/books/{name}/select", headers=H))
    assert BookPlan.load(work_copy.plan).photo_count()


def test_other_damaged_files_are_made_again(tmp_path, work_copy):
    lib, c, name = _planned(tmp_path, work_copy)
    before = c.get(f"/api/books/{name}/state", headers=H).json()
    for f in (work_copy.summary, work_copy.brief, work_copy.questions, work_copy.manifest):
        f.write_text('{"half', encoding="utf-8")
    s = c.get(f"/api/books/{name}/state", headers=H).json()
    assert s["summary"] == before["summary"] and s["plan"] == before["plan"]
    assert s["brief"] is None and s["questions"] is None and not s["exported"]
    assert c.post(f"/api/books/{name}/select", headers=H).status_code == 409  # wishes first
    assert c.get(f"/api/books/{name}/estimate", headers=H).status_code == 200

    (lib / "books.json").write_text("{", encoding="utf-8")  # the list of books outside the library
    assert c.get("/api/books", headers=H).json()["books"] == []
    register_book(lib, work_copy.root)
    assert [b["name"] for b in c.get("/api/books", headers=H).json()["books"]] == [name]
    assert len(list(lib.glob("books.damaged-*.json"))) == 1


def test_a_damaged_catalog_is_explained_and_left_alone(tmp_path, work_copy):
    _, c, name = _planned(tmp_path, work_copy)
    work_copy.catalog.write_bytes(b"not a database" * 100)
    assert c.get("/api/books", headers=H).json()["books"][0]["state"] == "damaged"
    d = c.get(f"/api/books/{name}/state", headers=H).json()["detail"]
    assert d["damaged"] and d["catalog"] and d["folder"] == str(work_copy.root)
    assert c.post(f"/api/books/{name}/restore", headers=H).status_code == 409
    assert work_copy.catalog.read_bytes().startswith(b"not a database") and BookPlan.load(work_copy.plan)


# ── the log ──────────────────────────────────────────────────────────────────
def test_a_failed_job_is_in_the_log(tmp_path, work_copy, caplog):
    def broken(*_a, **_k):
        raise RuntimeError("the reason for it")

    lib = tmp_path / "lib"
    lib.mkdir()
    register_book(lib, work_copy.root)
    c = _app(lib, ai_factory=broken)
    name = work_copy.root.name
    c.post(f"/api/books/{name}/settings", json={"answers": {}, "settings": {"ai": True, "photos": 24}}, headers=H)
    with caplog.at_level(logging.INFO, "autobook"), pytest.raises(AssertionError, match="the reason for it"):
        _wait(c, c.post(f"/api/books/{name}/select", headers=H))
    r = next(r for r in caplog.records if r.levelno == logging.ERROR)
    assert "select" in r.getMessage() and name in r.getMessage() and r.exc_info[0] is RuntimeError
    assert any("started" in r.getMessage() for r in caplog.records)
