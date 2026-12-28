"""End-to-end against the real fotobuch binary (skipped when it is not installed)."""

import json
from pathlib import Path

import pytest
from PIL import Image
from pypdf import PdfReader

from autobook.brief.models import Brief
from autobook.catalog import Catalog
from autobook.export.fotobuch import (
    GEN_GROUP,
    cover_config,
    cover_photo_px,
    export,
    fix_dividers,
    load_state,
    save_state,
    staged_name,
)
from autobook.export.profile import available_profiles, load_profile
from autobook.export.release import release
from autobook.files import remove_tree
from autobook.pipeline.select import build_plan
from autobook.plan.models import PlanPhoto
from autobook.render.pages import COVER_SCRIM, hero_crop
from tests.conftest import requires_fotobuch


def test_profiles_load():
    names = available_profiles()
    assert "square-21" in names
    for n in names:
        p = load_profile(n)
        assert p.page_width_mm > 0 and p.cover_enabled


def test_staged_names_are_unique_and_sortable():
    used: set[str] = set()
    p = PlanPhoto(id="p1", path="/x/IMG 0001.HEIC", ts="2026-07-01T10:12:03")
    a, b = staged_name(p, used), staged_name(p, used)
    assert a == "20260701-101203_img-0001.jpg" and b == "20260701-101203_img-0001_2.jpg"


def _layout(groups_pages):
    cfg = {"page_width_mm": 210.0, "page_height_mm": 210.0, "bleed_mm": 3.0, "margin_mm": 0.0,
           "cover": {"active": True}}
    lay = [{"page": 0, "photos": ["00_cover/cover.jpg"], "slots": []}]
    for g, n in groups_pages:
        for i in range(n):
            lay.append({"page": 0, "photos": [f"{g}/{i}a.jpg", f"{g}/{i}b.jpg"], "slots": []})
    return {"config": {"book": cfg}, "photos": [], "layout": lay}


def test_the_project_folder_goes_even_with_read_only_git_objects(tmp_path):
    """Windows refuses to delete read-only files, and Git makes its objects read-only."""
    obj = tmp_path / "book" / ".git" / "objects" / "05" / "0cff8e"
    obj.parent.mkdir(parents=True)
    obj.write_bytes(b"x")
    obj.chmod(0o444)
    remove_tree(tmp_path / "book")
    assert not (tmp_path / "book").exists()


@requires_fotobuch
@pytest.mark.fotobuch
def test_export_release_update_and_fix(work_copy, monkeypatch):
    plan = build_plan(work_copy, Brief(target_photos=30, language="de"), profile="square-21")
    plan.save(work_copy.plan)
    r = export(plan, work_copy, fresh=True)
    assert r.mode == "fresh" and r.pdf.exists() and r.pages % 2 == 0 and r.pages >= 24

    preview = load_state(r.project_dir)["config"]["preview"]
    assert preview["show_preview_watermark"] is False and preview["show_borders"] is False  # clean preview

    side = (r.project_dir / "autobook.yaml").read_text(encoding="utf-8")
    assert plan.chapters[0].title in side and "Kapitel" not in side and "stats" not in side

    # final PDF + preflight
    rep = release(work_copy)
    assert rep.ok, rep.render()
    reader = PdfReader(str(rep.files[0]))
    text = "\n".join(p.extract_text() or "" for p in reader.pages)
    assert plan.book.title in text and plan.chapters[-1].title in text
    assert "\n13\n" in "\n" + text.replace(" ", "\n") + "\n"  # a page number
    inner = reader.pages[1]
    w = float(inner.mediabox.width) * 25.4 / 72
    assert abs(w - 216) < 0.3  # 210 mm + 2 × 3 mm bleed

    # incremental update: drop one photo, add one alternative, retitle
    ch = plan.chapters[1]
    dropped = ch.photos.pop(0)
    row = Catalog(work_copy.catalog).photo(ch.alternatives[0])
    ch.photos.append(PlanPhoto(id=row["id"], path=row["path"], ts=row["taken"], width=row["width"],
                               height=row["height"]))
    ch.title = "Neuer Titel"
    r2 = export(plan, work_copy, guides=True)
    assert r2.mode == "update"
    manifest = json.loads(work_copy.manifest.read_text())
    data = load_state(r2.project_dir)
    placed = {str(x) for p in data["layout"] for x in p["photos"]}
    assert manifest["photos"][row["id"]]["fid"] in placed
    assert dropped.id not in manifest["photos"]
    assert "Neuer Titel" in (r2.project_dir / "autobook.yaml").read_text(encoding="utf-8")
    assert data["config"]["preview"]["show_borders"] is True  # --guides switches them back on

    # change the cover without starting from scratch; the original photo must stay untouched
    import hashlib
    sha = lambda p: hashlib.sha256(open(p, "rb").read()).hexdigest()  # noqa: E731
    cat = Catalog(work_copy.catalog)
    old_cover_src = cat.photo(plan.book.cover_photo)["path"]
    old_sha = sha(old_cover_src)
    new_cover = next(p.id for c in plan.chapters for p in c.photos if p.id != plan.book.cover_photo)
    plan.book.cover_photo = new_cover
    r3 = export(plan, work_copy)
    assert r3.mode == "update" and "cover photo replaced" in r3.warnings
    m = json.loads(work_copy.manifest.read_text())
    assert m["cover"]["plan_id"] == new_cover
    staged = work_copy.staging / m["cover"]["fid"]
    # the new photo cut to its place on the cover and darker at the top, written next to the original
    size = cover_photo_px(cover_config(load_profile("square-21"), plan), 300)
    expected = hero_crop(cat.photo(new_cover)["path"], work_copy.root / "expected.jpg", size, None, None,
                         COVER_SCRIM, top=True)
    assert sha(staged) == sha(expected) and sha(old_cover_src) == old_sha

    # simulate a full rebuild that leaves dividers in wrong places, then fix
    lay = data["layout"]
    gen = [p for p in lay if str(p["photos"][0]).startswith(GEN_GROUP + "/ab_div")]
    others = [p for p in lay if p not in gen]
    data["layout"] = others[:1] + gen + others[1:]
    save_state(r2.project_dir, data)
    fix_dividers(work_copy)
    data = load_state(r2.project_dir)
    for c in manifest["chapters"]:
        idx = next(i for i, p in enumerate(data["layout"]) if str(p["photos"][0]) == f"{GEN_GROUP}/ab_div_{c['id']}.jpg")
        assert str(data["layout"][idx + 1]["photos"][0]).startswith(c["group"] + "/")

    # bigger changes: patched page by page if the layout was edited by hand (fix_dividers saved it), however many
    # updates ago that was; laid out from scratch if nobody touched it since the last fresh layout
    import autobook.export.fotobuch as fbx
    monkeypatch.setattr(fbx, "BIG_CHANGE_MIN", 2)
    monkeypatch.setattr(fbx, "BIG_CHANGE_SHARE", 0.0)

    def swap(n):
        for c in plan.chapters[:n]:
            alt = next(a for a in c.alternatives if a not in {p.id for p in c.photos})
            row = cat.photo(alt)
            c.photos[-1] = PlanPhoto(id=row["id"], path=row["path"], ts=row["taken"], width=row["width"],
                                     height=row["height"])
            c.alternatives.remove(alt)

    swap(2)
    r4 = export(plan, work_copy)
    assert r4.mode == "update" and r4.warnings[0] == "update: 2 added, 2 removed"
    placed = {str(x) for p in load_state(r4.project_dir)["layout"] for x in p["photos"]}
    m = json.loads(work_copy.manifest.read_text())
    assert all(m["photos"][p.id]["fid"] in placed for c in plan.chapters for p in c.photos)
    swap(2)
    assert export(plan, work_copy).mode == "update"
    export(plan, work_copy, fresh=True, guides=True)
    swap(2)
    r5 = export(plan, work_copy)
    assert r5.mode == "fresh" and "laid out from scratch" in r5.warnings[0]
    assert load_state(r5.project_dir)["config"]["preview"]["show_borders"] is True  # guides kept


@requires_fotobuch
@pytest.mark.fotobuch
def test_chapters_moved_by_hand_are_an_update_not_a_conflict(work_copy):
    from autobook.export.fotobuch import PROJECT, ExportConflict

    plan = build_plan(work_copy, Brief(target_photos=30, language="de"), profile="square-21")
    assert len(plan.chapters) >= 3
    export(plan, work_copy, fresh=True)
    a = plan.chapters[0]
    ids = [p.id for p in a.photos]
    assert len(ids) >= 3
    split = [ids[:1], ids[1:3], *([ids[3:]] if ids[3:] else [])]  # pages split by hand travel along
    a.pages = split
    plan.chapters = plan.chapters[1:] + [a]  # the first chapter goes to the end
    r = export(plan, work_copy)
    assert r.mode == "update"

    m = json.loads(work_copy.manifest.read_text())
    assert [c["id"] for c in m["chapters"]] == [c.id for c in plan.chapters]
    lay = load_state(r.project_dir)["layout"]
    first = lambda pid: next(i for i, p in enumerate(lay) if pid in {str(x) for x in p["photos"]})  # noqa: E731
    divs = [first(f"{GEN_GROUP}/ab_div_{c.id}.jpg") for c in plan.chapters]
    assert divs == sorted(divs)  # the chapter pages in the new order
    fid = {k: v["fid"] for k, v in m["photos"].items()}
    pages = [[fid[i] for i in pg] for pg in split[:2]]
    assert all(any({str(x) for x in p["photos"]} == set(pg) for p in lay) for pg in pages)
    assert divs[-1] < first(pages[0][0]) < first(pages[1][0])

    with open(r.project_dir / f"{PROJECT}.yaml", "a", encoding="utf-8") as f:  # edited in the Fotobuch program
        f.write("\n# by hand\n")
    b = max(plan.chapters, key=lambda ch: len(ch.photos))
    b.photos, b.pages = b.photos[:-1], None
    assert export(plan, work_copy).mode == "update"  # keeps what was done there
    plan.chapters = plan.chapters[:-1]  # a chapter less needs a new layout: never without asking, also not now
    with pytest.raises(ExportConflict):
        export(plan, work_copy)
    export(plan, work_copy, fresh=True)
    plan.chapters = plan.chapters[:-1]  # nothing done by hand any more
    assert export(plan, work_copy).mode == "fresh"



def test_too_few_photos_are_padded_to_the_printers_minimum(work_copy):
    plan = build_plan(work_copy, Brief(target_photos=8), profile="square-21")
    r = export(plan, work_copy, fresh=True)
    assert r.pages == 24  # square-21: at least 24 pages
    assert any("blank pages added" in w for w in r.warnings)



@requires_fotobuch
def test_pages_fill_the_frame_and_take_colours(work_copy):
    import pypdfium2 as pdfium

    from autobook.export.fill import _photo_pages, page_box
    from autobook.export.fotobuch import _yaml
    from autobook.export.style import SWATCHES, paint

    def edges(data, frame):
        """Per photo page: the empty space (left, top, right, bottom) between the frame box and its photos."""
        x, y, w, h = page_box(data["config"]["book"], frame)
        out = []
        for _, page in _photo_pages(data):
            s = page["slots"]
            out.append((min(q["x_mm"] for q in s) - x, min(q["y_mm"] for q in s) - y,
                        x + w - max(q["x_mm"] + q["width_mm"] for q in s),
                        y + h - max(q["y_mm"] + q["height_mm"] for q in s)))
        return out

    plan = build_plan(work_copy, Brief(target_photos=30), profile="square-21")
    r = export(plan, work_copy, fresh=True)
    data = load_state(r.project_dir)
    assert all(p.get("mode") == "manual" for _, p in _photo_pages(data))  # Fotobuch keeps our slots
    for left, top, right, bottom in edges(data, 8):  # narrow frame: filled, or centred with even space
        assert abs(left - right) < 0.05 and abs(top - bottom) < 0.05 and min(left, top) < 0.05
    side = _yaml().load((r.project_dir / "autobook.yaml").read_text(encoding="utf-8"))
    assert side["frame_mm"] == 8 and side["paper"]["bg"] == SWATCHES["white"] and not side["fills"]

    # colours only: a quick update; the page with the chosen first photo turns anthracite
    m = json.loads(work_copy.manifest.read_text())
    plan_of = {v["fid"]: k for k, v in m["photos"].items()}
    idx, page = next(_photo_pages(data))
    plan.book.background = "sage"
    plan.book.page_colors = {plan_of[str(page["photos"][0])]: "anthracite"}
    opener = plan.chapters[0]  # a plain chapter page in its own colour
    opener.divider.style, opener.divider.photo = "plain", None
    plan.book.page_colors[f"chapter:{opener.id}"] = "black"
    (r.project_dir / "book.typ").write_text("// a template from an older autobook\n", encoding="utf-8")
    r2 = export(plan, work_copy)
    assert r2.mode == "update" and r2.warnings[0] == "update: 0 added, 0 removed"
    side = _yaml().load((r2.project_dir / "autobook.yaml").read_text(encoding="utf-8"))
    assert side["paper"] == paint("sage") and side["fills"] == {
        str(page["photos"][0]): paint("anthracite"), f"{GEN_GROUP}/ab_div_{opener.id}.jpg": paint("black")}
    from PIL import Image
    with Image.open(work_copy.render / f"ab_div_{opener.id}.jpg") as im:
        assert max(abs(a - b) for a, b in zip(im.getpixel((im.width // 2, im.height // 2)), (0x1A, 0x1A, 0x1A))) < 6
    doc = pdfium.PdfDocument(str(r2.pdf))
    try:
        def corner(i):  # a pixel in the frame, 4 mm in from the trim corner
            im = doc[i].render(scale=2).to_pil().convert("RGB")
            px = round(7 / 25.4 * 72 * 2)
            return im.getpixel((px, px))
        dark, other = corner(idx), corner(next(i for i, _ in _photo_pages(data) if i != idx))
    finally:
        doc.close()
    assert max(abs(a - b) for a, b in zip(dark, (0x3B, 0x3B, 0x3D))) < 12
    assert max(abs(a - b) for a, b in zip(other, (0xB7, 0xC2, 0xA9))) < 12

    # no frame: the photos run into the bleed
    plan.book.frame = "none"
    r3 = export(plan, work_copy)
    data = load_state(r3.project_dir)
    for left, top, right, bottom in edges(data, 0):
        assert abs(left - right) < 0.05 and abs(top - bottom) < 0.05 and min(left, top) < 0.05

    # choosing the cut: a trimmed photo moves inside its slot (here the cover, which loses a lot)
    def cover_slot_pixels(pdf):
        cfg = load_state(r3.project_dir)["config"]["book"]["cover"]
        slot = load_state(r3.project_dir)["layout"][0]["slots"][0]
        doc = pdfium.PdfDocument(str(pdf))
        try:
            im = doc[0].render(scale=0.5).to_pil().convert("L")
        finally:
            doc.close()
        k = 72 / 25.4 * 0.5
        x0, y0 = (slot["x_mm"] + cfg["bleed_mm"]) * k, (slot["y_mm"] + cfg["bleed_mm"]) * k
        x1, y1 = x0 + slot["width_mm"] * k, y0 + slot["height_mm"] * k
        box = (round(x0) + 2, round(y0) + 2, round(x1) - 2, round(y1) - 2)
        return list(im.crop(box).tobytes())

    page_photo = plan_of[str(page["photos"][0])]
    plan.book.crops = {plan.book.cover_photo: (0.0, 0.0), page_photo: (0.0, 1.0)}
    r4 = export(plan, work_copy)
    assert r4.mode == "update" and r4.warnings[0] == "update: 0 added, 0 removed"
    side = _yaml().load((r4.project_dir / "autobook.yaml").read_text(encoding="utf-8"))
    m = json.loads(work_copy.manifest.read_text())
    assert side["crops"] == {m["photos"][page_photo]["fid"]: [0.0, 1.0]}  # the cover is staged already cut
    one_side = cover_slot_pixels(r4.pdf)
    plan.book.crops = {plan.book.cover_photo: (1.0, 1.0)}
    other_side = cover_slot_pixels(export(plan, work_copy).pdf)
    assert len(one_side) == len(other_side)
    assert sum(abs(a - b) for a, b in zip(one_side, other_side)) / len(one_side) > 4  # another part of the photo



@requires_fotobuch
def test_pages_follow_the_book_rules_and_your_choices(work_copy):
    from autobook.export.fotobuch import TITLE_PAGE, _yaml

    plan = build_plan(work_copy, Brief(target_photos=30), profile="square-21")
    r = export(plan, work_copy, fresh=True)
    m = json.loads(work_copy.manifest.read_text())
    fid = lambda pid: m["photos"][pid]["fid"]  # noqa: E731

    def inner():
        return [[str(x) for x in p["photos"]] for p in load_state(r.project_dir)["layout"][1:]]

    pages = inner()
    assert pages[0] == [f"{GEN_GROUP}/{TITLE_PAGE}"]  # page 1: the title page
    openers = [n for n, ids in enumerate(pages, 1) if ids[0].startswith(f"{GEN_GROUP}/ab_div_")]
    assert len(openers) == len(plan.chapters) and all(n % 2 == 0 for n in openers)  # left, facing the photos
    side = _yaml().load((r.project_dir / "autobook.yaml").read_text(encoding="utf-8"))
    assert side["dividers"][f"{GEN_GROUP}/{TITLE_PAGE}"]["title"] == plan.book.title and "focus" in side

    # your own split of a chapter, a page to itself, a panorama
    a, b = plan.chapters[0], plan.chapters[1]
    first, rest = a.photos[0].id, [p.id for p in a.photos[1:]]
    a.pages = [[first], rest]
    alone = b.photos[len(b.photos) // 2]
    alone.layout = "page"
    pano = b.photos[0]
    pano.layout = "spread"
    r = export(plan, work_copy)
    assert r.mode == "update"
    pages = inner()
    assert [fid(first)] in pages and [fid(alone.id)] in pages
    assert pano.id not in json.loads(work_copy.manifest.read_text())["photos"]  # drawn by autobook, not Fotobuch
    k = pages.index([f"{GEN_GROUP}/ab_pano_{pano.id}_l.jpg"])
    assert pages[k + 1] == [f"{GEN_GROUP}/ab_pano_{pano.id}_r.jpg"] and (k + 1) % 2 == 0  # starts on a left page
    assert all(n % 2 == 0 for n, ids in enumerate(pages, 1) if ids[0].startswith(f"{GEN_GROUP}/ab_div_"))

    # an update with new photos keeps your split; many new ones in your split make more pages, not crowded ones
    cat = Catalog(work_copy.catalog)
    row = cat.photo(plan.chapters[2].alternatives[0])
    plan.chapters[2].photos.append(PlanPhoto(id=row["id"], path=row["path"], ts=row["taken"], width=row["width"],
                                             height=row["height"]))
    for alt in a.alternatives[:8]:
        row = cat.photo(alt)
        a.photos.append(PlanPhoto(id=row["id"], path=row["path"], ts=row["taken"], width=row["width"],
                                  height=row["height"]))
    a.photos.sort(key=lambda p: p.ts)
    r = export(plan, work_copy)
    most = load_state(r.project_dir)["config"]["book_layout_solver"]["photos_per_page_max"]
    assert [fid(first)] in inner() and all(len(ids) <= most for ids in inner())


def _layout_of(work):
    """Per page: the photo ids (generated pages by name) and their slots."""
    m = json.loads(work.manifest.read_text())
    plan_of = {v["fid"]: k for k, v in m["photos"].items()}
    return [([plan_of.get(str(x), str(x)) for x in p["photos"]], [dict(s) for s in p["slots"]])
            for p in load_state(Path(m["project_dir"]))["layout"]]


def _laid_out(plan, work):
    """What the browser app does after each layout: the plan remembers the pages."""
    pages = json.loads(work.manifest.read_text())["pages"]
    for c in plan.chapters:
        c.laid_out = pages[c.id]


def _stale(work):
    """Pages whose stored picture is not what the PDF shows now."""
    import io

    import pypdfium2 as pdfium

    from autobook.web.previews import PREVIEWS, render_pages

    pages, bad = render_pages(work), []
    doc = pdfium.PdfDocument(str(Path(json.loads(work.manifest.read_text())["project_dir"]) / "book.pdf"))
    try:
        assert len(pages) == len(doc)
        for i, p in enumerate(pages):
            page, b = doc[i], io.BytesIO()
            page.render(scale=900 * (2 if i == 0 else 1) / page.get_width()).to_pil().convert("RGB").save(
                b, "JPEG", quality=86)
            if b.getvalue() != (work.root / PREVIEWS / p["file"]).read_bytes():
                bad.append(i)
    finally:
        doc.close()
    return bad


@requires_fotobuch
@pytest.mark.fotobuch
def test_a_small_change_leaves_all_other_pages_alone_and_undo_brings_everything_back(work_copy):
    from autobook.web.previews import PREVIEWS, render_pages

    plan = build_plan(work_copy, Brief(target_photos=45, language="de"), profile="a4-landscape")
    second = plan.chapters[1]  # a full-page chapter photo: a generated image that can change on its own
    second.divider.style, second.divider.photo = "hero", next(
        a for a in second.alternatives if Catalog(work_copy.catalog).photo(a)["width"] < Catalog(
            work_copy.catalog).photo(a)["height"])
    export(plan, work_copy, fresh=True)
    _laid_out(plan, work_copy)
    start, untouched = _layout_of(work_copy), plan.model_copy(deep=True)
    assert len({p["file"] for p in render_pages(work_copy)}) == len(start)
    pictures = lambda: {f.name for f in (work_copy.root / PREVIEWS).iterdir()}  # noqa: E731

    ch = max(plan.chapters, key=lambda c: len(c.photos))
    page = max(ch.laid_out, key=len)
    here = next(i for i, (ids, _) in enumerate(start) if ids == page)
    changed = lambda: [i for i, (a, b) in enumerate(zip(start, _layout_of(work_copy))) if a != b]  # noqa: E731

    def small(p):
        q = p.find(page[0])[1]
        q.size, q.weight = "small", 0.5

    def swapped(p):
        c, old = p.find(page[1])
        row = Catalog(work_copy.catalog).photo(next(a for a in c.alternatives if p.find(a) is None))
        c.photos[c.photos.index(old)] = PlanPhoto(id=row["id"], path=row["path"], ts=row["taken"], placed=True,
                                                  width=row["width"], height=row["height"])
        c.laid_out = [[row["id"] if i == page[1] else i for i in pg] for pg in c.laid_out]

    def removed(p):
        c, old = p.find(page[-1])
        c.photos.remove(old)
        c.laid_out = [[i for i in pg if i != page[-1]] for pg in c.laid_out]

    def cut(p):
        p.book.crops[page[0]] = (0.0, 1.0)

    def coloured(p):
        p.book.page_colors[page[0]] = "sage"

    def titled(p):
        p.chapters[0].title = "Ganz anders"

    def opener_cut(p):
        p.book.crops[p.chapters[1].divider.photo] = (1.0, 1.0)

    for change, pages in ((small, [here]), (swapped, [here]), (removed, [here]), (cut, []), (coloured, []),
                          (titled, []), (opener_cut, [])):
        before = pictures()
        new = untouched.model_copy(deep=True)
        change(new)
        assert export(new, work_copy).mode == "update"
        assert len(_layout_of(work_copy)) == len(start) and set(changed()) <= set(pages), change.__name__
        assert not pages or changed() == pages or change is small, change.__name__
        assert _stale(work_copy) == []
        drawn = pictures() - before
        assert len(drawn) <= 1 and (drawn or change is small), (change.__name__, drawn)  # only the page concerned
        if change is swapped:
            assert len(_layout_of(work_copy)[here][0]) == len(page) and "placed" in new.model_dump_json()
        export(untouched, work_copy)  # Undo
        assert _layout_of(work_copy) == start and _stale(work_copy) == [], change.__name__

    # a whole page goes: made up for inside its chapter, the other chapters stay; Undo brings it back
    lone = min(ch.laid_out, key=len)
    new = untouched.model_copy(deep=True)
    c = next(c for c in new.chapters if c.id == ch.id)
    c.photos = [p for p in c.photos if p.id not in lone]
    c.laid_out = [pg for pg in c.laid_out if pg != lone]
    export(new, work_copy)
    after = json.loads(work_copy.manifest.read_text())["pages"]
    assert all(after[o.id] == o.laid_out for o in untouched.chapters if o.id != ch.id)
    assert _stale(work_copy) == []
    export(untouched, work_copy)
    assert _layout_of(work_copy) == start


def test_chapter_photo_cut_follows_the_focus(tmp_path):
    from PIL import Image

    from autobook.render.pages import hero_crop

    src = tmp_path / "wide.jpg"
    im = Image.new("RGB", (900, 300), (240, 240, 240))
    im.paste((220, 20, 20), (0, 0, 60, 300))  # a red strip at the left edge
    im.save(src, quality=95)
    for x, red in ((0.0, True), (1.0, False), (None, False)):
        out = hero_crop(src, tmp_path / f"out_{x}.jpg", (300, 300), None if x is None else (x, 0.5))
        with Image.open(out) as o:
            assert (o.getpixel((5, 150))[0] > 180 and o.getpixel((5, 150))[1] < 80) is red, x


def test_print_files_one_page_size_each(tmp_path):
    """epubli: "your PDF has pages of different sizes" when the cover comes with the inner pages."""
    from pypdf import PdfWriter

    from autobook.export.release import print_files

    w = PdfWriter()
    for size in ((1230, 630), (612, 612), (612, 612)):
        w.add_blank_page(*size)
    pdf = tmp_path / "book_final.pdf"
    with open(pdf, "wb") as f:
        w.write(f)
    out = tmp_path / "print"
    out.mkdir()
    (out / "old - Innenteil.pdf").write_bytes(b"x")  # from an earlier title: goes
    (out / "notes.txt").write_text("mine")  # not ours: stays
    files = print_files(pdf, out, title='Ferien: "Lac"', language="de", cover_jpg=True, dpi=72)
    assert [f.name for f in files] == ["Ferien Lac - Innenteil.pdf", "Ferien Lac - Umschlag.jpg",
                                       "Ferien Lac - Umschlag.pdf"]
    assert sorted(f.name for f in out.iterdir()) == sorted([*(f.name for f in files), "notes.txt"])
    inner, jpg, cover = files
    assert {float(p.mediabox.width) for p in PdfReader(str(inner)).pages} == {612}
    assert len(PdfReader(str(inner)).pages) == 2 and PdfReader(str(inner)).metadata.title == 'Ferien: "Lac"'
    assert float(PdfReader(str(cover)).pages[0].mediabox.width) == 1230
    with Image.open(jpg) as im:  # full size: the dpi gives the printer the size in mm
        assert im.size == (1230, 630) and round(im.info["dpi"][0]) == 72


def test_titles_get_their_darker_part_in_the_photo(tmp_path):
    """No transparency in the PDF: the shading under white titles is in the photo itself."""
    from autobook.render.pages import OPENER_SHADE

    src = tmp_path / "grey.jpg"
    Image.new("RGB", (400, 300), (200, 200, 200)).save(src, quality=100)
    row = lambda im, y: sum(im.getpixel((x, y))[0] for x in range(0, 400, 40)) / 10  # noqa: E731
    with Image.open(hero_crop(src, tmp_path / "opener.jpg", (400, 300), shading=OPENER_SHADE)) as im:
        assert abs(row(im, 2) - 200) < 3 and abs(row(im, 120) - 200) < 3  # untouched above 42 %
        assert abs(row(im, 299) - 200 * (1 - 170 / 255)) < 4  # darkest at the bottom edge
    with Image.open(hero_crop(src, tmp_path / "cover.jpg", (400, 300), shading=COVER_SCRIM, top=True)) as im:
        assert abs(row(im, 0) - 200 * (1 - 150 / 255)) < 4 and abs(row(im, 140) - 200) < 3


def test_a_print_file_over_the_limit_is_made_to_fit(tmp_path):
    from PIL import ImageFilter

    from autobook.export.shrink import TooLarge, fit

    pages = [Image.effect_noise((1200, 900), 60).convert("RGB").filter(ImageFilter.GaussianBlur(1.2))
             for _ in range(3)]
    pdf = tmp_path / "book.pdf"
    pages[0].save(pdf, save_all=True, append_images=pages[1:], quality=97, subsampling=0, resolution=300)
    size = pdf.stat().st_size
    assert fit(pdf, limit_mb=size * 2 / 1e6) is None and pdf.stat().st_size == size  # small enough: untouched
    quality = fit(pdf, limit_mb=size * 0.6 / 1e6)
    assert quality is not None and quality < 92 and pdf.stat().st_size <= size * 0.6
    reader = PdfReader(str(pdf))
    assert len(reader.pages) == 3
    for page in reader.pages:  # the same pixels, only encoded smaller
        img = next(iter(page.images))
        assert img.image.size == (1200, 900)
    with pytest.raises(TooLarge):
        fit(pdf, limit_mb=0.01)
    assert sorted(f.name for f in tmp_path.iterdir()) == ["book.pdf"]


@requires_fotobuch
@pytest.mark.fotobuch
def test_a_book_for_epubli(work_copy):
    """Inner pages and cover as files of their own, the cover at the size typed in from epubli's
    calculator (the photo running on into the wrap), and no transparency anywhere."""
    import pypdfium2 as pdfium

    from autobook.plan.models import CoverSize

    MM = 72 / 25.4
    plan = build_plan(work_copy, Brief(target_photos=30, language="de"), profile="a4-landscape")
    plan.save(work_copy.plan)
    export(plan, work_copy, fresh=True)
    # the same pages at another printer: no new layout
    plan.book.profile = "epubli-a4-quer"
    r = export(plan, work_copy)
    assert r.mode == "update" and json.loads(work_copy.manifest.read_text())["profile"] == "epubli-a4-quer"
    rep = release(work_copy)
    by = {c.id: c for c in rep.checks}
    assert not by["cover_size"].ok and not rep.ok  # the cover's size is only estimated so far
    assert by["transparency"].ok and by["file_size"].ok and by["pages"].values["min"] == 36
    inner, jpg, cover = rep.files
    assert inner.parent == work_copy.root / "print" and inner.name.endswith(" - Innenteil.pdf")
    sizes = {(round(float(p.mediabox.width) / MM, 1), round(float(p.mediabox.height) / MM, 1))
             for p in PdfReader(str(inner)).pages}
    assert sizes == {(303.0, 216.0)}  # one page size: A4 landscape and 3 mm bleed

    plan.book.cover_size = CoverSize(binding="hardcover", width_mm=640, height_mm=236, spine_mm=12, margin_mm=11)
    plan.save(work_copy.plan)
    assert export(plan, work_copy).mode == "update"
    rep = release(work_copy)
    assert rep.ok, rep.render()
    inner, jpg, cover = rep.files
    box = PdfReader(str(cover)).pages[0].mediabox
    assert (round(float(box.width) / MM, 1), round(float(box.height) / MM, 1)) == (640.0, 236.0)
    with Image.open(jpg) as im:
        assert abs(im.size[0] - 640 / 25.4 * 300) <= 1 and abs(im.size[1] - 236 / 25.4 * 300) <= 1
    # the front photo reaches the outer edge of the wrap: no flat paper-coloured strip there
    doc = pdfium.PdfDocument(str(cover))
    try:
        im = doc[0].render(scale=40 / 72).to_pil().convert("L")
    finally:
        doc.close()
    k = 40 / 25.4
    for column in (im.width - 1, round(632 * k)):  # the wrap's outer edge, then 3 mm inside the trim: photo
        inside = round(620 * k)
        same = [abs(im.getpixel((column, y)) - im.getpixel((inside, y))) for y in range(2, im.height - 2)]
        assert sum(same) / len(same) < 25 and max(im.getpixel((column, y)) for y in range(2, im.height - 2)) < 250
    assert not any(c.id == "transparency" and not c.ok for c in rep.checks)

    # another page size: laid out from scratch, the print folder follows
    plan.book.profile = "epubli-quadrat"
    r = export(plan, work_copy)
    assert r.mode == "fresh" and r.warnings[0].startswith("new format (epubli-a4-quer -> epubli-quadrat)")


def _cover_image(pdf, scale=1.0):
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(str(pdf))
    try:
        return doc[0].render(scale=scale).to_pil().convert("RGB")
    finally:
        doc.close()


@requires_fotobuch
@pytest.mark.fotobuch
def test_the_cover_takes_a_colour_or_the_photo_all_round(work_copy):
    from autobook.export.fotobuch import cover_spine
    from autobook.export.style import SWATCHES, rgb

    plan = build_plan(work_copy, Brief(target_photos=30, language="de"), profile="square-21")
    cat = Catalog(work_copy.catalog)
    plan.book.cover_photo = next(p.id for p in plan.all_photos() if cat.photo(p.id)["width"] > cat.photo(p.id)["height"])
    cat.close()
    r = export(plan, work_copy, fresh=True)
    near = lambda a, b: max(abs(x - y) for x, y in zip(a, b)) < 12  # noqa: E731
    white = _cover_image(r.pdf)
    w, h = white.size
    assert near(white.getpixel((4, 4)), (255, 255, 255))  # as before: a white back
    inner = _layout_of(work_copy)[1:]

    plan.book.cover_color = "anthracite"
    r = export(plan, work_copy)
    assert r.mode == "update" and _layout_of(work_copy)[1:] == inner and _stale(work_copy) == []
    im = _cover_image(r.pdf)
    for at in ((1, 1), (1, h - 2), (w // 4, h // 2), (round(w * 0.505), h // 2)):  # the bleed, the back, beside the spine
        assert near(im.getpixel(at), rgb(SWATCHES["anthracite"])), at

    plan.book.cover_wrap = True
    r = export(plan, work_copy)
    assert r.mode == "update" and _layout_of(work_copy)[1:] == inner and _stale(work_copy) == []
    data = load_state(r.project_dir)
    cfg, slot = data["config"]["book"]["cover"], dict(data["layout"][0]["slots"][0])
    assert cfg["mode"] == "spread-full" and slot["x_mm"] == 0
    total = cover_spine(cfg, r.pages)[2]
    assert abs(slot["width_mm"] - total) < 0.2  # the spine is as wide as the book is thick
    m = json.loads(work_copy.manifest.read_text())
    with Image.open(work_copy.staging / m["cover"]["fid"]) as staged:
        shape = (total + 2 * cfg["bleed_mm"]) / (cfg["height_mm"] + 2 * cfg["bleed_mm"])
        assert abs(staged.width / staged.height - shape) < 0.01
    im = _cover_image(r.pdf)
    back = [im.getpixel((x, h // 2)) for x in range(4, w // 2 - 20, 7)]
    assert len(set(back)) > 5 and not any(near(p, rgb(SWATCHES["anthracite"])) for p in back[:3])  # a photo now
    spine = round(w * (cfg["front_back_width_mm"] / 2 + cfg["bleed_mm"] + 1) / (total + 2 * cfg["bleed_mm"]))
    assert not near(im.getpixel((spine, 20)), rgb(SWATCHES["anthracite"]))

    plan.book.cover_spine = "colour"
    r = export(plan, work_copy)
    im = _cover_image(r.pdf)
    assert near(im.getpixel((spine, 20)), rgb(SWATCHES["anthracite"]))  # the strip
    assert not near(im.getpixel((spine + 30, h // 2)), rgb(SWATCHES["anthracite"]))
    rep = release(work_copy)
    assert next(c for c in rep.checks if c.id == "transparency").ok and rep.ok, rep.render()

    # back to the front only: exactly the cover from the start
    plan.book.cover_wrap, plan.book.cover_spine, plan.book.cover_color = False, "photo", "white"
    r = export(plan, work_copy)
    assert _cover_image(r.pdf).tobytes() == white.tobytes()


def test_a_photo_all_round_the_cover_is_darker_under_the_texts_and_keeps_faces_on_the_front(tmp_path):
    from autobook.render.pages import WRAP_FOOT, WRAP_SPINE, wrap_cover

    src = tmp_path / "grey.jpg"
    Image.new("RGB", (900, 450), (200, 200, 200)).save(src, quality=100)
    out = wrap_cover(src, tmp_path / "cover.jpg", (900, 450), (0.48, 0.52), 450.0)
    with Image.open(out) as im:
        grey = lambda x, y: im.getpixel((x, y))[0]  # noqa: E731
        assert abs(grey(200, 300) - 200) < 3  # untouched in the middle of the back
        assert grey(200, 0) < 100 and abs(grey(200, 449) - 200 * (1 - WRAP_FOOT[1])) < 4  # top and bottom
        assert abs(grey(450, 300) - 200 * (1 - WRAP_SPINE[0])) < 4  # the spine
        assert grey(450, 300) < grey(437 - 8, 300) < 200  # softly fading beside it
    with Image.open(wrap_cover(src, tmp_path / "strip.jpg", (900, 450), None, 450.0)) as im:
        assert abs(im.getpixel((450, 300))[0] - 200) < 3  # a spine with its own strip is not darkened
    wide = tmp_path / "wide.jpg"
    im = Image.new("RGB", (3000, 450), (240, 240, 240))
    im.paste((220, 20, 20), (1480, 100, 1520, 350))  # a face in the middle of a very wide photo
    im.save(wide, quality=95)
    with Image.open(wrap_cover(wide, tmp_path / "face.jpg", (900, 450), None, 450.0, None, (0.5, 0.5))) as im:
        red = [x for x in range(900) if im.getpixel((x, 200))[0] > 150 and im.getpixel((x, 200))[1] < 90]
        assert red and 600 < sum(red) / len(red) < 750  # in the middle of the front, the right half
