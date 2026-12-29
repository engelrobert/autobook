"""`autobook scan`: discovery, metadata, thumbnails, analysis, duplicates, events, places."""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, nullcontext
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from autobook.analyze.dedupe import duplicate_groups
from autobook.analyze.quality import analyze_image
from autobook.catalog import Catalog
from autobook.cluster.events import describe_events, split_events
from autobook.cluster.places import name_events
from autobook.discover.favourites import describe as describe_favourites
from autobook.discover.favourites import detect as detect_favourites
from autobook.discover.metadata import PhotoMeta, content_id, read_metadata
from autobook.discover.walk import scan as walk
from autobook.files import write_json
from autobook.jobs import unstoppable
from autobook.select.scoring import local_scores
from autobook.settings import Work
from autobook.thumbs import make_thumbs

log = logging.getLogger("autobook.scan")
Progress = Callable[[str, int, int], None]
SAVE_EVERY = 25  # photos: what a scan has found so far is kept when autobook is closed in between
BIG_PIXELS = 80_000_000  # pictures larger than this are opened one at a time (200 megapixels take 600 MB)


def _noop(stage: str, done: int, total: int) -> None:
    pass


def _each(fn: Callable, items: Iterable, workers: int) -> Iterator:
    """fn(item) in parallel, the results in order. When the caller stops, the items still waiting are dropped."""
    with ThreadPoolExecutor(workers) as ex:
        try:
            yield from ex.map(fn, items)
        finally:
            ex.shutdown(wait=False, cancel_futures=True)


def _workers() -> int:
    return min(8, (os.cpu_count() or 2))


@contextmanager
def saving(cat: Catalog) -> Iterator[Callable[[int], None]]:
    """Results per photo stand on their own: they are saved every few photos, and also when the scan stops."""
    try:
        yield lambda i: cat.commit() if i % SAVE_EVERY == 0 else None
    finally:
        cat.commit()


def run_scan(roots: list[Path], work: Work, *, progress: Progress = _noop,
             workers: int | None = None) -> dict:
    """Scan roots into the work dir's catalog. Safe to re-run: unchanged files are skipped, and a scan
    that was stopped goes on where it was."""
    work.ensure()
    cat = Catalog(work.catalog)
    try:
        return _scan(cat, roots, work, progress, workers)
    finally:
        cat.close()


def _scan(cat: Catalog, roots: list[Path], work: Work, progress: Progress, workers: int | None) -> dict:
    found = walk([Path(r) for r in roots], exclude=[work.root])
    total = len(found.files)
    errors: list[tuple[str, str]] = [(str(p), why) for p, why in found.skipped]

    # 1. metadata + content hash
    metas: dict[str, PhotoMeta] = {}
    with saving(cat) as saved:
        for i, res in enumerate(read_photos(cat, found.files, workers), 1):
            if isinstance(res, tuple):
                errors.append(res)
            elif res.id in metas:  # identical file in two places: keep the first path
                errors.append((res.path, f"duplicate of {metas[res.id].path}"))
            else:
                metas[res.id] = res
                cat.upsert_photo(res)
            saved(i)
            progress("metadata", i, total)
    cat.deactivate_others(metas)
    cat.commit()

    # 2. thumbnails + image analysis
    errors += analyse_photos(cat, work, list(metas.values()), progress, workers)

    # 3. events, places, duplicates, local scores (always recomputed: cheap)
    with unstoppable(progress):
        photos = [p for p in cat.joined() if p.get("phash")]
        events = name_events(describe_events(split_events(photos)))
        settle(cat, photos, events, [str(Path(r).resolve()) for r in roots], errors)
        cat.commit()
        summary = build_summary(cat, events, len(photos), errors)
        write_json(work.summary, summary, indent=2)
    return summary


def read_photos(cat: Catalog, files: list[Path], workers: int | None = None) -> Iterator[PhotoMeta | tuple[str, str]]:
    """Metadata and content hash of each file, in order, or (path, why it cannot be read). Files whose path, size
    and time are in the catalog are not read again."""
    fields = list(PhotoMeta.__dataclass_fields__)
    known = {(r["path"], r["size"], r["mtime"]): PhotoMeta(**{k: r[k] for k in fields})
             for r in cat.photos(active_only=False)}

    def meta_job(p: Path) -> PhotoMeta | tuple[str, str]:
        try:
            st = p.stat()
            hit = known.get((str(p), st.st_size, st.st_mtime))
            if hit:
                return hit
            return read_metadata(p, content_id(p))
        except (ValueError, OSError) as e:
            return (str(p), str(e))
        except Exception as e:  # noqa: BLE001 - one odd file must not stop a scan of 1000 photos
            log.warning("left out: %s", p, exc_info=True)
            return (str(p), f"{type(e).__name__}: {e}")

    return _each(meta_job, files, workers or _workers())


def analyse_photos(cat: Catalog, work: Work, metas: list[PhotoMeta], progress: Progress,
                   workers: int | None = None) -> list[tuple[str, str]]:
    """Thumbnails and image analysis for the photos that have none yet. Returns [(path, why)] for those that failed."""
    done = cat.analysis()
    todo = [m for m in metas if m.id not in done or done[m.id]["phash"] is None]
    path_of = {m.id: m.path for m in todo}
    one_big = threading.Lock()
    errors: list[tuple[str, str]] = []

    def analysis_job(m: PhotoMeta) -> tuple[str, dict] | tuple[str, str]:
        try:
            with one_big if m.width * m.height > BIG_PIXELS else nullcontext():
                thumb = make_thumbs(m.path, m.id, work.root / "thumbs")
            return m.id, analyze_image(thumb, path=m.path, camera=m.camera, fmt=m.format)
        except Exception as e:  # corrupt files must not stop a 1000-photo scan
            return m.id, f"analysis failed: {e}"

    with saving(cat) as saved:
        for i, (pid, res) in enumerate(_each(analysis_job, todo, workers or _workers()), 1):
            if isinstance(res, str):
                errors.append((path_of[pid], res))
            else:
                cat.upsert_analysis(pid, **res)
            saved(i)
            progress("analysis", i, len(todo))
    return errors


def settle(cat: Catalog, photos: list[dict], events: list[dict], roots: list[str], errors: list) -> None:
    """Keep what follows from all photos together: events, moments, scores, blur, favourite marks. The caller commits."""
    cat.replace_events(events)
    event_of = {pid: e["id"] for e in events for pid in e["data"]["photo_ids"]}
    dup = duplicate_groups(photos)
    for p in photos:
        p["event_id"] = event_of.get(p["id"])
    scores = local_scores(photos)
    for p in photos:
        cat.upsert_analysis(p["id"], event_id=p["event_id"], dup_group=dup.get(p["id"], p["id"]),
                            local_score=scores.get(p["id"], {}).get("local_score"))
    cat.kv_set("blur", sorted(pid for pid, s in scores.items() if s["blur"]))
    cat.kv_set("scan_errors", errors)
    cat.kv_set("roots", roots)
    cat.kv_set("favourite_candidates", detect_favourites([(p["id"], p["path"]) for p in photos], roots))


def summary_again(work: Work) -> dict:
    """summary.json made anew from the catalog (it was damaged, or photos came in): everything in it is also there."""
    cat = Catalog(work.catalog)
    try:
        photos = sum(1 for p in cat.joined() if p.get("phash"))
        summary = build_summary(cat, cat.events(), photos, cat.kv_get("scan_errors", []))
    finally:
        cat.close()
    write_json(work.summary, summary, indent=2)
    return summary


def build_summary(cat: Catalog, events: list[dict], n_photos: int, errors: list) -> dict:
    photos = cat.joined()
    by_event: dict[str, list[dict]] = {}
    for p in photos:
        by_event.setdefault(p["event_id"], []).append(p)
    ev_out = []
    for e in events:
        ps = sorted(by_event.get(e["id"], []), key=lambda p: -(p["local_score"] or 0))
        dup_groups = {p["dup_group"] for p in ps}
        ev_out.append({
            "id": e["id"], "start": e["start"], "end": e["end"], "n": e["n"],
            "unique": len(dup_groups), "place": e.get("place"), "country": e.get("country"),
            "lat": e.get("lat"), "lon": e.get("lon"), "days": e["data"]["days"],
            "sample": [p["id"] for p in ps[:3]],
        })
    gps = sum(1 for p in photos if p["lat"] is not None)
    cams = sorted({p["camera"] for p in photos if p["camera"]})
    return {
        "photos": n_photos,
        "date_from": photos[0]["taken"] if photos else None,
        "date_to": photos[-1]["taken"] if photos else None,
        "days": len({p["taken"][:10] for p in photos}),
        "gps_share": round(gps / max(1, len(photos)), 2),
        "mtime_share": round(sum(1 for p in photos if p["ts_source"] == "mtime") / max(1, len(photos)), 2),
        "cameras": cams,
        "countries": sorted({e["country"] for e in ev_out if e["country"]}),
        "duplicates_collapsed": len(photos) - len({p["dup_group"] for p in photos}),
        "blurry": len(cat.kv_get("blur", [])),
        "events": ev_out,
        "errors": len(errors),
        "favourites": favourite_summary(cat.kv_get("favourite_candidates", [])),
    }


def favourite_summary(cands: list[dict]) -> dict:
    """Detected favourite marks for the questions (without the photo id lists)."""
    union = set().union(*(set(c["ids"]) for c in cands)) if cands else set()
    return {"candidates": [{k: v for k, v in c.items() if k != "ids"} | {"label": describe_favourites(c)}
                           for c in cands],
            "any": len(union)}
