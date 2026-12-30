"""Stopping a long step: at once, and with the book as it was before."""

import threading
import time
from types import SimpleNamespace

import pytest
from PIL import Image

from autobook import app
from autobook.ai.client import AIClient
from autobook.brief.models import Brief
from autobook.catalog import Catalog
from autobook.export import fotobuch as fbx
from autobook.export.fotobuch import Fotobuch, export, load_state
from autobook.export.release import release
from autobook.files import read_json
from autobook.jobs import Jobs, Progress, Stopped, check, unstoppable
from autobook.pipeline import newphotos, scan
from autobook.pipeline.select import build_plan
from autobook.plan.models import BookPlan, Divider
from autobook.settings import Work
from autobook.update import Updater
from tests.conftest import FakeOpenAI, requires_fotobuch
from tests.test_app import FakeManager, FakeTray
from tests.test_new_photos import _look, _pics, _state, _suggestion, ai_book, book  # noqa: F401 - fixtures
from tests.test_web import H, _app, _wait


def _ended(c, jid, timeout=30):
    until = time.monotonic() + timeout
    while (j := c.get(f"/api/job/{jid}", headers=H).json())["status"] == "running":
        assert time.monotonic() < until, j
        time.sleep(0.02)
    return j


def _stop(c, jid):
    return c.post(f"/api/job/{jid}/stop", headers=H).json()["stopping"]


class At:
    """Stop a job when it gets to a certain point: the step waits there until the stop was asked for."""

    def __init__(self):
        self.reached, self.go = threading.Event(), threading.Event()

    def __call__(self, *_a, **_k):
        self.reached.set()
        assert self.go.wait(30)

    def stop(self, c, jid):
        assert self.reached.wait(60)
        asked = _stop(c, jid)
        self.go.set()
        return asked, _ended(c, jid)


# ── the runner ───────────────────────────────────────────────────────────────
def _run(jobs, fn, **kw):
    with jobs.starting:
        return jobs.start(fn, **kw)


def _until(cond, timeout=10):
    until = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < until
        time.sleep(0.01)


def test_a_step_stops_only_where_it_may():
    jobs, inside, go, done = Jobs(), threading.Event(), threading.Event(), []

    def fn(progress):
        with unstoppable(progress):
            inside.set()
            go.wait(10)
            done.append("whole")
        for i in range(1000):
            progress("later", i, 1000)
            time.sleep(0.01)

    jid = _run(jobs, fn, book="B")
    assert inside.wait(5) and jobs.get(jid)["can_stop"] is False
    assert jobs.stop(jid) is False and not jobs.get(jid)["stopping"]  # it says so instead of promising it
    go.set()
    _until(lambda: jobs.get(jid)["stage"] == "later")
    assert jobs.stop(jid) and jobs.get(jid)["stopping"]
    _until(lambda: jobs.get(jid)["status"] == "stopped")
    assert done == ["whole"] and not jobs.running() and jobs.stop(jid) is False
    assert jobs.stop("unknown") is False


def test_a_stop_is_not_taken_for_an_error():
    progress = Progress({"status": "running", "can_stop": True, "stopping": False})
    assert progress.stop()
    with pytest.raises(Stopped):
        try:
            check(progress)
        except Exception:  # noqa: BLE001 - what steps do to go on without something that failed
            pass
    with pytest.raises(Stopped), unstoppable(progress):
        raise AssertionError("must not begin")
    check(lambda *a: None)  # a plain function as progress: never stops
    with unstoppable(lambda *a: None):
        pass


def test_the_same_again_while_the_first_one_stops_is_a_new_one():
    jobs, go = Jobs(), threading.Event()

    def fn(progress):
        go.wait(10)
        check(progress)

    first = _run(jobs, fn, kind="select", once=1)
    assert _run(jobs, fn, kind="select", once=1) == first
    jobs.stop(first)
    second = _run(jobs, fn, kind="select", once=1)
    assert second != first
    go.set()
    _until(lambda: not jobs.running())
    assert (jobs.get(first)["status"], jobs.get(second)["status"]) == ("stopped", "done")


def test_closing_stops_everything_and_starts_nothing():
    jobs, quitting = Jobs(), []

    def fn(progress):
        try:
            while True:
                progress("x", 0, 1)
                time.sleep(0.01)
        except Stopped as e:
            quitting.append(e.quitting)
            raise

    for name in "AB":
        _run(jobs, fn, book=name)
    assert jobs.close(5) and quitting == [True, True]
    with pytest.raises(RuntimeError):
        _run(jobs, fn)
    slow = Jobs()
    _run(slow, lambda p: time.sleep(1))
    assert slow.close(0.05) is False  # it does not wait for ever


# ── in the browser app ───────────────────────────────────────────────────────
def test_a_new_book_nobody_wants_leaves_nothing(trip, tmp_path, monkeypatch):
    c, at = _app(tmp_path / "lib"), At()
    make = scan.make_thumbs
    monkeypatch.setattr(scan, "make_thumbs", lambda *a: (at(), make(*a))[1])
    r = c.post("/api/books", json={"folder": str(trip[0]), "name": "Falsch"}, headers=H).json()
    asked, job = at.stop(c, r["job"])
    assert asked and job["status"] == "stopped"
    assert c.get("/api/books", headers=H).json()["books"] == [] and not (tmp_path / "lib/Falsch").exists()
    assert c.get("/api/trash", headers=H).json()["books"] == []
    assert _wait(c, c.post("/api/books", json={"folder": str(trip[0]), "name": "Falsch"}, headers=H))["photos"]


def test_quitting_keeps_what_a_scan_has_found(trip, tmp_path, monkeypatch):
    c, at = _app(tmp_path / "lib"), At()
    make = scan.make_thumbs
    monkeypatch.setattr(scan, "make_thumbs", lambda *a: (at(), make(*a))[1])
    c.post("/api/books", json={"folder": str(trip[0]), "name": "B"}, headers=H)
    assert at.reached.wait(60)
    threading.Timer(0.3, at.go.set).start()
    assert c.app.state.at_work() == ["B"] and c.app.state.jobs.close(30)
    assert c.post("/api/books/B/scan", headers=H).status_code == 503  # nothing starts any more
    cat = Catalog(tmp_path / "lib/B/catalog.sqlite")
    assert cat.photos()  # the next start goes on from here
    cat.close()


def test_a_stopped_selection_leaves_the_book_as_it_was(ai_book, monkeypatch):  # noqa: F811
    c, work, _folder, sdk = ai_book
    before, was = work.plan.read_bytes(), _state(c)
    steps = c.get("/api/books/B/history", headers=H).json()
    c.post("/api/books/B/settings", json={"answers": {}, "settings": {"ai": True, "photos": 40}}, headers=H)
    at, create = At(), sdk.responses.create
    monkeypatch.setattr(sdk.responses, "create", lambda **k: (at(), create(**k))[1])
    cat = Catalog(work.catalog)
    cat.db.execute("delete from ai_results")
    cat.commit()
    jid = c.post("/api/books/B/select", headers=H).json()["job"]
    assert at.reached.wait(60) and _state(c)["job"]["kind"] == "select"
    assert _stop(c, jid)
    assert _state(c)["job"] is None  # the page does not wait for the last answers
    assert c.delete("/api/books/B", headers=H).status_code == 409  # but the book is not thrown away under them
    at.go.set()
    assert _ended(c, jid)["status"] == "stopped"
    assert work.plan.read_bytes() == before and _state(c)["version"] == was["version"]
    assert c.get("/api/books/B/history", headers=H).json() == steps
    paid = len(sdk.responses.calls)
    assert paid and cat.ai_latest("score")  # the answers that were on their way are kept
    cat.close()
    _wait(c, c.post("/api/books/B/select", headers=H))
    assert _state(c)["version"] != was["version"]


def test_an_ai_call_under_way_does_not_hold_up_the_stop(tmp_path):
    from autobook.ai.client import AIRequest

    sdk, go, begun = FakeOpenAI(), threading.Event(), []

    def slow(**k):
        begun.append(k)
        assert go.wait(20)
        raise RuntimeError("no answer")

    sdk.responses.create = slow
    cat = Catalog(tmp_path / "c.sqlite")
    ai = AIClient(cat, sdk_client=sdk, concurrency=2)
    progress = Progress({"status": "running", "can_stop": True, "stopping": False})
    ai.check = progress.check
    reqs = [AIRequest(f"r{i}", "s", [{"type": "text", "text": "x"}], {"type": "object", "properties": {}}, "score")
            for i in range(20)]
    threading.Timer(0.5, progress.stop).start()
    threading.Timer(2.0, go.set).start()
    with pytest.raises(Stopped):
        ai.run(reqs, batch=False)
    cat.close()
    assert len(begun) == 2  # of 20: the two under way; no other one was started, or paid for


def test_stopping_the_look_for_new_photos(book, monkeypatch):  # noqa: F811
    c, work, folder = book
    before = work.plan.read_bytes()
    _pics(folder / "neu", day=0, n=4, seed=71)
    at, make = At(), scan.make_thumbs
    monkeypatch.setattr(scan, "make_thumbs", lambda *a: (at(), make(*a))[1])
    asked, job = at.stop(c, c.post("/api/books/B/add", json={}, headers=H).json()["job"])
    assert asked and job["status"] == "stopped"
    assert _suggestion(c)["n"] == 0 and _state(c)["waiting"] == 0 and work.plan.read_bytes() == before
    assert _look(c)["found"] == 4


def test_stopping_the_ai_keeps_the_new_photos_that_were_found(ai_book, monkeypatch):  # noqa: F811
    c, _work, folder, _sdk = ai_book
    at = At()

    def ask(ai, *_a, **_k):
        at()
        ai.check()

    monkeypatch.setattr(newphotos, "ask_ai", ask)
    _pics(folder / "neu", day=0, n=3, seed=72)
    asked, job = at.stop(c, c.post("/api/books/B/add", json={}, headers=H).json()["job"])
    assert asked and job["status"] == "stopped" and _suggestion(c)["n"] == 3


def test_a_stopped_copy_is_gone(book, monkeypatch):  # noqa: F811
    import autobook.library as lib

    c, _work, _folder = book
    at, link = At(), lib._link
    monkeypatch.setattr(lib, "_link", lambda *a: (at(), link(*a)))
    asked, job = at.stop(c, c.post("/api/books/B/copy", json={"name": "Zwei"}, headers=H).json()["job"])
    assert asked and job["status"] == "stopped"
    books = c.get("/api/books", headers=H).json()["books"]
    assert [b["name"] for b in books] == ["B"]
    assert not list((_work.root.parent / ".cache").glob(f"{lib.COPYING}*"))


# ── pages and print file ─────────────────────────────────────────────────────
class StopAt:
    """progress that is asked to stop at a certain stage, or at the n-th look while Fotobuch runs a command."""

    def __init__(self, stage=None, done=0, command=None, looks=1):
        self.at, self.command, self.looks = (stage, done), command, looks
        self.running = None
        self.committed = False

    def __call__(self, stage, done, total):
        if (stage, done) == self.at:
            raise Stopped

    def check(self):
        if self.command and self.running and self.command in self.running:
            self.looks -= 1
            if self.looks <= 0:
                raise Stopped


def _fb(progress):
    fb = Fotobuch()
    run = fb.run

    def noting(args, cwd):
        progress.running = " ".join(map(str, args))
        try:
            return run(args, cwd)
        finally:
            progress.running = None

    fb.run = noting
    return fb


def _files(work: Work):
    """Everything that makes up the layout, by content."""
    dirs = [work.root / "fotobuch/book", work.staging, work.manifest]
    files = [f for d in dirs for f in ([d] if d.is_file() else d.rglob("*")) if f.is_file()]
    return {f.relative_to(work.root).as_posix(): f.read_bytes() for f in files if "log" not in f.parts and ".git" not in f.parts}


@requires_fotobuch
def test_a_stopped_layout_leaves_the_old_pages(work_copy, monkeypatch):
    monkeypatch.setattr(fbx, "CHECK_S", 0.02)
    plan = build_plan(work_copy, Brief(target_photos=24, language="de"), profile="square-21")
    plan.save(work_copy.plan)

    # the first layout: afterwards there is none, and the next one is not taken for a change of it
    for stop in (StopAt("render"), StopAt("fotobuch", 1), StopAt(command="build")):
        with pytest.raises(Stopped):
            export(plan, work_copy, progress=stop, fb=_fb(stop))
        assert not (work_copy.root / "fotobuch/book").exists() and not work_copy.staging.exists()
        assert not work_copy.manifest.exists() and not (work_copy.root / fbx.BEFORE).exists()
    assert export(plan, work_copy).mode == "fresh"

    before = _files(work_copy)
    plan.chapters[0].divider = Divider(style="hero", photo=plan.chapters[0].photos[0].id)  # a picture on a chapter page
    for stop in (StopAt("stage"), StopAt("fotobuch", 2), StopAt(command="build"), StopAt("fotobuch", 4)):
        with pytest.raises(Stopped):
            export(plan, work_copy, fresh=True, progress=stop, fb=_fb(stop))
        assert _files(work_copy) == before
        assert not (work_copy.root / fbx.BEFORE).exists()
    r = export(plan, work_copy)  # and the change arrives with the next layout
    assert r.mode == "update"
    opener = f"{fbx.GEN_GROUP}/ab_div_{plan.chapters[0].id}.jpg"
    assert _files(work_copy)[f"staging/{opener}"] != before[f"staging/{opener}"]


@requires_fotobuch
def test_a_layout_that_was_cut_off_is_put_right(work_copy, monkeypatch):
    """autobook was killed in the middle: nothing could be tidied up."""
    plan = build_plan(work_copy, Brief(target_photos=24, language="de"), profile="square-21")
    plan.save(work_copy.plan)
    from autobook.web.server import freshness

    with monkeypatch.context() as m:
        m.setattr(fbx, "undo_unfinished", lambda work: None)
        with pytest.raises(Stopped):
            export(plan, work_copy, progress=StopAt("fotobuch", 2))
    assert (work_copy.root / "fotobuch/book").exists() and not work_copy.manifest.exists()
    assert export(plan, work_copy).mode == "fresh"  # it was an error before: "project exists but …"
    assert not freshness(work_copy)["layout_outdated"]

    before = _files(work_copy)
    with monkeypatch.context() as m:
        m.setattr(fbx, "undo_unfinished", lambda work: None)
        with pytest.raises(Stopped):
            export(plan, work_copy, fresh=True, progress=StopAt("fotobuch", 2))
    assert _files(work_copy) != before and freshness(work_copy)["layout_outdated"]  # not taken for finished pages
    fbx.undo_unfinished(work_copy)
    assert _files(work_copy) == before
    fbx.undo_unfinished(work_copy)  # nothing more to do


@requires_fotobuch
def test_a_failed_layout_leaves_the_old_pages(work_copy, monkeypatch):
    plan = build_plan(work_copy, Brief(target_photos=24, language="de"), profile="square-21")
    export(plan, work_copy)
    before = _files(work_copy)
    with monkeypatch.context() as m:
        m.setattr(fbx, "refit_layout", lambda *a, **k: (_ for _ in ()).throw(fbx.FotobuchError("broken")))
        with pytest.raises(fbx.FotobuchError):
            export(plan, work_copy, fresh=True)
    assert _files(work_copy) == before
    assert export(plan, work_copy, fresh=True).mode == "fresh"
    assert not list(work_copy.root.glob("layout.*"))


@requires_fotobuch
def test_a_stopped_print_file_is_not_taken_for_a_finished_one(work_copy, monkeypatch):
    monkeypatch.setattr(fbx, "CHECK_S", 0.02)
    plan = build_plan(work_copy, Brief(target_photos=24, language="de"), profile="square-21")
    plan.save(work_copy.plan)
    r = export(plan, work_copy)
    assert release(work_copy).files
    done, before = work_copy.root / "release.json", load_state(r.project_dir)
    assert read_json(done)
    for stop in (StopAt(command="release"), StopAt(command="release", looks=15)):
        with pytest.raises(Stopped):
            release(work_copy, fb=_fb(stop), progress=stop)
        assert (r.project_dir.parent / "print.started").exists()
        assert not done.exists() and not (r.project_dir / "book_final.pdf").exists()
        assert load_state(r.project_dir) == before
    # a chapter page only half written when it stopped: Fotobuch itself would print it like that, without a word
    picture = next((r.project_dir / ".fotobuch").glob("cache/*/final/zz_autobook/ab_div_*.jpg"), None)
    if picture is None:  # it was stopped before that one
        (r.project_dir.parent / "print.started").unlink()
        release(work_copy)
        (r.project_dir.parent / "print.started").touch()
        picture = next((r.project_dir / ".fotobuch").glob("cache/*/final/zz_autobook/ab_div_*.jpg"))
    picture.write_bytes(picture.read_bytes()[:3000])
    assert release(work_copy).ok
    with Image.open(picture) as im:
        im.load()  # whole
    assert not (r.project_dir.parent / "print.started").exists()


@requires_fotobuch
def test_changes_are_saved_while_the_print_file_is_made(book, monkeypatch):  # noqa: F811
    import autobook.export.release as rel

    c, work, _folder = book
    assert _wait(c, c.post("/api/books/B/export", json={}, headers=H))["ok"]
    at = At()

    def slow(*_a, progress, **_k):
        at()
        check(progress)

    monkeypatch.setattr(rel, "release", slow)
    jid = c.post("/api/books/B/release", headers=H).json()["job"]
    assert at.reached.wait(30)
    s = _state(c)
    s["plan"]["book"]["title"] = "Neuer Titel"
    saved = c.post("/api/books/B/plan", params={"label": "Titel", "base": s["version"]}, json=s["plan"], headers=H)
    assert saved.status_code == 200 and BookPlan.load(work.plan).book.title == "Neuer Titel"
    new = c.post("/api/books/B/export", json={}, headers=H)  # other pages: that print file is no longer wanted
    _until(lambda: c.get(f"/api/job/{jid}", headers=H).json()["stopping"])
    at.go.set()
    assert _ended(c, jid)["status"] == "stopped" and _wait(c, new)["ok"]


def test_a_stop_needs_the_token_and_a_job(tmp_path):
    c = _app(tmp_path / "lib")
    assert c.post("/api/job/x/stop").status_code == 403
    assert c.post("/api/job/x/stop", headers=H).status_code == 404


# ── quitting ─────────────────────────────────────────────────────────────────
def _quit(monkeypatch, books, answer=None):
    monkeypatch.setattr(app, "lang", lambda: "de")
    asked = []
    monkeypatch.setattr(app, "ask_to_quit", lambda text: asked.append(text) or answer)
    server, tray = SimpleNamespace(should_exit=False), FakeTray()
    app.tray("u", server, Updater(manager=FakeManager()), pystray=tray, at_work=lambda: books)
    item = {i.text: i for i in tray.icon.menu}["Beenden"]
    return server, tray, asked, lambda: item.action(tray.icon, None)


def test_quitting_asks_while_autobook_is_working(monkeypatch):
    server, tray, asked, choose = _quit(monkeypatch, ["Portugal"], answer=False)
    choose()
    assert "„Portugal“" in asked[0] and asked[0].endswith("Trotzdem beenden?") and not server.should_exit
    server, tray, asked, choose = _quit(monkeypatch, ["Portugal", "Elsass"], answer=True)
    choose()
    assert "2 Büchern" in asked[0] and server.should_exit and tray.icon.stopped
    server, tray, asked, choose = _quit(monkeypatch, [])
    choose()
    assert not asked and server.should_exit


def test_without_a_window_to_ask_in_the_second_time_counts(monkeypatch):
    server, tray, _asked, choose = _quit(monkeypatch, [""], answer=None)
    choose()
    assert not server.should_exit and "neue Version" in tray.notes[0] and "noch einmal" in tray.notes[0]
    choose()
    assert server.should_exit


def test_the_question_is_a_window_of_windows(monkeypatch):
    import ctypes
    import sys

    seen = []
    user32 = SimpleNamespace(MessageBoxW=lambda *a: seen.append(a) or 6)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=user32), raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    assert app.ask_to_quit("Trotzdem?") is True and seen[0][1:3] == ("Trotzdem?", "autobook")
    user32.MessageBoxW = lambda *a: 7
    assert app.ask_to_quit("Trotzdem?") is False
    monkeypatch.setattr(sys, "platform", "linux")
    assert app.ask_to_quit("Trotzdem?") is None
