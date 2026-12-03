"""The browser app: library of books, new book from a folder, settings, AI run, review, pages."""

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from autobook.ai.client import AIClient
from autobook.catalog import Catalog
from autobook.settings import fotobuch_bin
from autobook.web.server import create_app, list_books, register_book
from tests.conftest import FakeOpenAI

H = {"x-autobook-token": "tok"}


def _app(library, ai_factory=None):
    return TestClient(create_app(library, "tok", ai_factory=ai_factory))


def _wait(c, started):
    jid = started.json()["job"]
    for _ in range(1200):
        j = c.get(f"/api/job/{jid}", headers=H).json()
        if j["status"] != "running":
            assert j["status"] == "done", j.get("error")
            return j["result"]
        time.sleep(0.1)
    raise AssertionError("job did not finish")


def test_token_cookie_and_global_state(tmp_path):
    c = _app(tmp_path / "lib")
    assert c.get("/api/books").status_code == 403
    assert c.get("/").status_code == 403
    r = c.get("/?t=tok")
    assert r.status_code == 200 and "initial-state" in r.text and "profiles" in r.text
    assert r.text.index("initial-state") < r.text.index("/static/js/main.js")  # state before the app
    g = c.get("/api/books").json()
    assert g["frames"] == ["none", "narrow", "wide"]
    assert {"key": "white", "bg": "#FFFFFF", "ink": "#2D3A45"} in g["swatches"]
    assert c.get("/api/books").status_code == 200  # cookie now set
    for path, media in (("js/main.js", "text/javascript"), ("js/screens/selection.js", "text/javascript"),
                        ("i18n/de.json", "application/json"), ("fonts/newsreader.woff2", "font/woff2"),
                        ("style.css", "text/css"), ("icon.svg", "image/svg+xml")):
        got = c.get(f"/static/{path}")
        assert got.status_code == 200 and got.headers["content-type"].startswith(media), path
    for bad in ("../server.py", "js/../../server.py", "js/a/b/c.js", "index.html", "fonts/OFL-inter.txt"):
        assert c.get(f"/static/{bad}").status_code == 404, bad


def test_library_lists_registered_books_and_rejects_unknown_names(tmp_path, work_copy):
    lib = tmp_path / "lib"
    lib.mkdir()
    register_book(lib, work_copy.root)
    register_book(lib, work_copy.root)  # twice: listed once
    books = list_books(lib)
    assert list(books) == [work_copy.root.name]
    c = _app(lib)
    assert [b["name"] for b in c.get("/api/books", headers=H).json()["books"]] == [work_copy.root.name]
    for bad in ("..", "../x", "nope"):
        assert c.get(f"/api/books/{bad}/state", headers=H).status_code == 404


def test_folder_picker(tmp_path, trip):
    c = _app(tmp_path / "lib")
    roots = c.get("/api/fs", headers=H).json()
    assert roots["roots"] and roots["dirs"] == []
    listing = c.get("/api/fs", params={"path": str(trip[0])}, headers=H).json()
    names = {d["name"] for d in listing["dirs"]}
    assert {"DCIM", "phone"} <= names and listing["parent"]
    assert c.get("/api/fs", params={"path": str(trip[0] / "missing")}, headers=H).status_code == 404
    tile = next(d for d in listing["dirs"] if d["photos"])
    assert tile["previews"] and tile["label"] and not tile["more"]
    img = c.get("/api/fs/preview", params={"path": tile["previews"][0]}, headers=H)
    assert img.status_code == 200 and img.headers["content-type"] == "image/jpeg"
    assert c.get("/api/fs/preview", params={"path": str(trip[0])}, headers=H).status_code == 404  # not a photo


def test_folder_names_give_dates():
    from autobook.web.server import name_dates

    assert name_dates("2025-08-30 bis 09-06 Urlaub im Jura") == ("2025-08-30", "2025-09-06")
    assert name_dates("2026-05-23 bis 06-04 Urlaub") == ("2026-05-23", "2026-06-04")
    assert name_dates("2026-07 Portugal") == ("2026-07", "2026-07")
    assert name_dates("Ostern") == (None, None) and name_dates("2026-13 nonsense") == (None, None)


def test_new_book_settings_ai_run_review(tmp_path, trip):
    sdk = FakeOpenAI()
    lib = tmp_path / "lib"
    c = _app(lib, ai_factory=lambda work, effort: AIClient(Catalog(work.catalog), sdk_client=sdk, effort=effort))
    started = c.post("/api/books", json={"folder": str(trip[0]), "name": "Portugal/2026"}, headers=H)
    name = started.json()["book"]
    assert name == "Portugal2026"  # no path separators in book names
    summary = _wait(c, started)
    assert summary["photos"] == len(trip[1])
    qs = _wait(c, c.post(f"/api/books/{name}/questions", json={"ui_language": "de"}, headers=H))
    assert {q["maps_to"] for q in qs} >= {"scope", "chaptering"}
    assert next(q for q in qs if q["maps_to"] == "title_tone")["text"] == "Wie sollen die Überschriften klingen?"
    st = c.get(f"/api/books/{name}/state", headers=H).json()
    assert st["questions_meta"] == {"lang": "de", "ai": False} and st["job"] is None
    assert st["suggest"]["highlights"] >= 20 and st["layout_outdated"]
    brief = c.post(f"/api/books/{name}/settings", headers=H, json={
        "answers": {"language": "de"},
        "settings": {"profile": "a4-landscape", "photos": 30, "per_page": 4, "subtitles": True, "ai": True,
                     "effort": "medium"}}).json()
    assert (brief["profile"], brief["target_photos"], brief["photos_per_page"], brief["effort"]) == \
        ("a4-landscape", 30, 4.0, "medium") and brief["subtitles"] and brief["use_ai"]
    est = c.get(f"/api/books/{name}/estimate", headers=H).json()
    assert est["usd"] > 0 and est["minutes"] >= 1 and est["ai"]
    plan = _wait(c, c.post(f"/api/books/{name}/select", headers=H))
    assert plan["selection"] == "ai" and plan["book"]["profile"] == "a4-landscape"
    assert all(call["reasoning"]["effort"] == "medium" for call in sdk.responses.calls)
    state = c.get(f"/api/books/{name}/state", headers=H).json()
    assert state["info"]["state"] == "planned" and state["cost"] > 0
    # review: add an alternative as a minimal record, like the page does; swap via siblings
    ch = plan["chapters"][0]
    alt = ch["alternatives"][0]
    ch["photos"].append({"id": alt, "ts": "", "weight": 1.0})
    assert c.post(f"/api/books/{name}/plan", json=plan, headers=H).status_code == 200
    ch["photos"].append({"id": "p000000000000000", "weight": 1.0})
    assert c.post(f"/api/books/{name}/plan", json=plan, headers=H).status_code == 422
    ch["photos"].pop()
    # page design: frame and colours round-trip, unknown colours are refused
    plan["book"].update(frame="wide", background="sage", page_colors={alt: "anthracite", "chapter:x": "cream"})
    assert c.post(f"/api/books/{name}/plan", json=plan, headers=H).status_code == 200
    book = c.get(f"/api/books/{name}/state", headers=H).json()["plan"]["book"]
    assert (book["frame"], book["background"], book["page_colors"]) == \
        ("wide", "sage", {alt: "anthracite", "chapter:x": "cream"})
    plan["book"]["crops"] = {alt: [0.25, 1]}
    assert c.post(f"/api/books/{name}/plan", json=plan, headers=H).status_code == 200
    assert c.get(f"/api/books/{name}/state", headers=H).json()["plan"]["book"]["crops"] == {alt: [0.25, 1.0]}
    for bad in ({"background": "pink"}, {"page_colors": {alt: "#ff0000"}}, {"frame": "huge"},
                {"crops": {alt: [1.5, 0]}}):
        assert c.post(f"/api/books/{name}/plan", json={**plan, "book": {**plan["book"], **bad}},
                      headers=H).status_code == 422, bad
    sib = c.get(f"/api/books/{name}/siblings/{ch['photos'][0]['id']}", headers=H).json()["siblings"]
    assert isinstance(sib, list)
    assert c.get(f"/thumb/{name}/320/{alt}.jpg", headers=H).status_code == 200
    assert c.get(f"/thumb/{name}/640/{alt}.jpg", headers=H).status_code == 200  # made from the 1024 one
    assert c.get(f"/thumb/{name}/500/{alt}.jpg", headers=H).status_code == 404
    assert c.get(f"/thumb/{name}/320/notanid.jpg", headers=H).status_code == 404
    r = c.post(f"/api/books/{name}/gold", json={"favourites": [alt, "../../etc/passwd"]}, headers=H)
    assert r.json()["count"] == 1
    assert c.get(f"/api/books/{name}/pages", headers=H).json() == {"pages": []}  # not laid out yet


@pytest.mark.skipif(fotobuch_bin() is None, reason="fotobuch binary not installed")
def test_layout_and_page_previews(tmp_path, work_copy):
    lib = tmp_path / "lib"
    lib.mkdir()
    register_book(lib, work_copy.root)
    c = _app(lib)
    name = work_copy.root.name
    c.post(f"/api/books/{name}/settings", json={"answers": {}, "settings": {"ai": False, "photos": 24}}, headers=H)
    _wait(c, c.post(f"/api/books/{name}/select", headers=H))
    r = _wait(c, c.post(f"/api/books/{name}/export", json={"fresh": True}, headers=H))
    assert r["ok"] and r["pages"] >= 24
    pages = c.get(f"/api/books/{name}/pages", headers=H).json()["pages"]
    assert pages[0]["kind"] == "cover" and any(p["kind"] == "opener" for p in pages)
    on_pages = {pid for p in pages for pid in p["photos"]}
    plan = json.loads(work_copy.plan.read_text())
    assert {p["id"] for ch in plan["chapters"] for p in ch["photos"]} <= on_pages
    img = c.get(pages[1]["image"], headers=H)
    assert img.status_code == 200 and img.headers["content-type"] == "image/jpeg"
    assert c.get(f"/api/books/{name}/pdf", headers=H).status_code == 200
    # where each photo sits on its page, for clicking it in the page view
    photo_pages = [p for p in pages if p["kind"] == "photos"]
    assert all(len(p["rects"]) == len(p["photos"]) for p in photo_pages)
    for r in (r for p in photo_pages for r in p["rects"]):
        assert 0 <= r["x"] < 1 and 0 <= r["y"] < 1 and 0 < r["w"] <= 1 and 0 < r["h"] <= 1
        assert r["x"] + r["w"] <= 1.0001 and r["y"] + r["h"] <= 1.0001
        assert r["ar"] > 0  # the slot's own shape, for choosing the cut
    st = c.get(f"/api/books/{name}/state", headers=H).json()
    assert not st["layout_outdated"] and st["print_outdated"] and st["release"] is None
    # print file: the checks come as codes with values, so the page can word them in any language
    rel = _wait(c, c.post(f"/api/books/{name}/release", headers=H))
    by_id = {ch["id"]: ch for ch in rel["checks"]}
    assert {"pages", "page_size", "fonts", "file_size"} <= set(by_id) and rel["ok"]
    assert by_id["pages"]["values"]["n"] >= 24 and by_id["pages"]["values"]["min"] == 24
    st = c.get(f"/api/books/{name}/state", headers=H).json()
    assert not st["print_outdated"] and st["release"]["ok"] and st["info"]["state"] == "printed"
    # a book laid out by an older autobook is laid out again (even pages, colours)
    typ = Path(json.loads(work_copy.manifest.read_text())["project_dir"]) / "book.typ"
    current = typ.read_text(encoding="utf-8")
    typ.write_text("// an older template\n", encoding="utf-8")
    assert c.get(f"/api/books/{name}/state", headers=H).json()["layout_outdated"]
    typ.write_text(current, encoding="utf-8")
    time.sleep(1.1)  # file times have one-second resolution on some file systems
    plan = json.loads(work_copy.plan.read_text())
    assert c.post(f"/api/books/{name}/plan", json=plan, headers=H).status_code == 200
    st = c.get(f"/api/books/{name}/state", headers=H).json()
    assert st["layout_outdated"] and st["print_outdated"] and st["info"]["state"] == "exported"
    # chapters moved in the overview: saved in that order, and laid out again without a conflict
    plan["chapters"] = plan["chapters"][::-1]
    order = [ch["id"] for ch in plan["chapters"]]
    assert c.post(f"/api/books/{name}/plan", json=plan, headers=H).status_code == 200
    assert [ch["id"] for ch in c.get(f"/api/books/{name}/state", headers=H).json()["plan"]["chapters"]] == order
    r = _wait(c, c.post(f"/api/books/{name}/export", json={}, headers=H))
    assert r["ok"] and r["mode"] == "update", r
    openers = [p["chapter"] for p in c.get(f"/api/books/{name}/pages", headers=H).json()["pages"] if p["kind"] == "opener"]
    assert openers == order



@pytest.mark.skipif(fotobuch_bin() is None, reason="fotobuch binary not installed")
def test_photo_count_slider_and_photos_instead_of_blank_pages(tmp_path, work_copy):
    lib = tmp_path / "lib"
    lib.mkdir()
    register_book(lib, work_copy.root)
    c = _app(lib)
    name = work_copy.root.name
    c.post(f"/api/books/{name}/settings", json={"answers": {}, "settings": {"ai": False, "photos": 8}}, headers=H)
    _wait(c, c.post(f"/api/books/{name}/select", headers=H))
    st = c.get(f"/api/books/{name}/state", headers=H).json()
    count = sum(len(ch["photos"]) for ch in st["plan"]["chapters"])
    assert st["capacity"] > count and st["pages_estimate"] > 0 and st["focus"] == {} and 0 < st["least"] <= count
    assert all(f["pages"] >= 24 and f["pages"] % 2 == 0 and f["photos"] <= st["capacity"] for f in st["fit_points"])

    # the slider: nothing is saved, the page applies the plan it gets back
    saved = work_copy.plan.read_text()
    r = c.post(f"/api/books/{name}/resize", json={"target": count + 3}, headers=H).json()
    assert r["count"] == count + 3 and len(r["added"]) == 3 and not r["removed"] and r["pages"] > 0
    assert work_copy.plan.read_text() == saved
    cid = st["plan"]["chapters"][0]["id"]
    r = c.post(f"/api/books/{name}/resize", json={"chapter": cid, "delta": 1}, headers=H).json()
    assert len(r["added"]) == 1 and r["added"][0] in {p["id"] for p in r["plan"]["chapters"][0]["photos"]}
    assert c.post(f"/api/books/{name}/resize", json={"chapter": "nope", "delta": 1}, headers=H).status_code == 422

    # your page split, a page to itself, photos put in or taken out by hand: all saved with the plan
    plan = st["plan"]
    ch = plan["chapters"][0]
    ch["pages"] = [[p["id"] for p in ch["photos"]]]
    ch["excluded"] = ["p_gone"]
    ch["photos"][0].update(layout="page", by_user=True)
    assert c.post(f"/api/books/{name}/plan", json=plan, headers=H).status_code == 200
    back = c.get(f"/api/books/{name}/state", headers=H).json()["plan"]["chapters"][0]
    assert back["pages"] == ch["pages"] and back["excluded"] == ["p_gone"]
    assert back["photos"][0]["layout"] == "page" and back["photos"][0]["by_user"]
    bad = json.loads(json.dumps(plan))
    bad["chapters"][0]["photos"][0]["layout"] = "poster"
    assert c.post(f"/api/books/{name}/plan", json=bad, headers=H).status_code == 422

    # too few photos for the printer: with the switch off blank pages stay, with it on photos come in
    plan["book"]["auto_fit"] = False
    assert c.post(f"/api/books/{name}/plan", json=plan, headers=H).status_code == 200
    r = _wait(c, c.post(f"/api/books/{name}/export", json={"fresh": True}, headers=H))
    assert r["ok"] and r["filled"] == 0 and r["blank_pages"] > 0
    blanks = r["blank_pages"]
    plan["book"]["auto_fit"] = True
    assert c.post(f"/api/books/{name}/plan", json=plan, headers=H).status_code == 200
    r = _wait(c, c.post(f"/api/books/{name}/export", json={}, headers=H))
    assert r["ok"] and r["filled"] > 0 and r["blank_pages"] < blanks and r["pages"] >= 24
    assert sum(len(ch["photos"]) for ch in json.loads(work_copy.plan.read_text())["chapters"]) > count



@pytest.fixture
def memory_keyring(monkeypatch):
    """A keyring that lives in memory (the real one is the computer's password store)."""
    import keyring
    from keyring.backend import KeyringBackend
    from keyring.errors import PasswordDeleteError

    class Memory(KeyringBackend):
        priority = 1

        def __init__(self):
            super().__init__()
            self.store = {}

        def get_password(self, service, user):
            return self.store.get((service, user))

        def set_password(self, service, user, password):
            self.store[(service, user)] = password

        def delete_password(self, service, user):
            if self.store.pop((service, user), None) is None:
                raise PasswordDeleteError("none")

    before = keyring.get_keyring()
    mem = Memory()
    keyring.set_keyring(mem)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    yield mem
    keyring.set_keyring(before)


def test_the_openai_key_is_entered_in_the_page(tmp_path, memory_keyring):
    from autobook.cli import _ui_ai_factory

    checked = []

    def check(key):
        checked.append(key)
        return "invalid" if key.endswith("bad") else "ok"

    c = TestClient(create_app(tmp_path / "lib", "tok", ai_factory=_ui_ai_factory(1.0, "gpt-6-luna"), key_check=check))
    assert c.get("/api/key").status_code == 403
    assert c.get("/api/key", headers=H).json() == {"set": False, "from_env": False, "ai_available": False}
    assert c.get("/api/books", headers=H).json()["ai_available"] is False
    assert c.post("/api/key", json={"key": "hello"}, headers=H).status_code == 422 and not checked
    good, bad = "sk-proj-" + "x" * 40, "sk-proj-" + "y" * 40 + "bad"
    assert c.post("/api/key", json={"key": bad}, headers=H).status_code == 422 and not memory_keyring.store
    r = c.post("/api/key", json={"key": f"  {good} "}, headers=H).json()
    assert r == {"ok": True, "checked": True, "ai_available": True} and checked[-1] == good
    assert list(memory_keyring.store.values()) == [good]
    assert c.get("/api/books", headers=H).json()["ai_available"] is True  # at once, no restart
    assert good not in c.get("/api/key", headers=H).text  # the key itself never goes back to the page
    assert c.delete("/api/key", headers=H).json() == {"ok": True, "ai_available": False}
    assert not memory_keyring.store


def test_updates_are_offered_and_wait_until_autobook_is_idle(tmp_path):
    from types import SimpleNamespace

    from autobook.update import Updater

    class Manager:
        downloads = 0

        def check_for_updates(self):
            return SimpleNamespace(TargetFullRelease=SimpleNamespace(Version="9.1.0"))

        def download_updates(self, info, progress):
            Manager.downloads += 1
            progress(50)
            time.sleep(0.5)  # long enough to try a second update meanwhile

    restarted = []
    up = Updater(manager=Manager(), restart=restarted.append)
    c = TestClient(create_app(tmp_path / "lib", "tok", updater=up))
    g = c.get("/api/books", headers=H).json()
    assert g["updates"] is True and g["version"]
    st = c.get("/api/update?check=true", headers=H).json()
    assert st["available"] and st["version"] == "9.1.0" and st["enabled"]
    started = c.post("/api/update/apply", headers=H)
    assert c.post("/api/update/apply", headers=H).status_code == 409  # busy with the first one
    assert _wait(c, started) == {"restarting": True, "version": "9.1.0"}
    time.sleep(2)  # the restart comes after the page got its answer
    assert len(restarted) == 1 and Manager.downloads == 1

    # without an update feed (development, Linux): nothing is offered
    c = TestClient(create_app(tmp_path / "lib", "tok", updater=Updater()))
    assert c.get("/api/books", headers=H).json()["updates"] is False
    assert c.get("/api/update?check=true", headers=H).json()["available"] is False
    assert c.post("/api/update/apply", headers=H).status_code == 409


def test_every_text_of_the_app_exists_in_every_language():
    import re
    from pathlib import Path

    static = Path(__file__).parent.parent / "src/autobook/web/static"
    langs = {f.stem: json.loads(f.read_text(encoding="utf-8")) for f in (static / "i18n").glob("*.json")}
    assert {"de", "en"} <= set(langs)
    for code, d in langs.items():
        assert set(d) == set(langs["en"]), (code, set(d) ^ set(langs["en"]))
    js = "\n".join(f.read_text(encoding="utf-8") for f in (static / "js").rglob("*.js"))
    used = set(re.findall(r'\bt\(\s*"([\w.-]+)"', js)) | set(re.findall(r'"([a-z]+\.[\w.]+)"', js)) & set(langs["en"])
    missing = {k for k in used if k not in langs["en"]}
    assert not missing, missing
    for prefix in re.findall(r"t\(`([\w.]+)\.\$\{", js):  # t(`format.${name}`) etc.
        assert any(k.startswith(prefix + ".") for k in langs["en"]), prefix
    from autobook.export.profile import available_profiles, load_profile

    for name in available_profiles():  # every format, and the printer it belongs to, has a name
        assert f"format.{name}" in langs["en"] and f"printer.{load_profile(name).printer or 'other'}" in langs["en"]


def test_print_files_for_a_printer_that_wants_them_separate(tmp_path, work_copy):
    lib = tmp_path / "lib"
    lib.mkdir()
    register_book(lib, work_copy.root)
    c = _app(lib)
    name = work_copy.root.name
    epubli = {p["name"]: p for p in c.get("/api/books", headers=H).json()["profiles"]}["epubli-a4-quer"]
    assert epubli["printer"] == "epubli" and epubli["separate_files"] and epubli["cover_typed"]
    assert epubli["max_file_mb"] == 250 and epubli["margins"] == {"hardcover": 11, "softcover": 3}
    assert epubli["calculator"].startswith("https://www.epubli.de/")
    # the files the last print run made (written by export.release): opened one by one
    out = work_copy.root / "print"
    out.mkdir()
    (out / "Lac - Innenteil.pdf").write_bytes(b"%PDF-1.7 inner")
    (out / "Lac - Umschlag.jpg").write_bytes(b"\xff\xd8 cover")
    (work_copy.root / "release.json").write_text(json.dumps({"ok": True, "checks": [], "report": "",
                                                             "files": [str(f) for f in sorted(out.iterdir())]}))
    r = c.get(f"/api/books/{name}/print-file/0", headers=H)
    assert r.status_code == 200 and r.content == b"%PDF-1.7 inner" and r.headers["content-type"] == "application/pdf"
    assert "Innenteil.pdf" in r.headers["content-disposition"]
    assert c.get(f"/api/books/{name}/print-file/1", headers=H).headers["content-type"] == "image/jpeg"
    assert c.get(f"/api/books/{name}/print-file/2", headers=H).status_code == 404
    assert c.get(f"/api/books/{name}/print-file/0").status_code in (401, 403)  # only with the token
    # the cover's size from the calculator is part of the plan; nonsense is refused
    from autobook.brief.models import Brief
    from autobook.pipeline.select import build_plan

    build_plan(work_copy, Brief(target_photos=20), profile="epubli-a4-quer").save(work_copy.plan)
    plan = json.loads(work_copy.plan.read_text())
    plan["book"]["cover_size"] = {"binding": "hardcover", "width_mm": 640, "height_mm": 236, "spine_mm": 12,
                                  "margin_mm": 11}
    assert c.post(f"/api/books/{name}/plan", json=plan, headers=H).status_code == 200
    assert json.loads(work_copy.plan.read_text())["book"]["cover_size"]["spine_mm"] == 12
    plan["book"]["cover_size"]["margin_mm"] = 400
    assert c.post(f"/api/books/{name}/plan", json=plan, headers=H).status_code == 422


def test_titles_suggested_again_without_changing_the_plan(tmp_path, work_copy):
    from autobook.brief.models import Brief
    from autobook.pipeline.select import build_plan

    sdk = FakeOpenAI()
    lib = tmp_path / "lib"
    lib.mkdir()
    register_book(lib, work_copy.root)
    build_plan(work_copy, Brief(target_photos=20, language="de")).save(work_copy.plan)
    name = work_copy.root.name
    before = work_copy.plan.read_text()
    assert _app(lib).post(f"/api/books/{name}/titles", json={}, headers=H).status_code == 422  # no key: no AI
    c = _app(lib, ai_factory=lambda work, effort: AIClient(Catalog(work.catalog), sdk_client=sdk, effort=effort))
    r = _wait(c, c.post(f"/api/books/{name}/titles", json={"tone": "poetic"}, headers=H))
    chapters = json.loads(before)["chapters"]
    assert set(r["chapters"]) == {ch["id"] for ch in chapters} and r["tone"] == "poetic"
    assert all(len(opts) == 3 and opts[0]["title"].startswith("poetic") and opts[0]["subtitle"]
               for opts in r["chapters"].values())
    assert [o["title"] for o in r["book"]] == ["Fake Book Title 1", "Fake Book Title 2", "Fake Book Title 3"]
    assert work_copy.plan.read_text() == before  # only suggestions: the page applies what you pick
    calls = len(sdk.responses.calls)
    _wait(c, c.post(f"/api/books/{name}/titles", json={"tone": "poetic"}, headers=H))
    assert len(sdk.responses.calls) == calls  # the same request again comes from the cache …
    _wait(c, c.post(f"/api/books/{name}/titles", json={"tone": "poetic", "fresh": 1}, headers=H))
    assert len(sdk.responses.calls) > calls  # … "Andere Vorschläge" asks anew
    one = _wait(c, c.post(f"/api/books/{name}/titles", json={"tone": "plain", "chapter": chapters[1]["id"],
                                                              "subtitles": False}, headers=H))
    assert list(one["chapters"]) == [chapters[1]["id"]] and one["book"] == []
    assert all(o["subtitle"] == "" for o in one["chapters"][chapters[1]["id"]])
    asked = sdk.responses.calls[-1]["input"][0]["content"][0]["text"]
    assert chapters[0]["title"] in asked  # the other chapters' titles, not to be repeated
    assert c.post(f"/api/books/{name}/titles", json={"tone": "shouting"}, headers=H).status_code == 422


def test_the_same_folder_again_opens_its_book(tmp_path, trip):
    lib = tmp_path / "lib"
    c = _app(lib)
    started = c.post("/api/books", json={"folder": str(trip[0]), "name": "Portugal"}, headers=H)
    _wait(c, started)
    parent = c.get("/api/fs", params={"path": str(trip[0].parent)}, headers=H).json()
    assert next(d for d in parent["dirs"] if d["path"] == str(trip[0]))["book"] == "Portugal"
    assert c.get("/api/fs", params={"path": str(trip[0])}, headers=H).json()["book"] == "Portugal"
    again = c.post("/api/books", json={"folder": str(trip[0]) + "/", "name": "Portugal neu"}, headers=H)
    assert again.status_code == 409 and again.json()["detail"]["book"] == "Portugal"
    second = c.post("/api/books", json={"folder": str(trip[0]), "name": "Portugal quer", "again": True}, headers=H)
    assert second.status_code == 200 and second.json()["book"] == "Portugal quer"
    _wait(c, second)
    assert {b["name"] for b in c.get("/api/books", headers=H).json()["books"]} == {"Portugal", "Portugal quer"}


def _planned(tmp_path, work_copy, photos=24):
    lib = tmp_path / "lib"
    lib.mkdir()
    register_book(lib, work_copy.root)
    c = _app(lib)
    name = work_copy.root.name
    c.post(f"/api/books/{name}/settings", json={"answers": {}, "settings": {"ai": False, "photos": photos}}, headers=H)
    _wait(c, c.post(f"/api/books/{name}/select", headers=H))
    return lib, c, name


def test_undo_reaches_back_over_a_restart(tmp_path, work_copy):
    lib, c, name = _planned(tmp_path, work_copy)
    plan = lambda: c.get(f"/api/books/{name}/state", headers=H).json()["plan"]  # noqa: E731
    steps = lambda: c.get(f"/api/books/{name}/history", headers=H).json()["steps"]  # noqa: E731

    def save(p, **q):
        assert c.post(f"/api/books/{name}/plan", params=q, json=p, headers=H).status_code == 200

    assert steps() == []
    first = plan()
    a = json.loads(json.dumps(first))
    a["book"]["title"] = "Erster Titel"
    save(a, label="Titel geändert")
    b = json.loads(json.dumps(a))
    gone = b["chapters"][0]["photos"].pop(0)
    save(b, label="Foto aus dem Buch genommen")
    save(b, label="nichts")  # the same plan again is no step
    assert [s["label"] for s in steps()] == ["Foto aus dem Buch genommen", "Titel geändert"]

    c = _app(lib)  # autobook is started again
    last = steps()[0]
    back = c.get(f"/api/books/{name}/history/{last['id']}", headers=H).json()
    assert back["chapters"][0]["photos"][0]["id"] == gone["id"] and back["book"]["title"] == "Erster Titel"
    save(back, undo=1)
    assert [s["label"] for s in steps()] == ["Titel geändert"] and plan()["book"]["title"] == "Erster Titel"
    back = c.get(f"/api/books/{name}/history/{steps()[0]['id']}", headers=H).json()
    save(back, undo=1)
    assert steps() == [] and plan()["book"]["title"] == first["book"]["title"]
    save(a, label="Titel geändert")  # Redo is a normal change
    assert [s["label"] for s in steps()] == ["Titel geändert"]
    # several quick changes saved as one, then one of them undone: the version before both stays reachable
    two = json.loads(json.dumps(a))
    two["book"]["subtitle"] = "x"
    two["book"]["frame"] = "wide"
    save(two, label="Neuer Rand")
    one = json.loads(json.dumps(two))
    one["book"]["frame"] = "narrow"
    save(one, undo=1)
    assert [s["label"] for s in steps()] == ["Neuer Rand", "Titel geändert"]

    for bad in ("nope", "..%2F..%2Fbrief", "20260101-000000-000000"):
        assert c.get(f"/api/books/{name}/history/{bad}", headers=H).status_code == 404
    assert c.get(f"/api/books/{name}/history").status_code in (401, 403)
    _wait(c, c.post(f"/api/books/{name}/select", headers=H))  # a new selection: Undo starts anew
    assert steps() == [] and list(work_copy.plan_history.glob("plan-*.json"))


def test_the_undo_list_stays_short_and_the_first_selection_is_kept(tmp_path, work_copy, monkeypatch):
    from autobook.plan import history

    monkeypatch.setattr(history, "STEPS", 5)
    monkeypatch.setattr(history, "FILES", 8)
    lib, c, name = _planned(tmp_path, work_copy)
    plan = c.get(f"/api/books/{name}/state", headers=H).json()["plan"]
    for i in range(14):
        plan["book"]["title"] = f"Titel {i}"
        assert c.post(f"/api/books/{name}/plan", params={"label": f"t{i}"}, json=plan, headers=H).status_code == 200
    steps = c.get(f"/api/books/{name}/history", headers=H).json()["steps"]
    assert [s["label"] for s in steps] == ["t13", "t12", "t11", "t10", "t9"]
    files = sorted(work_copy.plan_history.glob("plan-*.json"))
    assert len(files) <= 9
    from autobook.plan.models import BookPlan

    assert BookPlan.load(files[0]).book.title not in {f"Titel {i}" for i in range(14)}  # for the swap metric
    assert all(c.get(f"/api/books/{name}/history/{s['id']}", headers=H).status_code == 200 for s in steps)


@pytest.mark.skipif(fotobuch_bin() is None, reason="fotobuch binary not installed")
def test_small_changes_in_the_page_view(tmp_path, work_copy):
    lib, c, name = _planned(tmp_path, work_copy, photos=40)
    state = lambda: c.get(f"/api/books/{name}/state", headers=H).json()  # noqa: E731
    pages = lambda: c.get(f"/api/books/{name}/pages", headers=H).json()["pages"]  # noqa: E731

    def change(plan, label="x", **q):
        assert c.post(f"/api/books/{name}/plan", params={"label": label, **q}, json=plan, headers=H).status_code == 200
        return _wait(c, c.post(f"/api/books/{name}/export", json={}, headers=H))

    _wait(c, c.post(f"/api/books/{name}/export", json={"fresh": True}, headers=H))
    start = pages()
    plan = state()["plan"]
    split = {ch["id"]: ch["laid_out"] for ch in plan["chapters"]}
    assert all(sorted(i for pg in split[ch["id"]] for i in pg) == sorted(p["id"] for p in ch["photos"])
               for ch in plan["chapters"])  # the pages as laid out come with the plan
    assert start[0]["w_mm"] > start[1]["w_mm"] > 0

    # two photos of different pages change places: those two pages change, nothing else
    ch = max(plan["chapters"], key=lambda x: len(x["photos"]))
    one, two = [pg for pg in ch["laid_out"] if len(pg) >= 2][:2]
    a, b = one[0], two[-1]
    new = json.loads(json.dumps(plan))
    nch = next(x for x in new["chapters"] if x["id"] == ch["id"])
    for p in nch["photos"]:
        if p["id"] in (a, b):
            p.update(placed=True, by_user=True)
    nch["laid_out"] = [[b if i == a else a if i == b else i for i in pg] for pg in nch["laid_out"]]
    assert change(new, "Zwei Fotos getauscht")["mode"] == "update"
    after = pages()
    moved = [i for i, (p, q) in enumerate(zip(start, after)) if p["image"] != q["image"]]
    assert len(after) == len(start) and len(moved) == 2
    assert after[moved[0]]["photos"] == [b, *one[1:]] and after[moved[1]]["photos"] == [*two[:-1], a]
    for p in after:
        assert c.get(p["image"], headers=H).status_code == 200
    assert c.get(f"/api/books/{name}/page/..%2Fbrief.json", headers=H).status_code == 404
    assert c.get(f"/api/books/{name}/page/sizes.json", headers=H).status_code == 404

    # Undo: the very same pages, with the very same pictures
    step = c.get(f"/api/books/{name}/history", headers=H).json()["steps"][0]
    assert step["label"] == "Zwei Fotos getauscht"
    change(c.get(f"/api/books/{name}/history/{step['id']}", headers=H).json(), undo=1)
    assert [p["image"] for p in pages()] == [p["image"] for p in start]

    # two photos of one page change places: they take each other's space
    page = next(p for p in start if p["kind"] == "photos" and len(p["photos"]) >= 3)
    x, y = page["photos"][0], page["photos"][-1]
    new = json.loads(json.dumps(state()["plan"]))
    for nch in new["chapters"]:
        nch["laid_out"] = [[y if i == x else x if i == y else i for i in pg] for pg in nch["laid_out"]]
        for p in nch["photos"]:
            if p["id"] in (x, y):
                p["placed"] = True
    change(new)
    k = start.index(page)
    assert pages()[k]["photos"] == [y, *page["photos"][1:-1], x]
    assert [p["image"] for i, p in enumerate(pages()) if i != k] == [p["image"] for i, p in enumerate(start) if i != k]

    # sizes by hand and the cover's design are part of the plan, nonsense is refused
    good = state()["plan"]
    for bad in ({"cover_color": "pink"}, {"cover_spine": "wood"}):
        assert c.post(f"/api/books/{name}/plan", json={**good, "book": {**good["book"], **bad}},
                      headers=H).status_code == 422
    good["chapters"][0]["photos"][0]["size"] = "huge"
    assert c.post(f"/api/books/{name}/plan", json=good, headers=H).status_code == 422
