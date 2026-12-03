"""Which photos share a page and where the full pages go (export/paginate.py)."""

from __future__ import annotations

from autobook.export.fill import page_cost
from autobook.export.paginate import Book, ChapterPages, Page, balance, paginate

BOX = (8.0, 8.0, 281.0, 194.0)  # A4 landscape, narrow frame
LAND, PORT = 4 / 3, 3 / 4


def book(chapters, shapes, **kw) -> Book:
    ids = [i for ch in chapters for pg in ch.pages for i in pg]
    return Book(chapters=chapters, shape={i: (shapes.get(i, LAND), 1.0) for i in ids},
                time={i: float(n) for n, i in enumerate(ids)}, box=BOX, gap=4.0, max_per_page=6,
                title="zz/title", **kw)


def chapter(group, pages, **kw) -> ChapterPages:
    return ChapterPages(group=group, opener=f"zz/div_{group}", pages=pages, **kw)


def photo_pages(res, group=None):
    return [p.ids for p in res.pages if p.kind == "photos" and (group is None or p.chapter == group)]


def test_balancing_keeps_the_order_and_lowers_the_cost():
    # four portraits that can't fill a landscape page evenly next to two landscapes: moving across fits better
    ids = [f"a{i}" for i in range(6)]
    shapes = {i: PORT for i in ids[:4]}
    pages = [Page("photos", ids[:4], "a"), Page("photos", ids[4:], "a")]
    cost = lambda xs: page_cost([(shapes.get(i, LAND), 1.0) for i in xs], BOX, 4.0)  # noqa: E731
    before = sum(cost(p.ids) for p in pages)
    moves = balance(pages, cost, 6)
    assert moves >= 1 and sum(cost(p.ids) for p in pages) < before
    assert [i for p in pages for i in p.ids] == ids  # the order of the photos is unchanged
    assert all(1 <= len(p.ids) <= 6 for p in pages)


def test_balancing_stays_inside_a_chapter_and_leaves_your_own_split():
    pages = [Page("photos", ["a0", "a1", "a2", "a3", "a4"], "a"), Page("photos", ["b0"], "b"),
             Page("photos", ["c0", "c1", "c2", "c3", "c4", "c5"], "c", locked=True), Page("photos", ["c6"], "c")]
    cost = lambda xs: page_cost([(LAND, 1.0)] * len(xs), BOX, 4.0)  # noqa: E731
    balance(pages, cost, 6)
    assert pages[0].ids == ["a0", "a1", "a2", "a3", "a4"] and pages[1].ids == ["b0"]
    assert pages[2].ids == ["c0", "c1", "c2", "c3", "c4", "c5"]


def test_title_page_first_and_every_chapter_page_on_the_left():
    chs = [chapter("a", [["a0", "a1", "a2"], ["a3", "a4"], ["a5", "a6", "a7"]]),
           chapter("b", [["b0", "b1"], ["b2", "b3", "b4"]]),
           chapter("c", [["c0", "c1", "c2", "c3"]])]
    res = paginate(book(chs, {}))
    assert res.pages[0].kind == "title"
    for n, p in enumerate(res.pages, 1):
        if p.kind == "opener":
            assert n % 2 == 0, (n, p)
            assert res.pages[n].kind == "photos"  # facing the chapter's first photos
    assert [i for ids in photo_pages(res) for i in ids] == [i for ch in chs for pg in ch.pages for i in pg]
    assert not any(p.kind == "blank" for p in res.pages)


def test_page_step_by_splitting_or_merging_not_blank_pages():
    chs = [chapter("a", [["a0", "a1", "a2"], ["a3", "a4", "a5"], ["a6", "a7"]])]
    res = paginate(book(chs, {}, page_step=2))
    assert len(res.pages) % 2 == 0 and res.blanks == 0
    res = paginate(book(chs, {}, page_step=2, min_pages=24))
    assert res.blanks > 0 and (len(res.pages) + res.blanks) == 24  # too few photos: blank pages remain


def test_a_photo_with_a_page_to_itself():
    chs = [chapter("a", [["a0", "a1", "a2", "a3", "a4"]])]
    res = paginate(book(chs, {}, own_page=frozenset({"a2"})))
    pages = photo_pages(res)
    assert ["a2"] in pages
    assert [i for ids in pages for i in ids] == ["a0", "a1", "a2", "a3", "a4"]


def test_your_own_split_is_kept():
    chs = [chapter("a", [["a0"], ["a1", "a2", "a3", "a4", "a5"]], custom=True)]
    res = paginate(book(chs, {}, page_step=2))  # title, chapter page and two photo pages: nothing to fix
    assert photo_pages(res, "a") == [["a0"], ["a1", "a2", "a3", "a4", "a5"]]  # balancing would move a1


def test_a_panorama_starts_on_a_left_page_after_the_photos_before_it():
    chs = [chapter("a", [["a0", "a1", "a2"], ["a3", "a4", "a5"], ["a6", "a7"]],
                   spreads=[(2.5, "zz/pano_l", "zz/pano_r")])]
    b = book(chs, {})
    res = paginate(b)
    kinds = [p.kind for p in res.pages]
    k = kinds.index("spread_l")
    assert kinds[k + 1] == "spread_r" and (k + 1) % 2 == 0  # page number k + 1 is even: a left page
    before = [i for p in res.pages[:k] if p.kind == "photos" for i in p.ids]
    assert all(b.time[i] <= 2.5 for i in before)


def test_a_thin_book_spreads_its_photos_before_blank_pages():
    chs = [chapter("a", [["a0", "a1", "a2", "a3"], ["a4", "a5", "a6", "a7"], ["a8", "a9", "a10", "a11"]])]
    res = paginate(book(chs, {}, page_step=2, min_pages=10))
    assert len(res.pages) == 10 and res.blanks == 0  # title, chapter page and 8 photo pages
    assert [i for ids in photo_pages(res) for i in ids] == [f"a{i}" for i in range(12)]


def test_pages_that_did_not_change_stay_as_they_are():
    # these pages would be balanced (see the first test); as pages of the last layout they stay
    ids = [f"a{i}" for i in range(12)]
    pages = [ids[:4], ids[4:6], ids[6:9], ids[9:]]
    shapes = {i: PORT for i in ids[:4]}
    ch = chapter("a", pages, settled=[True] * 4)
    assert photo_pages(paginate(book([ch], shapes))) == pages
    assert photo_pages(paginate(book([chapter("a", pages)], shapes))) != pages
    # one page lost a photo: its neighbours still stay
    fewer = [ids[:3], *pages[1:]]
    assert photo_pages(paginate(book([chapter("a", fewer, settled=[False, True, True, True])], shapes))) == fewer


def test_a_page_that_goes_is_made_up_for_inside_its_chapter():
    a = [["a0", "a1", "a2"], ["a3", "a4", "a5"], ["a6", "a7"]]
    b = [["b0", "b1"], ["b2", "b3", "b4"], ["b5", "b6", "b7"]]
    full = paginate(book([chapter("a", a), chapter("b", b)], {}, page_step=2))
    a2, b2 = photo_pages(full, "a"), photo_pages(full, "b")
    res = paginate(book([chapter("a", a2[:-1], settled=[True] * (len(a2) - 1)),
                         chapter("b", b2, settled=[True] * len(b2))], {}, page_step=2))
    assert photo_pages(res, "b") == b2  # the other chapter is exactly as before
    assert all(n % 2 == 0 for n, p in enumerate(res.pages, 1) if p.kind == "opener")
    assert not any(p.kind == "blank" for p in res.pages)
    # the same in a book that has just the printer's minimum of pages
    n = len(full.pages)
    res = paginate(book([chapter("a", a2[:-1], settled=[True] * (len(a2) - 1)),
                         chapter("b", b2, settled=[True] * len(b2))], {}, page_step=2, min_pages=n))
    assert len(res.pages) == n and photo_pages(res, "b") == b2 and len(photo_pages(res, "a")) == len(a2)


def test_photos_placed_by_hand_keep_their_pages():
    ids = [f"a{i}" for i in range(6)]
    pages = [ids[:4], ids[4:]]
    shapes = {i: PORT for i in ids[:4]}
    res = paginate(book([chapter("a", pages)], shapes, placed=frozenset({"a1", "a5"})))
    assert photo_pages(res) == pages
