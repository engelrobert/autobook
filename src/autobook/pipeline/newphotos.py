"""New photos for a book that is already made.

`look` reads what came into the photo folder since the last time, or lies in another folder. Everything the book
has stays as it is: photos keep their ids and events, so chapters and wishes go on meaning the same ones. What
was found waits until the person has decided. `suggest` says which chapter each photo would go to and ticks a
selection; `place` gives the plan with the chosen ones (not saved here: the page saves it as a normal change, with
Undo); `forget` lets all that wait go again.
"""

from __future__ import annotations

import logging
import os
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path

from autobook.brief.models import Brief
from autobook.catalog import Catalog
from autobook.cluster.chapters import make_chapters, resolve_mode
from autobook.cluster.events import describe_events, extend_events
from autobook.cluster.folders import chapter_folder, clean_label, dominant_label
from autobook.cluster.places import name_events
from autobook.discover.metadata import PhotoMeta
from autobook.discover.walk import long_path
from autobook.discover.walk import scan as walk
from autobook.export.profile import load_profile
from autobook.files import read_json
from autobook.i18n import format_range
from autobook.jobs import unstoppable
from autobook.pipeline.relocate import follow_paths, there
from autobook.pipeline.scan import analyse_photos, read_photos, saving, settle, summary_again
from autobook.pipeline.select import (
    _plan_photo,
    favourites_mode,
    hero_fits,
    judge,
    mark,
    merge_similar,
    theme_of,
)
from autobook.plan.models import BookPlan, Chapter, Divider, Rejected
from autobook.select.selector import pick, weights_for
from autobook.settings import Work

log = logging.getLogger("autobook.newphotos")

ARRIVED = "arrived"  # catalog key: {photo id: when it was found}, of all photos added later
FEW = 12  # so few new moments are all suggested; of more, as large a share as the book shows of its other photos
OWN_CHAPTER = 8  # new photos of a time without a chapter that are worth one (the same as in a new selection)
TITLE_LENGTH = 120


def _noop(*_):
    pass


# ── finding them ─────────────────────────────────────────────────────────────
def look(work: Work, folders: list[Path], *, exclude: Iterable[Path] = (), progress: Callable = _noop,
         workers: int | None = None) -> dict:
    """Photos in these folders the book does not know yet. {found: how many are new, moved: how many known ones
    have another name or folder now, errors: [(path, why)]}. Nothing of it counts before the end, so a look that
    was stopped leaves the book as it was; what it had read is not read again."""
    folders = [Path(f).resolve() for f in folders]
    cat = Catalog(work.catalog)
    try:
        ids, moved, errors = _look(cat, work, folders, list(exclude), progress, workers)
    finally:
        cat.close()
    if moved:
        follow_paths(work)
    if ids:
        summary_again(work)
        if not (read_json(work.root / "questions_meta.json") or {}).get("ai"):
            work.questions.unlink(missing_ok=True)  # they name numbers and days: made again when they are needed
    log.info("%s: %d new photos, %d moved, %d not readable, in %s", work.root.name, len(ids), moved, len(errors),
             ", ".join(map(str, folders)))
    return {"found": len(ids), "moved": moved, "errors": errors}


def _look(cat: Catalog, work: Work, folders: list[Path], exclude: list[Path], progress: Callable,
          workers: int | None) -> tuple[list[str], int, list]:
    found = walk(folders, exclude=[work.root, *exclude])
    errors = [(str(p), why) for p, why in found.skipped]
    rows = {r["id"]: r for r in cat.photos(active_only=False)}
    here = {r["path"]: r for r in rows.values() if r["active"]}

    def unchanged(f: Path) -> bool:
        try:
            st = os.stat(long_path(f))
        except OSError:
            return False
        r = here.get(str(f))
        return r is not None and (r["size"], r["mtime"]) == (st.st_size, st.st_mtime)

    files = [f for f in found.files if not unchanged(f)]
    new: dict[str, PhotoMeta] = {}
    moved: set[str] = set()
    with saving(cat) as saved:
        for i, res in enumerate(read_photos(cat, files, workers), 1):
            if isinstance(res, tuple):
                errors.append(res)
            elif res.id in rows and rows[res.id]["active"]:  # known: a copy, or it has another name or folder now
                if res.id not in moved and (res.path == rows[res.id]["path"] or not there(rows[res.id]["path"])):
                    cat.move_photo(res.id, res.path, res.mtime)
                    if res.path != rows[res.id]["path"]:
                        moved.add(res.id)
            elif _same_photo(here.get(res.path), res):  # edited, or a program wrote something into the file
                cat.file_changed(here[res.path]["id"], res.size, res.mtime)
            elif res.id not in new:
                new[res.id] = res
                cat.upsert_photo(res, active=False)
            saved(i)
            progress("metadata", i, len(files))
    failed = analyse_photos(cat, work, list(new.values()), progress, workers)
    errors += failed
    bad = {path for path, _ in failed}
    ids = [m.id for m in new.values() if m.path not in bad]

    others = [e for e in cat.kv_get("scan_errors", []) if not any(_inside(e[0], f) for f in folders)]
    errors = [e for e in errors if not e[1].startswith("duplicate of")]
    with unstoppable(progress):
        if ids or moved:
            roots = cat.kv_get("roots", [])
            if ids:
                roots += [str(f) for f in folders if not any(_inside(f, r) for r in roots)]
            cat.set_active(ids, True)
            photos = [p for p in cat.joined() if p.get("phash")]
            _settle(cat, photos, set(ids), roots, [*others, *errors])
            cat.kv_set(ARRIVED, {**cat.kv_get(ARRIVED, {}),
                                 **dict.fromkeys(ids, datetime.now().isoformat(timespec="seconds"))})
        else:
            cat.kv_set("scan_errors", [*others, *errors])
        cat.commit()  # all of it at once
    return ids, len(moved), errors


def _same_photo(known, res: PhotoMeta) -> bool:
    """A file under a known name is the photo it was, unless it was taken at another time."""
    return known is not None and (known["taken"] == res.taken or known["ts_source"] == res.ts_source == "mtime")


def _inside(path: str | Path, folder: str | Path) -> bool:
    return Path(path).is_relative_to(folder)


def _settle(cat: Catalog, photos: list[dict], new: set[str], roots: list[str], errors: list) -> None:
    events = extend_events(photos, cat.events(), new)
    if any(not e.get("place") for e in events):
        named = {e["id"]: (e["place"], e.get("country")) for e in events if e.get("place")}
        name_events(events)
        for e in events:
            if e["id"] in named:
                e["place"], e["country"] = named[e["id"]]
    settle(cat, photos, events, roots, errors)


# ── those that wait for a decision ───────────────────────────────────────────
def _shown(plan: BookPlan) -> set[str]:
    return {i for i in [*(p.id for p in plan.all_photos()), *(c.divider.photo for c in plan.chapters),
                        plan.book.cover_photo, plan.book.back_photo] if i}


def waiting(cat: Catalog, plan: BookPlan) -> set[str]:
    """Added photos nothing was decided about: not in the book, and not left out of it. (It follows from the
    plan, so after Undo they wait again.)"""
    arrived = cat.kv_get(ARRIVED, {})
    if not arrived:
        return set()
    decided = _shown(plan) | {r.id for r in plan.rejected}
    for c in plan.chapters:
        decided |= {*c.alternatives, *c.excluded}
    return {r["id"] for r in cat.photos() if r["id"] in arrived} - decided


def forget(work: Work) -> int:
    """Let go of all photos that wait. A folder they came from is no longer one of the book's."""
    plan = BookPlan.load(work.plan)
    cat = Catalog(work.catalog)
    try:
        ids = waiting(cat, plan)
        if not ids:
            return 0
        cat.set_active(ids, False)
        photos = [p for p in cat.joined() if p.get("phash")]
        roots = cat.kv_get("roots", [])
        roots = roots[:1] + [r for r in roots[1:] if any(_inside(p["path"], r) for p in photos)]
        errors = [e for e in cat.kv_get("scan_errors", []) if any(_inside(e[0], r) for r in roots)]
        _settle(cat, photos, set(), roots, errors)
        cat.kv_set(ARRIVED, {i: t for i, t in cat.kv_get(ARRIVED, {}).items() if i not in ids})
        cat.commit()
    finally:
        cat.close()
    summary_again(work)
    return len(ids)


# ── where they belong, and which ones ────────────────────────────────────────
class _Book:
    """The book and its photos, rated as in the selection."""

    def __init__(self, cat: Catalog, plan: BookPlan, brief: Brief | None):
        self.plan, self.brief = plan, brief or Brief(language=plan.book.language)
        self.mode = favourites_mode(self.brief)
        self.roots = cat.kv_get("roots", [])
        self.events = {e["id"]: e for e in cat.events()}
        photos = [p for p in cat.joined() if p.get("phash")]
        mark(photos, self.brief, self.roots, set(cat.kv_get("blur", [])))
        judge(photos, cat.ai_latest("score"), self.brief)
        merge_similar(photos)
        self.rows = {p["id"]: p for p in photos}
        self.new = {i: self.rows[i] for i in waiting(cat, plan) if i in self.rows}
        self.shown = _shown(plan)
        self.moments = {self.rows[i]["dup_group"] for i in self.shown if i in self.rows}
        self.excluded = set(self.brief.excluded_event_ids)
        self.times = {c.id: [_t(p.ts) for p in c.photos] + [_t(self.rows[i]["taken"]) for i in [c.divider.photo]
                                                            if i in self.rows] or [_t(c.date_from)]
                      for c in plan.chapters}

    def why_not(self, p: dict) -> str | None:
        """Why a photo is not suggested (the same reasons as in the selection)."""
        if p.get("screenshot"):
            return "screenshot"
        if p["event_id"] in self.excluded:
            return "excluded_event"
        if p["blur"]:
            return "blur"
        return "near_dup" if p["dup_group"] in self.moments else None

    def share(self) -> float:
        """How much of its photos (one per moment) the book shows."""
        could = {p["dup_group"] for i, p in self.rows.items() if i not in self.new and not p["blur"]
                 and not p.get("screenshot") and p["event_id"] not in self.excluded}
        return min(1.0, len(self.moments) / max(1, len(could | self.moments)))

    def nearest(self, times: list[float], among: list[Chapter] | None = None) -> tuple[Chapter, float]:
        """The chapter with a photo closest in time, and how many seconds away that is."""
        def far(c: Chapter) -> float:
            return min(abs(a - b) for a in self.times[c.id] for b in times)
        c = min(among or self.plan.chapters, key=far)
        return c, far(c)

    def key(self, p: dict) -> str | None:
        """What the chapters are made by, when that is not time and place: the folder in the book's own folder, or
        the theme."""
        if self.brief.chaptering == "folder":
            return chapter_folder(p["path"], self.roots[:1]) if self.in_own_folder(p) else None
        return theme_of(p) if self.brief.chaptering == "theme" else None

    def in_own_folder(self, p: dict) -> bool:
        return bool(self.roots) and _inside(p["path"], self.roots[0])

    def title(self, photos: list[dict], start: str, end: str, place: str | None) -> str:
        """A name for a new chapter, as in a selection without AI: the folder, the place or the days."""
        own = [p["path"] for p in photos if self.in_own_folder(p)]
        everything = dominant_label([p["path"] for p in self.rows.values()], self.roots)
        label = dominant_label(own, self.roots) if len(own) == len(photos) else None
        taken = {c.title for c in self.plan.chapters}
        days = format_range(datetime.fromisoformat(start).date(), datetime.fromisoformat(end).date(),
                            self.brief.language)
        return next((x for x in (label if label != everything else None, place) if x and x not in taken), days)


def _t(iso: str) -> float:
    return datetime.fromisoformat(iso[:19]).timestamp()


def _groups(b: _Book) -> list[dict]:
    """[{to: chapter id or None for a chapter of their own, photos: [rows], title, start}] in book order."""
    chapters = b.plan.chapters
    by_key: dict[str, str] = {}
    for c in chapters:
        keys = Counter(k for p in c.photos if p.id in b.rows and (k := b.key(b.rows[p.id])))
        if keys:
            by_key.setdefault(keys.most_common(1)[0][0], c.id)
    to: dict[str, list[dict]] = {c.id: [] for c in chapters}
    folders: dict[str, list[dict]] = {}
    loose: dict[str, list[dict]] = {}  # event id -> photos of a time without a chapter
    for p in sorted(b.new.values(), key=lambda p: (p["taken"], p["id"])):
        key, day = b.key(p), p["taken"][:10]
        if key in by_key:
            to[by_key[key]].append(p)
        elif key and b.brief.chaptering == "folder":
            folders.setdefault(key, []).append(p)
        elif among := ([c for c in chapters if p["event_id"] in c.event_ids]
                       or [c for c in chapters if c.date_from <= day <= c.date_to]):
            to[b.nearest([_t(p["taken"])], among)[0].id].append(p)
        else:
            loose.setdefault(p["event_id"], []).append(p)
    own: list[tuple[str | None, list[dict]]] = list(folders.items())  # chapters of their own: (folder, photos)

    # photos of other times: a chapter of their own when there are enough of them, else they join the closest one
    everything = sorted(t for ts in b.times.values() for t in ts)
    runs: list[list[dict]] = []  # events with no chapter in between
    for eid, e in zip(loose, describe_events(list(loose.values()))):
        known = b.events.get(eid, {})
        e.update(id=eid, place=known.get("place"), country=known.get("country"))
        if runs and not any(_t(runs[-1][-1]["end"]) < t < _t(e["start"]) for t in everything):
            runs[-1].append(e)
        else:
            runs.append([e])
    mode = b.brief.chaptering if b.brief.chaptering not in ("folder", "theme") else "auto"
    for run in runs:
        parts = [[p for eid in c["event_ids"] for p in loose[eid]]
                 for c in make_chapters(run, resolve_mode(mode, list(b.events.values())), min_photos=1)]
        while small := [k for k, ps in enumerate(parts) if len(ps) < OWN_CHAPTER]:
            k = min(small, key=lambda k: len(parts[k]))
            times = [_t(p["taken"]) for p in parts[k]]
            chapter, away = b.nearest(times)
            beside = {j: min(abs(_t(p["taken"]) - t) for p in parts[j] for t in times)
                      for j in (k - 1, k + 1) if 0 <= j < len(parts)}
            j = min(beside, key=beside.get, default=None)
            if j is None or away <= beside[j]:
                to[chapter.id] += parts.pop(k)
            else:
                parts[min(j, k):max(j, k) + 1] = [parts[min(j, k)] + parts[max(j, k)]]
        own += [(None, ps) for ps in parts]

    out = [{"to": c.id, "photos": sorted(to[c.id], key=lambda p: (p["taken"], p["id"])), "title": c.title}
           for c in chapters if to[c.id]]
    for folder, photos in own:
        place = _place(b, photos)
        title = (clean_label(folder) or folder) if folder else \
            b.title(photos, photos[0]["taken"][:10], photos[-1]["taken"][:10], place[0])
        out.append({"to": None, "photos": photos, "title": title})
    order = {c.id: k for k, c in enumerate(chapters)}
    return sorted(out, key=lambda g: order[g["to"]] if g["to"] else _position(chapters, g["photos"][0]["taken"][:10]) - 0.5)


def _place(b: _Book, photos: list[dict]) -> tuple[str | None, str | None]:
    """(place, country) of most of these photos."""
    places = Counter((e.get("place"), e.get("country")) for p in photos if (e := b.events.get(p["event_id"]))
                     and e.get("place"))
    return places.most_common(1)[0][0] if places else (None, None)


def _position(chapters: list[Chapter], day: str) -> int:
    """Where a new chapter that begins on this day goes: after the last one that began before it (the chapters may
    be in an order of your own)."""
    before = [(c.date_from, k) for k, c in enumerate(chapters) if c.date_from <= day]
    return max(before)[1] + 1 if before else 0


def _ticked(b: _Book, groups: list[dict]) -> set[str]:
    """The suggested ones: all good photos when they are few, else as many of each group as the book shows of its
    other photos, the best ones first. Favourites always, if they are must-haves."""
    def fine(p: dict) -> bool:
        if p["fav"] and b.mode in ("fill", "only"):
            return p["event_id"] not in b.excluded
        return b.why_not(p) is None and (p["fav"] or b.mode not in ("only", "best"))

    good = [[p for p in g["photos"] if fine(p)] for g in groups]
    judged = [p for ps in good for p in ps if p["ai"]]
    moments = {p["dup_group"] for ps in good for p in ps}
    # judged by AI: only those compete (of a burst it sees the best two); not when it could not look at most of them
    scored = len({p["dup_group"] for p in judged}) >= 0.8 * len(moments)
    share, out = b.share(), set()
    for ps in good:
        must = [p for p in ps if p["fav"] and b.mode != "best"]
        held = {p["dup_group"] for p in must}
        rest = [p for p in ps if p["dup_group"] not in held and (p["ai"] or not scored)]
        n = len({p["dup_group"] for p in rest})
        want = n if len(moments) <= FEW else max(0 if must else 1, round(share * (n + len(held))) - len(held))
        out |= {p["id"] for p in must} | {p["id"] for p in pick(rest, min(n, want))[0]}
    return out


def suggest(work: Work, plan: BookPlan, brief: Brief | None = None) -> dict:
    """{n, groups: [{to, title, photos: [{id, tick, note}]}]}. note: why a photo is not ticked (blur | near_dup |
    screenshot | excluded_event), or twin for one nearly the same as another new one."""
    cat = Catalog(work.catalog)
    try:
        b = _Book(cat, plan, brief)
    finally:
        cat.close()
    groups = _groups(b)
    ticked = _ticked(b, groups)
    moments = {b.rows[i]["dup_group"] for i in ticked}

    def note(p: dict) -> str | None:
        return None if p["id"] in ticked else b.why_not(p) or ("twin" if p["dup_group"] in moments else None)

    return {"n": len(b.new), "groups": [
        {"to": g["to"], "title": g["title"], "photos": [
            {"id": p["id"], "tick": p["id"] in ticked, "note": note(p)} for p in g["photos"]]} for g in groups]}


# ── into the book ────────────────────────────────────────────────────────────
def place(work: Work, plan: BookPlan, brief: Brief | None, groups: list[dict]) -> tuple[BookPlan, list[str]]:
    """A copy of the plan with the chosen photos, and their ids. groups: [{to: chapter id or None for a new chapter,
    title (of a new one), photos: chosen ids, by_hand: those of them you ticked yourself, left: suggested ones you
    unticked}]. All others that wait are left out, but stay at hand under "add photos"."""
    cat = Catalog(work.catalog)
    try:
        b = _Book(cat, plan, brief)
    finally:
        cat.close()
    new = plan.model_copy(deep=True)
    chapters = {c.id: c for c in new.chapters}
    added: list[str] = []
    made: list[Chapter] = []
    for g in groups:
        ids = [i for i in dict.fromkeys(g.get("photos", [])) if i in b.new and i not in added]
        photos = sorted((b.new[i] for i in ids), key=lambda p: (p["taken"], p["id"]))
        if photos:
            to = g.get("to")
            if to is None:
                c = _new_chapter(b, new, photos, str(g.get("title") or "").strip()[:TITLE_LENGTH], len(made))
                made.append(c)
            else:
                c = chapters[to]
                c.photos = sorted([*c.photos, *(_plan_photo(p, 1.0, set()) for p in photos)], key=lambda p: p.ts)
            hand = set(g.get("by_hand", []))
            for p in c.photos:
                p.by_user = p.by_user or p.id in hand and p.id in ids
            _own_days(new, made, c, photos)
            added += ids
        elif g.get("to") is None:
            continue
        c = c if photos else chapters[g["to"]]
        c.excluded = list(dict.fromkeys([*c.excluded, *(i for i in g.get("left", []) if i in b.new and i not in ids)]))
    for c in made:
        new.chapters.insert(_position(new.chapters, c.date_from), c)
    left = [p for i, p in b.new.items() if i not in added]
    moments = b.moments | {b.new[i]["dup_group"] for i in added}
    new.rejected += [Rejected(id=p["id"], reason=_reason(b, p, moments)) for p in left]
    if added:
        days = [b.new[i]["taken"][:10] for i in added]
        new.book.date_from, new.book.date_to = min(new.book.date_from, *days), max(new.book.date_to, *days)
    return new, added


def _reason(b: _Book, p: dict, moments: set[str]) -> str:
    why = b.why_not(p) or ("near_dup" if p["dup_group"] in moments else "not_selected")
    return f"near_dup:{p['dup_group']}" if why == "near_dup" else why


def _own_days(plan: BookPlan, made: list[Chapter], c: Chapter, photos: list[dict]) -> None:
    """The chapter now also stands for the time of its new photos, unless that belongs to another chapter."""
    others = {e for x in [*plan.chapters, *made] if x.id != c.id for e in x.event_ids}
    mine = [p for p in photos if p["event_id"] not in others]
    if c.event_ids:
        c.event_ids = list(dict.fromkeys([*c.event_ids, *(p["event_id"] for p in mine)]))
    if mine:
        days = [p["taken"][:10] for p in mine]
        c.date_from, c.date_to = min(c.date_from, *days), max(c.date_to, *days)


def _new_chapter(b: _Book, plan: BookPlan, photos: list[dict], title: str, k: int) -> Chapter:
    start, end = photos[0]["taken"][:10], photos[-1]["taken"][:10]
    where, country = _place(b, photos)
    number = max((int(c.id[3:]) for c in plan.chapters if c.id.startswith("ch_") and c.id[3:].isdigit()), default=0)
    hero = None
    if len(photos) > 1 and any(c.divider.style == "hero" for c in plan.chapters):  # as the other chapters begin
        prof = load_profile(plan.book.profile)
        page = prof.page_width_mm + 2 * prof.bleed_mm, prof.page_height_mm + 2 * prof.bleed_mm
        hero = max((p for p in photos if not p["blur"] and hero_fits(p, *page)),
                   key=lambda p: (p["fav"], p["final"]), default=None)
    inside = [p for p in photos if p is not hero]
    weights = weights_for(inside)
    return Chapter(
        id=f"ch_{number + k + 1:02d}", title=title or b.title(photos, start, end, where), date_from=start, date_to=end,
        place=where, country=country, event_ids=list(dict.fromkeys(p["event_id"] for p in photos)),
        divider=Divider(style="hero" if hero else "plain", photo=hero["id"] if hero else None),
        photos=[_plan_photo(p, weights[p["id"]], None) for p in inside])


# ── with AI ──────────────────────────────────────────────────────────────────
def ask_ai(ai, work: Work, plan: BookPlan, brief: Brief, *, max_usd: float, progress: Callable = _noop) -> str | None:
    """The AI looks at the new photos, as it did at the others, when there is something to choose. Its answers are
    kept in the catalog, where `suggest` finds them. Returns done, many (that would cost more than max_usd) or None."""
    from autobook.ai.client import estimate_scoring
    from autobook.ai.score import candidates_for_scoring, score_photos

    cat = Catalog(work.catalog)
    try:
        b = _Book(cat, plan, brief)
    finally:
        cat.close()
    todo = [p for p in b.new.values() if b.why_not(p) is None and (p["fav"] or b.mode != "best")]
    if b.mode == "only" or len({p["dup_group"] for p in todo}) <= FEW:
        return None
    if estimate_scoring(len(candidates_for_scoring(todo)), brief.effort) > max_usd:
        return "many"
    progress("score", 0, 1)
    score_photos(ai, work, b.events, todo, priorities=brief.priorities, batch=False, progress=progress)
    return "done"
