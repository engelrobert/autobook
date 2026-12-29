"""The folder with the photos was moved or renamed: find the photos in their new place.

A photo is recognised by its content, so subfolders and file names may have changed too. Only the paths
change (catalog, plan, the versions Undo can go back to); the selection, titles and pages stay as they are.
"""

from __future__ import annotations

import logging
import os
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path

from autobook.catalog import Catalog
from autobook.discover.metadata import content_id
from autobook.discover.walk import long_path
from autobook.discover.walk import scan as walk
from autobook.files import write_text
from autobook.jobs import unstoppable
from autobook.plan import history
from autobook.plan.models import BookPlan
from autobook.settings import Work

log = logging.getLogger("autobook.relocate")
MARKER = ".autobook-book"  # holds the photo folder of a book made in the browser app


def there(path: str | Path) -> bool:
    return os.path.isfile(long_path(Path(path)))


def relocate(work: Work, folder: Path, progress: Callable[[str, int, int], None] = lambda *a: None) -> dict:
    """Look in folder for the photos of the book that are not where they were. {ok, found, gone}: nothing
    is changed (ok False) when fewer than half of them are there, because then it is the wrong folder."""
    folder = Path(folder).resolve()
    cat = Catalog(work.catalog)
    try:
        rows = cat.photos()
        gone = [r for r in rows if not there(r["path"])]
        if not gone:
            return {"ok": True, "found": 0, "gone": 0}
        by_size: dict[int, list[Path]] = defaultdict(list)
        for f in walk([folder], exclude=[work.root]).files:
            by_size[os.stat(long_path(f)).st_size].append(f)
        ids: dict[Path, str] = {}  # contents read so far
        found: dict[str, Path] = {}
        for i, r in enumerate(gone, 1):
            hit = _find(r, by_size.get(r["size"], []), ids)
            if hit:
                found[r["id"]] = hit
            progress("move", i, len(gone))
        if 2 * len(found) < len(gone):
            return {"ok": False, "found": len(found), "gone": len(gone)}

        old_roots = cat.kv_get("roots", [])
        roots = _new_roots(old_roots, folder, [(r["path"], found[r["id"]]) for r in gone if r["id"] in found])
        with unstoppable(progress):
            for pid, path in found.items():
                cat.move_photo(pid, str(path), os.stat(long_path(path)).st_mtime)
            cat.kv_set("roots", roots)
            cat.commit()
            marker = work.root / MARKER
            if marker.exists():
                write_text(marker, roots[0])
            follow_paths(work)
    finally:
        cat.close()
    log.info("%s: %d of %d photos found again in %s", work.root.name, len(found), len(gone), folder)
    return {"ok": True, "found": len(found), "gone": len(gone)}


def follow_paths(work: Work) -> None:
    """The plan, and the versions Undo can go back to, name the photos' files as the catalog does now."""
    cat = Catalog(work.catalog)
    try:
        paths = {r["id"]: r["path"] for r in cat.photos(active_only=False)}
    finally:
        cat.close()

    def with_new_paths(plan: BookPlan) -> BookPlan:
        for p in plan.all_photos():
            p.path = paths.get(p.id, p.path)
        return plan

    history.rewrite(work.plan_history, with_new_paths)
    if work.plan.exists():
        at = work.plan.stat()
        with_new_paths(BookPlan.load(work.plan)).save(work.plan)
        os.utime(work.plan, ns=(at.st_atime_ns, at.st_mtime_ns))  # the pages are still up to date


def _find(row: dict, files: list[Path], ids: dict[Path, str]) -> Path | None:
    """The file that is this photo. The same name, size and time is enough; otherwise the content decides."""
    old = Path(row["path"])
    same_name = [f for f in files if f.name.lower() == old.name.lower()]
    # several with this name (IMG_0001 in two folders): the one whose folders are the same comes first
    same_name.sort(key=lambda f: -_common_end(f, old))
    for f in same_name:
        if row["mtime"] and abs(os.stat(long_path(f)).st_mtime - row["mtime"]) < 0.01:
            return f
    for f in same_name + [f for f in files if f not in same_name]:
        if f not in ids:
            try:
                ids[f] = content_id(f)
            except OSError:
                ids[f] = ""
        if ids[f] == row["id"]:
            return f
    return None


def _common_end(a: Path, b: Path) -> int:
    n = 0
    for x, y in zip(reversed(a.parts), reversed(b.parts)):
        if x.lower() != y.lower():
            break
        n += 1
    return n


def _new_roots(old: list[str], folder: Path, moved: list[tuple[str, Path]]) -> list[str]:
    """The book's photo folders afterwards. Folder names below them count (favourites, chapters by folder),
    so the new one is the folder that lies where the old one lay, even if a folder above it was picked."""
    def rel(path: str, root: str) -> tuple[str, ...] | None:
        try:
            return Path(path).relative_to(root).parts
        except ValueError:
            return None

    roots: list[str] = []
    for root in old:
        if os.path.isdir(long_path(Path(root))):
            roots.append(root)
            continue
        votes: Counter[str] = Counter()
        for was, now in moved:
            parts = rel(was, root)
            if parts and now.parts[-len(parts):] == parts:
                votes[str(Path(*now.parts[:-len(parts)]))] += 1
        roots.append(votes.most_common(1)[0][0] if votes else str(folder))
    outside = any(not any(rel(str(now), r) for r in roots) for _, now in moved)
    if outside or not roots:
        roots.append(str(folder))
    return list(dict.fromkeys(roots))
