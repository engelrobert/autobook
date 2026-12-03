"""Even pages: every photo page fills the same frame box exactly.

Fotobuch never crops, so a page whose photos don't match the page shape keeps
white strips of random width. Here each page is arranged anew as nested rows
and columns of its own photos that fill the box exactly; the photos are trimmed
a little to make that work (the template draws them with fit: cover). Photos may
swap places within their page when that fits better. A page that would need
more than MAX_TRIM keeps its photos whole and gets even space on two opposite
sides instead.

A photo made smaller or bigger by hand: the page stays full, and another photo takes the space
(or gives it). That may trim photos up to SIZE_TRIM, on this page only, when MAX_TRIM is not enough.

Fotobuch re-solves automatic pages whose slots changed, so refitted pages are
stored as Manual pages.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
from functools import cache, lru_cache

MAX_TRIM = 0.15  # share of a photo that may be cut off to fill the page (user's choice, 2026-10-31)
TRIM_WEIGHT = 1.0
SIZE_WEIGHT = 0.2  # like Fotobuch's page solver: coverage 1.0, size 0.2
MAX_SIZE_RATIO = 6.0  # biggest / smallest photo on a page (after area weights) before it costs extra
RATIO_PENALTY = 1.0  # per ln unit above MAX_SIZE_RATIO
EMPTY_WEIGHT = 20.0  # even borders come first: an unfilled share of the box costs much more than trimming
ORDER_WEIGHT = 0.02  # keep the photos' own order unless another one is clearly better
FULL_SEARCH_MAX = 8  # photos per page searched in every arrangement; more: rows or columns only
PERMUTE_MAX = 6  # photos per page that may swap places
FULL_PAGE_TRIM = 0.35  # a photo alone on its page may lose this much to reach the paper edge
SIZE_TRIM = 0.25  # trim limit on a page with a photo made smaller or bigger by hand (user's choice, 2026-12-03)
SIZE_TARGET = {"small": 0.55, "big": 1.7}  # the photo's area compared with the page without the wish
SIZE_STEPS = {"small": (1.0, 0.9, 0.85, 0.8, 0.75, 0.7, 0.62, 0.5),  # area shares tried
              "big": (1.0, 1.1, 1.15, 1.2, 1.25, 1.35, 1.5, 1.8)}
SIZE_WISH = 2.0  # getting the size you asked for comes before trimming less (within the limit)
SIZE_JUMP = 2.0  # the other photos should not grow or shrink by more than this
SIZE_SEEN = {"small": 0.78, "big": 1.25}  # a clear change of size: reached with less trimming, no more is used
SIZE_WORTH = {"small": 0.9, "big": 1.1}  # less than this is not worth trimming more: the page stays as it is
SIZE_KEEP = 300  # arrangements whose area shares are varied
SIZE_LEAST = 0.03  # no photo gets less than this share of the box without extra cost
NEAR_SIZE = 0.15  # after a swap: a photo's change of size compared with its distance from its place
FIT_VERSION = 1  # part of the key of stored arrangements: raise it when the rules above change

Box = tuple[float, float, float, float]  # x, y, w, h in mm


@cache
def _trees(n: int, horiz: bool, depth: int) -> tuple:
    """All ordered arrangements of n photos: a leaf is a photo index, a node is
    (horiz, children). horiz = children side by side; nested nodes alternate."""
    return tuple(_build(0, n, horiz, depth))


def _build(i: int, j: int, horiz: bool, depth: int):
    if j - i == 1:
        yield i
        return
    if depth == 0:
        return
    n = j - i
    for mask in range(1, 1 << (n - 1)):  # every way to cut i..j into consecutive runs
        cuts = [i] + [i + k + 1 for k in range(n - 1) if mask >> k & 1] + [j]
        parts = [list(_build(a, b, not horiz, depth - 1)) for a, b in zip(cuts, cuts[1:])]
        if all(parts):
            yield from ((horiz, kids) for kids in itertools.product(*parts))


def _affine(tree, aspects, gap):
    """Width of the arranged photos as a function of their height: w = a*h + b."""
    if isinstance(tree, int):
        return aspects[tree], 0.0
    horiz, kids = tree
    ab = [_affine(k, aspects, gap) for k in kids]
    if horiz:
        return sum(a for a, _ in ab), sum(b for _, b in ab) + gap * (len(kids) - 1)
    inv = sum(1 / a for a, _ in ab)
    return 1 / inv, (sum(b / a for a, b in ab) - gap * (len(kids) - 1)) / inv


def _place(tree, aspects, gap, x, y, w, h, out):
    if isinstance(tree, int):
        out[tree] = (x, y, w, h)
        return
    horiz, kids = tree
    ab = [_affine(k, aspects, gap) for k in kids]
    if horiz:
        sizes = [a * h + b for a, b in ab]
        room = w - gap * (len(kids) - 1)
    else:
        sizes = [(w - b) / a for a, b in ab]
        room = h - gap * (len(kids) - 1)
    k = room / sum(sizes)  # 1.0 when the box fits the arrangement; spreads rounding otherwise
    for kid, size in zip(kids, sizes):
        size *= k
        if horiz:
            _place(kid, aspects, gap, x, y, size, h, out)
            x += size + gap
        else:
            _place(kid, aspects, gap, x, y, w, size, out)
            y += size + gap


def _width(tree, aspects, s, gap, h) -> float:
    a, b = _affine(tree, [r * s for r in aspects], gap)
    return a * h + b


def trim(s: float) -> float:
    return 1 - min(s, 1 / s)


@lru_cache(maxsize=4096)
def _candidates(aspects: tuple[float, ...], w: float, h: float, gap: float, max_trim: float) -> list:
    """(tree, shape factor for every photo, fills the box) for every arrangement.
    One factor s for all photos: the width at height h only grows with s, so a tree
    can fill the box within the trim limit exactly when w lies between its widths
    at the two limits; bisection then finds s."""
    n = len(aspects)
    depth = 99 if n <= FULL_SEARCH_MAX else 2
    lo_s, hi_s = 1 - max_trim, 1 / (1 - max_trim)
    out = []
    for tree in _trees(n, True, depth) + (_trees(n, False, depth) if n > 1 else ()):
        if _width(tree, aspects, hi_s, gap, h) < w:
            out.append((tree, hi_s, False))
        elif _width(tree, aspects, lo_s, gap, h) > w:
            out.append((tree, lo_s, False))
        else:
            lo, hi = lo_s, hi_s
            for _ in range(40):
                mid = math.sqrt(lo * hi)
                lo, hi = (mid, hi) if _width(tree, aspects, mid, gap, h) < w else (lo, mid)
            out.append((tree, math.sqrt(lo * hi), True))
    return out


def _orders(photos: list[tuple[float, float]]) -> list[tuple[int, ...]]:
    """The photos' own order first, then every other order that looks different."""
    n = len(photos)
    if not 1 < n <= PERMUTE_MAX:
        return [tuple(range(n))]
    seen, out = set(), []
    for perm in itertools.permutations(range(n)):
        key = tuple((round(photos[i][0], 2), photos[i][1]) for i in perm)
        if key not in seen:
            seen.add(key)
            out.append(perm)
    return out


def fill_page(photos: list[tuple[float, float]], box: Box, gap: float, max_trim: float = MAX_TRIM,
              permute: bool = True, wish: list[str | None] | None = None,
              rank: list[float] | None = None) -> tuple[list[Box], float]:
    """photos: (aspect w/h, area weight) in page order. Returns one rect per photo
    (in that order) and the largest trim used. permute: photos may swap places.
    wish: "small" or "big" for photos sized by hand; rank: how good the photos are."""
    if not photos:
        return [], 0.0
    if wish and any(w in SIZE_TARGET for w in wish) and len(photos) > 1:
        sized = _sized(_key(photos), tuple(box), gap, max_trim, permute, wish, rank or [0.0] * len(photos))
        if sized:
            return sized
    _, rects, cut = _solve(_key(photos), tuple(box), gap, max_trim, permute)
    return list(rects), cut


def page_cost(photos: list[tuple[float, float]], box: Box, gap: float,
              max_trim: float = MAX_TRIM, permute: bool = False) -> float:
    """How well these photos fill one page (lower is better; same measure as fill_page).
    The default keeps their order, which is much faster: for trying many page splits."""
    return _solve(_key(photos), tuple(box), gap, max_trim, permute)[0] if photos else 0.0


def _key(photos) -> tuple:
    return tuple((round(a, 3), round(float(wt), 3)) for a, wt in photos)


@lru_cache(maxsize=65536)
def _solve(photos: tuple, box: Box, gap: float, max_trim: float, permute: bool) -> tuple:
    n = len(photos)
    x, y, w, h = box
    best = None
    for order in (_orders(photos) if permute else [tuple(range(n))]):
        aspects = tuple(round(photos[i][0], 3) for i in order)
        for tree, s, filled in _candidates(aspects, round(w, 2), round(h, 2), gap, max_trim):
            rects = _fit(tree, [a * s for a in aspects], gap, box)
            if rects is None:
                continue
            logs = [math.log(rw * rh / photos[i][1]) for (_, _, rw, rh), i in zip(rects, order)]
            mean = sum(logs) / n
            spread = math.sqrt(sum((v - mean) ** 2 for v in logs) / n)
            used = 1.0 if filled else (max(r[0] + r[2] for r in rects) - min(r[0] for r in rects)) * \
                (max(r[1] + r[3] for r in rects) - min(r[1] for r in rects)) / (w * h)
            cost = (TRIM_WEIGHT * trim(s) + SIZE_WEIGHT * spread + EMPTY_WEIGHT * (1 - used)
                    + RATIO_PENALTY * max(0.0, max(logs) - min(logs) - math.log(MAX_SIZE_RATIO))
                    + (ORDER_WEIGHT if order != tuple(range(n)) else 0.0))
            if best is None or cost < best[0]:
                out = [None] * n
                for r, i in zip(rects, order):
                    out[i] = r
                best = (cost, tuple(out), trim(s))
    if best is None:  # boxes too small for the gaps; cannot happen on real pages
        raise ValueError(f"cannot fit {n} photos into {box}")
    return best


def _leaves(tree) -> list[int]:
    return [tree] if isinstance(tree, int) else [i for kid in tree[1] for i in _leaves(kid)]


def _slice(tree, areas, gap, x, y, w, h, out) -> None:
    """Fill the box exactly with the arrangement, giving every photo its share of the area."""
    if isinstance(tree, int):
        out[tree] = (x, y, w, h)
        return
    horiz, kids = tree
    shares = [sum(areas[i] for i in _leaves(kid)) for kid in kids]
    room = (w if horiz else h) - gap * (len(kids) - 1)
    for kid, share in zip(kids, shares):
        size = room * share / sum(shares)
        if horiz:
            _slice(kid, areas, gap, x, y, size, h, out)
            x += size + gap
        else:
            _slice(kid, areas, gap, x, y, w, size, out)
            y += size + gap


def _cut(aspect: float, rect: Box) -> float:
    return trim(rect[2] / rect[3] / aspect) if rect[2] > 0 and rect[3] > 0 else 1.0


def _sized(photos: tuple, box: Box, gap: float, max_trim: float, permute: bool, wish: list[str | None],
           rank: list[float]) -> tuple[list[Box], float] | None:
    """The page with photos made smaller or bigger by hand: full as always, the space goes to (or
    comes from) another photo. None when the page cannot be filled that way, or would look the same."""
    n = len(photos)
    x, y, w, h = box
    plain = tuple((a, 1.0 if wish[i] else wt) for i, (a, wt) in enumerate(photos))
    before = [r[2] * r[3] for r in _solve(plain, box, gap, max_trim, permute)[1]]  # the page without the wish
    mine = [i for i in range(n) if wish[i] in SIZE_TARGET]
    others = [i for i in range(n) if i not in mine]
    goal = {i: before[i] * SIZE_TARGET[wish[i]] for i in mine}
    marked = [(a, (wt, wish[i])) for i, (a, wt) in enumerate(photos)]
    best_rank = max(map(abs, rank), default=0.0) or 1.0

    def miss(rects) -> float:  # how far the sized photos are from the size you asked for
        return SIZE_WISH * sum(abs(math.log(rects[i][2] * rects[i][3] / goal[i])) for i in mine)

    for limit in (max_trim, max(max_trim, SIZE_TRIM)):
        starts = []
        for order in (_orders(marked) if permute else [tuple(range(n))]):
            aspects = tuple(round(photos[i][0], 3) for i in order)
            for tree, s, filled in _candidates(aspects, round(w, 2), round(h, 2), gap, limit):
                rects = _fit(tree, [a * s for a in aspects], gap, box) if filled else None
                if rects is None:
                    continue
                here = [None] * n
                for r, i in zip(rects, order):
                    here[i] = r
                starts.append((miss(here) + 0.8 * trim(s), order, tree, here))
        starts.sort(key=lambda c: c[0])
        best = None
        for _, order, tree, start in starts[:SIZE_KEEP]:
            base = [r[2] * r[3] for r in start]
            turned = _relabel(tree, order)
            for step in range(len(SIZE_STEPS["small"])):
                areas = list(base)
                for i in mine:
                    areas[i] *= SIZE_STEPS[wish[i]][step]
                left = sum(base) - sum(areas)  # what the others get (or give, when it is negative)
                for partner in [None, *others] if step and others else [None]:
                    shares = list(areas)
                    if partner is None:
                        k = 1 + left / sum(base[i] for i in others) if others else 1.0
                        for i in others:
                            shares[i] *= k
                    else:
                        shares[partner] += left
                    if min(shares) <= 0:
                        continue
                    rects = [None] * n
                    _slice(turned, shares, gap, x, y, w, h, rects)
                    cut = max(_cut(photos[i][0], rects[i]) for i in range(n))
                    if cut > limit + 1e-6:
                        continue
                    grown = [rects[i][2] * rects[i][3] / before[i] for i in range(n)]
                    most = max(others, key=lambda i: abs(math.log(grown[i])), default=None)
                    cost = (miss(rects) + 0.8 * cut + (ORDER_WEIGHT if order != tuple(range(n)) else 0.0)
                            + sum(0.08 * abs(math.log(grown[i])) + 0.5 * max(0.0, abs(math.log(grown[i])) - math.log(SIZE_JUMP))
                                  for i in others)
                            + max(0.0, SIZE_LEAST - min(r[2] * r[3] for r in rects) / (w * h)) * 20)
                    if most is not None and grown[most] > 1:  # the better photo is the one that grows
                        cost -= 0.05 * rank[most] / best_rank
                    if best is None or cost < best[0]:
                        best = (cost, rects, cut, grown)
        if best and all(_reached(wish[i], best[3][i], SIZE_SEEN) for i in mine):
            return list(best[1]), best[2]
    if best and any(_reached(wish[i], best[3][i], SIZE_WORTH) for i in mine):
        return list(best[1]), best[2]
    return None


def _reached(wish: str, ratio: float, least: dict[str, float]) -> bool:
    return ratio <= least["small"] if wish == "small" else ratio >= least["big"]


def _relabel(tree, order):
    """The arrangement with the photos' own numbers instead of their places in this order."""
    return order[tree] if isinstance(tree, int) else (tree[0], tuple(_relabel(kid, order) for kid in tree[1]))


def _fit(tree, aspects, gap, box: Box) -> list[Box] | None:
    """Arrange at the given shapes, as large as fits into box, centred."""
    x, y, w, h = box
    a, b = _affine(tree, aspects, gap)
    tw, th = a * h + b, h
    if tw > w + 1e-6:  # too wide: full width, less height
        tw, th = w, (w - b) / a
    if tw <= 0 or th <= 0:
        return None
    out: list = [None] * len(aspects)
    _place(tree, aspects, gap, x + (w - tw) / 2, y + (h - th) / 2, tw, th, out)
    if any(r[2] <= 0 or r[3] <= 0 for r in out):
        return None
    return out


def page_box(cfg, frame_mm: float) -> Box:
    """The area photos fill, in slot coordinates (relative to the trim corner plus
    Fotobuch's margin). No frame: the whole page including the bleed."""
    w, h, b = float(cfg["page_width_mm"]), float(cfg["page_height_mm"]), float(cfg["bleed_mm"])
    m = float(cfg.get("margin_mm", 0.0))
    if frame_mm <= 0:
        return (-b - m, -b - m, w + 2 * b, h + 2 * b)
    return (frame_mm - m, frame_mm - m, w - 2 * frame_mm, h - 2 * frame_mm)


def _photo_pages(data):
    """Index and page of every page with real photos (not the cover, not generated pages)."""
    from autobook.export.fotobuch import GEN_GROUP

    cover = data["config"]["book"].get("cover", {})
    start = 1 if cover and cover.get("active") else 0
    for i, page in enumerate(data["layout"]):
        ids = [str(x) for x in page.get("photos", [])]
        if i >= start and ids and not all(x.startswith(GEN_GROUP + "/") for x in ids):
            yield i, page


def refit_layout(data, frame_mm: float, max_trim: float = MAX_TRIM, full_page: frozenset[str] = frozenset(),
                 placed: frozenset[str] = frozenset(), fits: dict[str, list[Box]] | None = None,
                 wishes: dict[str, str] | None = None, rank: dict[str, float] | None = None) -> tuple[int, dict[str, list[Box]]]:
    """Lay out every photo page anew into the frame box (as Manual pages, so Fotobuch keeps them).
    Returns how many pages could not be filled evenly, and the arrangements by what they depend on
    (give them back as `fits` next time: a page that is the same is not worked out again).
    full_page: photos with a page to themselves; they run to the paper edge when that trims at most
    FULL_PAGE_TRIM, otherwise they are shown whole in the frame.
    placed: photos put at their place by hand; their pages keep the spaces they have (page["slots"])
    as long as that trims no photo more than max_trim, and else stay as close to them as possible.
    wishes: photos sized by hand ("small" | "big"); rank: how good the photos are (the best one
    grows first when another one is made smaller)."""
    cfg = data["config"]["book"]
    box, gap, edge = page_box(cfg, frame_mm), float(cfg["gap_mm"]), page_box(cfg, 0)
    files = {str(f["id"]): f for g in data["photos"] for f in g["files"]}
    uneven, used = 0, {}
    for _, page in _photo_pages(data):
        ids = [str(x) for x in page["photos"]]
        photos = [(files[x]["width_px"] / files[x]["height_px"], float(files[x].get("area_weight", 1.0)))
                  for x in ids]
        alone = len(ids) == 1 and ids[0] in full_page
        fixed = bool(placed.intersection(ids))
        wish = [(wishes or {}).get(x) for x in ids]
        ranks = [(rank or {}).get(x, 0.0) for x in ids] if any(wish) else []
        key = _fit_key(photos, box, gap, max_trim, alone, fixed, wish if any(wish) else [], ranks,
                       ids if fixed else [])
        rects = (fits or {}).get(key)
        if rects is None and fixed and not any(wish):
            rects = _same_spaces(page.get("slots") or [], photos, box, max_trim) \
                or _near_spaces(page.get("slots") or [], photos, box, gap, max_trim)
        if rects is None:
            if alone:
                rects, _ = fill_page(photos, edge, gap, FULL_PAGE_TRIM)
                if abs(rects[0][2] - edge[2]) > 0.05 or abs(rects[0][3] - edge[3]) > 0.05:
                    rects = None  # does not reach the paper edge
            if rects is None:
                rects, _ = fill_page(photos, box, gap, max_trim, not fixed, wish, ranks)
            rects = [[round(v, 2) for v in r] for r in rects]
        used[key] = rects
        x0, y0 = min(r[0] for r in rects), min(r[1] for r in rects)
        x1, y1 = max(r[0] + r[2] for r in rects), max(r[1] + r[3] for r in rects)
        if x1 - x0 < box[2] - 0.05 or y1 - y0 < box[3] - 0.05:
            uneven += 1
        slots = [{"x_mm": rx, "y_mm": ry, "width_mm": rw, "height_mm": rh} for rx, ry, rw, rh in rects]
        if [dict(s) for s in page.get("slots") or []] != slots:
            page["slots"] = slots
        page["mode"] = "manual"
    return uneven, used


def _same_spaces(slots, photos, box: Box, max_trim: float) -> list[list[float]] | None:
    """The page's spaces as they are, when they fill the box and suit these photos."""
    if len(slots) != len(photos):
        return None
    rects = _rects(slots)
    fills = all(abs(a - b) < 0.05 for a, b in (
        (min(r[0] for r in rects), box[0]), (min(r[1] for r in rects), box[1]),
        (max(r[0] + r[2] for r in rects), box[0] + box[2]), (max(r[1] + r[3] for r in rects), box[1] + box[3])))
    return rects if fills and all(_cut(a, r) <= max_trim + 1e-3 for (a, _), r in zip(photos, rects)) else None


def _rects(slots) -> list[list[float]]:
    return [[float(s[k]) for k in ("x_mm", "y_mm", "width_mm", "height_mm")] for s in slots]


def _near_spaces(slots, photos, box: Box, gap: float, max_trim: float) -> list[Box] | None:
    """The full page whose photos are closest to these spaces (photo k to space k): after a swap
    everything else stays about where it was, also when the two photos have different shapes."""
    if len(slots) != len(photos) or len(photos) > PERMUTE_MAX:
        return None
    n = len(photos)
    x, y, w, h = box
    want = [((r[0] + r[2] / 2) / w, (r[1] + r[3] / 2) / h, math.log(r[2] * r[3])) for r in _rects(slots)]
    best = None
    for order in _orders([(a, 1.0) for a, _ in photos]):  # every order of shapes that looks different …
        aspects = tuple(round(photos[i][0], 3) for i in order)
        for tree, s, filled in _candidates(aspects, round(w, 2), round(h, 2), gap, max_trim):
            rects = _fit(tree, [a * s for a in aspects], gap, box) if filled else None
            if rects is None:
                continue
            far = [[math.hypot((rx + rw / 2) / w - cx, (ry + rh / 2) / h - cy)
                    + NEAR_SIZE * abs(math.log(rw * rh) - size) for cx, cy, size in want] for rx, ry, rw, rh in rects]
            who = _nearest(list(order), far, [round(a, 2) for a, _ in photos])  # … and who of the alike goes where
            cost = TRIM_WEIGHT * trim(s) + sum(far[k][i] for k, i in enumerate(who)) / n
            if best is None or cost < best[0]:
                out = [None] * n
                for r, i in zip(rects, who):
                    out[i] = r
                best = (cost, out)
    return best[1] if best else None


def _nearest(who: list[int], far: list[list[float]], shape: list[float]) -> list[int]:
    """Let photos of the same shape change places as long as that brings them closer to their own places."""
    better = True
    while better:
        better = False
        for a, b in itertools.combinations(range(len(who)), 2):
            if shape[who[a]] == shape[who[b]] and \
                    far[a][who[b]] + far[b][who[a]] < far[a][who[a]] + far[b][who[b]] - 1e-9:
                who[a], who[b] = who[b], who[a]
                better = True
    return who


def _fit_key(photos, box: Box, gap: float, max_trim: float, alone: bool, fixed: bool, *more) -> str:
    what = [FIT_VERSION, _key(photos), box, gap, max_trim, alone, fixed, *more]
    return hashlib.sha1(json.dumps(what).encode()).hexdigest()[:20]
