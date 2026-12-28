"""New photos for a book that is already made: found, suggested chapter by chapter, put in, or let go again."""

import json
import os
import shutil
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from autobook.ai.client import AIClient
from autobook.brief.models import Brief, read_brief
from autobook.catalog import Catalog
from autobook.cluster.events import extend_events, split_events
from autobook.export.fotobuch import ExportConflict, export
from autobook.pipeline import newphotos
from autobook.pipeline.newphotos import look, place, suggest
from autobook.pipeline.scan import run_scan
from autobook.pipeline.select import build_plan
from autobook.plan.models import BookPlan
from autobook.settings import Work
from autobook.synth import generate_trip
from tests.conftest import SMALL_STOPS, FakeOpenAI, requires_fotobuch
from tests.test_web import H, _app, _wait

LISBOA = SMALL_STOPS[0]


def _pics(folder, *, day, hour=9, n=5, seed=50, place=("Lisboa", 38.7139, -9.1394), **kw):
    """n new photos in folder, a few minutes to an hour apart."""
    kw = {"no_exif_every": 0, "blur_every": 0, "burst_every": 0, "nested": False, "long_edge": 900, **kw}
    start = datetime(2026, 7, 1) + timedelta(days=day, hours=hour)
    return [p.path for p in generate_trip(folder, seed=seed, start=start, stops=[(*place, 0, n)], **kw)]


@pytest.fixture
def book(trip, tmp_path):
    """A book "B" of its own copy of the trip, made without AI. Returns (client, work, photo folder)."""
    folder = tmp_path / "Bilder" / trip[0].name
    shutil.copytree(trip[0], folder)
    c = _app(tmp_path / "lib")
    _wait(c, c.post("/api/books", json={"folder": str(folder), "name": "B"}, headers=H))
    c.post("/api/books/B/settings", json={"answers": {}, "settings": {"ai": False, "photos": 24}}, headers=H)
    _wait(c, c.post("/api/books/B/select", headers=H))
    return c, Work(tmp_path / "lib/B"), folder


def _state(c):
    return c.get("/api/books/B/state", headers=H).json()


def _look(c, **body):
    return _wait(c, c.post("/api/books/B/add", json=body, headers=H))


def _suggestion(c):
    return c.get("/api/books/B/add", headers=H).json()


def _take(c, groups, by_hand=(), left=()):
    """Put the ticked photos of a suggestion into the book, as the page does. Returns the answer."""
    chosen = [{"to": g["to"], "title": g["title"], "by_hand": list(by_hand), "left": list(left),
               "photos": [p["id"] for p in g["photos"] if (p["tick"] or p["id"] in by_hand) and p["id"] not in left]}
              for g in groups]
    s = _state(c)
    r = c.post("/api/books/B/add/place", json={"groups": chosen}, headers=H).json()
    saved = c.post("/api/books/B/plan", params={"label": "neu", "base": s["version"]}, json=r["plan"], headers=H)
    assert saved.status_code == 200, saved.text
    return r


def _undo(c):
    s = _state(c)
    step = c.get("/api/books/B/history", headers=H).json()["steps"][0]["id"]
    old = c.get(f"/api/books/B/history/{step}", headers=H).json()
    assert c.post("/api/books/B/plan", params={"undo": 1, "base": s["version"]}, json=old, headers=H).status_code == 200


# ── finding them ─────────────────────────────────────────────────────────────
def test_new_photos_go_into_the_chapter_of_their_time(book):
    c, work, folder = book
    before = _state(c)
    assert _look(c) == {"found": 0, "moved": 0, "skipped": [], "ai": None}  # nothing new, nothing changed
    assert _state(c) == before and _suggestion(c)["n"] == 0

    first = before["plan"]["chapters"][0]
    new = _pics(folder / "von Oma", day=0, n=4)
    assert _look(c)["found"] == 4
    after = _state(c)
    assert after["waiting"] == 4 and after["version"] == before["version"]  # the book itself is as it was
    assert after["summary"]["photos"] == before["summary"]["photos"] + 4
    old = {i: p["event"] for i, p in before["photos"].items()}
    assert {i: p["event"] for i, p in after["photos"].items() if i in old} == old  # every photo keeps its event
    assert [e["place"] for e in after["summary"]["events"]] == [e["place"] for e in before["summary"]["events"]]

    s = _suggestion(c)
    assert s["n"] == 4 and [g["to"] for g in s["groups"]] == [first["id"]] and s["groups"][0]["title"] == first["title"]
    assert all(p["tick"] for p in s["groups"][0]["photos"])  # so few: all of them
    r = _take(c, s["groups"], left=[s["groups"][0]["photos"][3]["id"]])
    assert len(r["added"]) == 3
    now = _state(c)
    ch = now["plan"]["chapters"][0]
    paths = {p["path"] for p in ch["photos"]}
    assert len(paths & {str(p) for p in new}) == 3 and now["waiting"] == 0
    assert [p["ts"] for p in ch["photos"]] == sorted(p["ts"] for p in ch["photos"])
    assert ch["excluded"] == [s["groups"][0]["photos"][3]["id"]]  # unticked by hand: the slider leaves it out too
    assert now["plan"]["chapters"][1:] == before["plan"]["chapters"][1:]
    assert _look(c)["found"] == 0 and _state(c)["waiting"] == 0  # known by now

    _undo(c)
    back = _state(c)
    assert back["plan"]["chapters"] == before["plan"]["chapters"] and back["waiting"] == 4  # they wait again


def test_other_days_become_a_chapter_or_join_the_closest_one(book):
    c, work, folder = book
    chapters = _state(c)["plan"]["chapters"]
    _pics(folder / "Ausflug", day=20, n=9, place=("Evora", 38.5714, -7.9135))
    few = _pics(folder / "Nachtrag", day=12, n=3, seed=51)
    assert _look(c)["found"] == 12
    groups = _suggestion(c)["groups"]
    assert [g["to"] for g in groups] == [chapters[-1]["id"], None]  # three photos are no chapter, nine are
    assert len(groups[0]["photos"]) == 3 and len(groups[1]["photos"]) == 9
    assert groups[1]["title"] == "evora"  # the name of the folder they are in, as for the other chapters
    groups[1]["title"] = "Bei den Störchen"
    _take(c, groups)
    now = _state(c)["plan"]
    assert [x["title"] for x in now["chapters"]] == [x["title"] for x in chapters] + ["Bei den Störchen"]
    new = now["chapters"][-1]
    assert new["id"] not in {x["id"] for x in chapters} and new["date_from"] == new["date_to"] == "2026-07-21"
    assert new["country"] == "PT" and new["place"] and len(new["event_ids"]) == 1
    assert len(new["photos"]) + bool(new["divider"]["photo"]) == 9
    assert now["chapters"][-2]["date_to"] == "2026-07-13" and now["book"]["date_to"] == "2026-07-21"
    assert {str(p) for p in few} <= {p["path"] for p in now["chapters"][-2]["photos"]}
    # the photo-count slider knows the new chapter
    r = c.post("/api/books/B/resize", json={"chapter": new["id"], "delta": -2}, headers=H).json()
    assert len(r["removed"]) == 2


def test_a_chapter_in_between_and_one_you_choose_yourself(book):
    c, work, folder = book
    chapters = _state(c)["plan"]["chapters"]
    _pics(folder / "a", day=5, hour=10, n=9, seed=52, place=("Coimbra", 40.2056, -8.4196))
    _look(c)
    (g,) = _suggestion(c)["groups"]
    assert g["to"] is None
    r = _take(c, [g])
    ids = [x["id"] for x in r["plan"]["chapters"]]
    starts = [x["date_from"] for x in r["plan"]["chapters"]]
    assert starts == sorted(starts) and len(ids) == len(chapters) + 1
    _undo(c)
    r = _take(c, [{**_suggestion(c)["groups"][0], "to": chapters[0]["id"]}])  # you choose another chapter
    first = r["plan"]["chapters"][0]
    assert len(r["plan"]["chapters"]) == len(chapters) and len(first["photos"]) == len(chapters[0]["photos"]) + 9
    assert first["date_to"] == max(chapters[0]["date_to"], "2026-07-06")


def test_photos_from_another_folder_and_letting_them_go(book, tmp_path):
    c, work, folder = book
    before = _state(c)
    other = tmp_path / "Handy"
    _pics(other / "DCIM", day=0, n=3)
    copy = next(folder.rglob("IMG_0001.jpg"))
    shutil.copy2(copy, other / "Kopie.jpg")  # already in the book's folder
    assert c.post("/api/books/B/add", json={"folder": str(tmp_path / "nirgends")}, headers=H).status_code == 422
    assert _look(c, folder=str(other))["found"] == 3
    assert _suggestion(c)["folders"] == [str(folder), str(other)] and Path(_photo_path(work, copy)) == copy
    # a folder that photos were added from is not "already a book"
    assert "book" not in (c.post("/api/books", json={"folder": str(other)}, headers=H).json().get("detail") or {})

    assert c.delete("/api/books/B/add", headers=H).json() == {"forgotten": 3}
    after = _state(c)
    assert _suggestion(c)["folders"] == [str(folder)] and after["waiting"] == 0
    for key in ("photos", "summary", "plan", "version", "capacity"):
        assert after[key] == before[key], key
    assert _look(c)["found"] == 0  # its own folder has none of them
    assert _look(c, folder=str(other))["found"] == 3  # and they can come back


def _photo_path(work, path):
    cat = Catalog(work.catalog)
    try:
        return next(r["path"] for r in cat.photos() if Path(r["path"]).name == path.name)
    finally:
        cat.close()


def test_renamed_and_edited_photos_are_not_new(book):
    c, work, folder = book
    before = _state(c)
    inside = [Path(p["path"]) for x in before["plan"]["chapters"] for p in x["photos"] if p["path"].endswith(".jpg")]
    renamed, edited = inside[0], inside[1]
    renamed.rename(renamed.with_name("+" + renamed.name))
    with open(edited, "ab") as f:  # as when a photo program writes stars into the file
        f.write(b"\0" * 64)
    os.utime(edited, (1_800_000_000, 1_800_000_000))
    r = _look(c)
    assert (r["found"], r["moved"]) == (0, 1)
    now = _state(c)
    paths = {p["path"] for x in now["plan"]["chapters"] for p in x["photos"]}
    assert str(renamed.with_name("+" + renamed.name)) in paths and str(renamed) not in paths
    assert now["photos"].keys() == before["photos"].keys() and now["waiting"] == 0
    assert (_look(c)["found"], _look(c)["moved"]) == (0, 0)


def test_photos_that_cannot_be_read_are_named(book):
    c, work, folder = book
    _pics(folder / "neu", day=0, n=2)
    (folder / "neu" / "kaputt.jpg").write_bytes(b"x" * 5000)
    r = _look(c)
    assert r["found"] == 2 and r["skipped"] == [{"why": "broken", "n": 1, "files": ["kaputt.jpg"]}]
    assert _state(c)["skipped"] == r["skipped"]
    (folder / "neu" / "kaputt.jpg").unlink()
    assert _look(c)["skipped"] == [] and _state(c)["skipped"] == []


def test_a_look_that_was_stopped_changes_nothing(book, monkeypatch):
    c, work, folder = book
    before = _state(c)
    _pics(folder / "neu", day=0, n=6)

    def stop(stage, done, total):
        if stage == "analysis" and done == 3:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        look(work, [folder], progress=stop)
    assert _state(c) == before  # no half-known photos anywhere
    reads = []
    monkeypatch.setattr("autobook.pipeline.scan.read_metadata", lambda *a: reads.append(a))
    assert look(work, [folder])["found"] == 6 and not reads  # what it had read is not read again
    assert _state(c)["waiting"] == 6


def test_no_folder_and_no_book_yet(book, tmp_path):
    c, work, folder = book
    folder.rename(tmp_path / "weg")
    r = c.post("/api/books/B/add", json={}, headers=H)
    assert r.status_code == 422 and r.json()["detail"]["folder"] == str(folder)
    (tmp_path / "weg").rename(folder)
    for method, url in (("get", "add"), ("delete", "add"), ("post", "add")):
        assert getattr(c, method)(f"/api/books/B/{url}").status_code == 403
    assert c.post("/api/books/B/add/place", json={"groups": [{"to": "ch_99", "photos": []}]}, headers=H).status_code == 422
    work.plan.unlink()
    assert c.post("/api/books/B/add", json={}, headers=H).status_code == 409
    assert c.get("/api/books/B/add", headers=H).status_code == 409


# ── which ones are ticked ────────────────────────────────────────────────────
def test_what_is_not_ticked_says_why(book):
    c, work, folder = book
    from PIL import Image

    plan = BookPlan.load(work.plan)
    shown = next(p for ch in plan.chapters for p in ch.photos if p.path.endswith(".jpg") and p.ts_source == "exif")
    with Image.open(shown.path) as im:  # the same picture once more, smaller, as a messenger sends it
        im.resize((im.width // 2, im.height // 2)).save(folder / "klein.jpg", exif=im.getexif())
    twins = _pics(folder / "Serie", day=0, n=2, seed=59, burst_every=2)  # two shots of the same moment
    _look(c)
    photos = {p["id"]: p for g in _suggestion(c)["groups"] for p in g["photos"]}
    cat = Catalog(work.catalog)
    id_of = {r["path"]: r["id"] for r in cat.photos()}
    cat.close()
    assert photos[id_of[str(folder / "klein.jpg")]] == {"id": id_of[str(folder / "klein.jpg")], "tick": False,
                                                       "note": "near_dup"}
    assert sorted((p["tick"], p["note"]) for i, p in photos.items() if i in {id_of[str(t)] for t in twins}) == \
        [(False, "twin"), (True, None)]
    # "none ticked" of them and one by hand: the slider never takes that one out
    small = id_of[str(folder / "klein.jpg")]
    r = _take(c, _suggestion(c)["groups"], by_hand=[small])
    by_user = {p["id"]: p["by_user"] for ch in r["plan"]["chapters"] for p in ch["photos"] if p["id"] in r["added"]}
    assert by_user[small] and sum(by_user.values()) == 1 and len(by_user) == 2
    assert [x["reason"].split(":")[0] for x in r["plan"]["rejected"] if x["id"] in photos] == ["near_dup"]


def test_of_many_photos_the_best_are_ticked(book):
    c, work, folder = book
    _pics(folder / "viele", day=0, n=40, seed=53, blur_every=5)
    _look(c)
    s = _suggestion(c)
    photos = [p for g in s["groups"] for p in g["photos"]]
    n = sum(p["tick"] for p in photos)
    assert len(photos) == 40 and 5 <= n < 30 and all(g["photos"] for g in s["groups"])
    assert all(any(p["tick"] for p in g["photos"]) for g in s["groups"])
    assert all(p["note"] is None or not p["tick"] for p in photos)


def test_favourites_are_always_suggested(fav_scanned, tmp_path):
    root = Path(Catalog(fav_scanned.catalog).kv_get("roots")[0])
    folder = tmp_path / root.name
    shutil.copytree(root, folder)
    work = Work(tmp_path / "work")
    run_scan([folder], work)
    marks = [{"kind": "folder", "pattern": "favoriten", "level": 1}]
    for k, (mode, others) in enumerate((("fill", True), ("only", False))):
        brief = Brief(target_photos=30, favourite_markers=marks, favourites_mode=mode)
        build_plan(work, brief).save(work.plan)
        extra = tmp_path / mode
        fav = _pics(extra / "Favoriten", day=1, n=4, seed=60 + k)
        _pics(extra / "Rest", day=1, n=30, seed=70 + k)
        look(work, [extra])
        photos = [p for g in suggest(work, BookPlan.load(work.plan), brief)["groups"] for p in g["photos"]]
        cat = Catalog(work.catalog)
        names = {r["id"]: r["path"] for r in cat.photos()}
        cat.close()
        ticked = {names[p["id"]] for p in photos if p["tick"]}
        assert {str(f) for f in fav} <= ticked and (len(ticked) > 4) == others, mode


def test_chapters_by_folder_get_the_photos_of_their_folder(tmp_path):
    folder = tmp_path / "2026 Portugal"
    for k, name in enumerate(("01 Anreise", "02 Strand", "03 Stadt")):
        _pics(folder / name, day=k, n=8, seed=80 + k)
    work = Work(tmp_path / "work")
    run_scan([folder], work)
    brief = Brief(target_photos=15, chaptering="folder")
    plan = build_plan(work, brief)
    assert [c.title for c in plan.chapters] == ["Anreise", "Strand", "Stadt"]
    plan.save(work.plan)
    _pics(folder / "02 Strand", day=2, hour=15, n=3, seed=90, burst_every=0)  # of another day, but in this folder
    _pics(folder / "04 Heimreise", day=2, hour=19, n=2, seed=91)
    look(work, [folder])
    got = {(g["to"], g["title"]): len(g["photos"]) for g in suggest(work, plan, brief)["groups"]}
    assert got[("ch_02", "Strand")] >= 1 and got[(None, "Heimreise")] == 2
    new, _ = place(work, plan, brief, [{"to": g["to"], "title": g["title"], "photos": [p["id"] for p in g["photos"]]}
                                       for g in suggest(work, plan, brief)["groups"]])
    assert [c.title for c in new.chapters] == ["Anreise", "Strand", "Stadt", "Heimreise"]


# ── with AI ──────────────────────────────────────────────────────────────────
@pytest.fixture
def ai_book(trip, tmp_path):
    sdk = FakeOpenAI()
    folder = tmp_path / "Bilder" / trip[0].name
    shutil.copytree(trip[0], folder)
    c = _app(tmp_path / "lib", ai_factory=lambda w, effort: AIClient(Catalog(w.catalog), sdk_client=sdk, effort=effort))
    _wait(c, c.post("/api/books", json={"folder": str(folder), "name": "B"}, headers=H))
    c.post("/api/books/B/settings", json={"answers": {}, "settings": {"ai": True, "photos": 24}}, headers=H)
    _wait(c, c.post("/api/books/B/select", headers=H))
    sdk.responses.calls.clear()
    return c, Work(tmp_path / "lib/B"), folder, sdk


def _images(sdk):
    return sum(1 for call in sdk.responses.calls for b in call["input"][0]["content"] if b["type"] == "input_image")


def test_the_ai_looks_only_at_many_new_photos(ai_book, monkeypatch):
    c, work, folder, sdk = ai_book
    assert _suggestion(c)["usd_per_100"] > 0
    _pics(folder / "wenige", day=0, n=5, seed=54)
    assert _look(c)["ai"] is None and not sdk.responses.calls  # nothing to choose: nothing to pay
    c.delete("/api/books/B/add", headers=H)

    _pics(folder / "viele", day=0, n=25, seed=55)
    assert _look(c)["ai"] == "done"
    assert 20 <= _images(sdk) <= 30  # the new ones, not the whole book again
    cat = Catalog(work.catalog)
    scores = cat.ai_latest("score")
    cat.close()
    ticked = [p["id"] for g in _suggestion(c)["groups"] for p in g["photos"] if p["tick"]]
    assert ticked and all(i in scores for i in ticked)
    r = _take(c, _suggestion(c)["groups"])
    taken = [p for ch in r["plan"]["chapters"] for p in ch["photos"] if p["id"] in r["added"]]
    assert all(p["scores"]["aesthetic"] for p in taken)

    monkeypatch.setattr("autobook.web.server.NEW_PHOTOS_USD", 0.0001)
    _pics(folder / "zu viele", day=3, n=25, seed=56)
    calls = len(sdk.responses.calls)
    assert _look(c)["ai"] == "many" and len(sdk.responses.calls) == calls and _suggestion(c)["n"] == 25


def test_without_the_ai_there_is_still_a_suggestion(ai_book, monkeypatch):
    c, work, folder, sdk = ai_book
    monkeypatch.setattr(newphotos, "ask_ai", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no network")))
    _pics(folder / "viele", day=0, n=25, seed=55)
    r = _look(c)
    assert r["ai"] == "failed" and r["found"] == 25
    assert any(p["tick"] for g in _suggestion(c)["groups"] for p in g["photos"])
    assert read_brief(work.brief).use_ai


def test_changes_are_saved_while_the_ai_is_at_work(ai_book, monkeypatch):
    c, work, folder, _sdk = ai_book
    asking, go, over = threading.Event(), threading.Event(), []

    def slow(*_a, **_k):
        asking.set()
        go.wait(15)
        over.append(True)
        return "done"

    monkeypatch.setattr(newphotos, "ask_ai", slow)
    _pics(folder / "neu", day=0, n=2, seed=54)
    job = c.post("/api/books/B/add", json={}, headers=H)
    assert asking.wait(60)
    s = _state(c)
    s["plan"]["book"]["title"] = "Neuer Titel"
    saved = c.post("/api/books/B/plan", params={"label": "Titel", "base": s["version"]}, json=s["plan"], headers=H)
    assert saved.status_code == 200 and not over
    go.set()
    assert _wait(c, job)["ai"] == "done" and BookPlan.load(work.plan).book.title == "Neuer Titel"


# ── events ───────────────────────────────────────────────────────────────────
def _at(*times, new=False):
    return [{"id": f"{'n' if new else 'o'}{t}", "taken": (datetime(2026, 7, 1) + timedelta(hours=t)).isoformat(),
             "lat": None, "lon": None} for t in times]


def _events(old, new):
    """{event id: hours of its photos} after the new photos came to the old ones."""
    known = []
    for k, ev in enumerate(split_events(old)):
        for p in ev:
            p["event_id"] = f"ev_{k + 1:02d}"
        known.append({"id": f"ev_{k + 1:02d}", "place": "A", "country": "PT", "data": {}})
    out = extend_events(old + new, known, {p["id"] for p in new})
    assert [e["idx"] for e in out] == list(range(len(out))) and [e["start"] for e in out] == sorted(e["start"] for e in out)
    return {e["id"]: [float(i[1:]) for i in e["data"]["photo_ids"]] for e in out}


def test_known_events_keep_their_ids():
    old = _at(9, 10, 11, 33, 34, 35)  # two days
    assert _events(old, []) == {"ev_01": [9, 10, 11], "ev_02": [33, 34, 35]}
    # in the middle of one, and right after the other
    assert _events(old, _at(9.5, 36, 37, new=True)) == {"ev_01": [9, 9.5, 10, 11], "ev_02": [33, 34, 35, 36, 37]}
    # between them, far from both: an event of its own with a new id, though it lies in the middle
    assert _events(old, _at(20, 21, 22, new=True)) == {"ev_01": [9, 10, 11], "ev_03": [20, 21, 22], "ev_02": [33, 34, 35]}
    # so many in between that no gap is left: two known events never become one
    got = _events(old, _at(*range(12, 33), new=True))
    assert set(got) == {"ev_01", "ev_02"} and sum(map(len, got.values())) == 27
    # one or two photos are no event: they join the closer one within a day, but not over days
    assert _events(old, _at(16, new=True))["ev_01"] == [9, 10, 11, 16]
    assert _events(old, _at(28, new=True))["ev_02"][0] == 28
    assert _events(old, _at(200, new=True))["ev_03"] == [200]
    assert _events(old, _at(-20, -5, new=True)) == {"ev_03": [-20], "ev_01": [-5, 9, 10, 11], "ev_02": [33, 34, 35]} \
        or _events(old, _at(-20, -5, new=True)) == {"ev_01": [-20, -5, 9, 10, 11], "ev_02": [33, 34, 35]}


# ── the pages ────────────────────────────────────────────────────────────────
def _pages(work):
    return json.loads(work.manifest.read_text())["pages"]


@requires_fotobuch
@pytest.mark.fotobuch
def test_the_other_pages_stay_when_photos_and_chapters_come_in(book):
    c, work, folder = book
    job = lambda **k: _wait(c, c.post("/api/books/B/export", json=k, headers=H))  # noqa: E731
    assert job()["ok"]
    before = _pages(work)
    _pics(folder / "neu", day=0, n=2, seed=57)
    _look(c)
    first = _suggestion(c)["groups"][0]["to"]
    _take(c, _suggestion(c)["groups"])
    r = job()
    assert r["ok"] and r["mode"] == "update"
    now = _pages(work)
    assert all(now[k] == v for k, v in before.items() if k != first) and sum(map(len, now[first])) == sum(map(len, before[first])) + 2

    _pics(folder / "neuer Tag", day=20, n=9, seed=58)
    _look(c)
    _take(c, _suggestion(c)["groups"])
    r = job()  # a chapter more: no question asked, because nobody edited the book in Fotobuch
    assert r["ok"] and r["mode"] == "fresh"
    new = _pages(work)
    assert len(new) == len(now) + 1 and sum(new[k] == v for k, v in now.items()) >= len(now) - 1
    _undo(c)
    assert job()["ok"] and _pages(work).keys() == now.keys()

    plan = BookPlan.load(work.plan)
    with open(work.project_parent / "book" / "book.yaml", "a") as f:  # edited in the Fotobuch program
        f.write("\n# von Hand\n")
    plan.chapters = plan.chapters[:-1]
    with pytest.raises(ExportConflict):
        export(plan, work)
