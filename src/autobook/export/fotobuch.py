"""Book plan -> Fotobuch project, without forking Fotobuch ("Stage A").

How it maps:
  * one Fotobuch group per chapter (staging/NN_date_slug, hard links to the
    originals), plus 00_cover (the cover photo) and zz_autobook (generated
    full-page images: chapter openers, padding pages);
  * group order via sort_key, photo size via area_weight, no page mixing two
    chapters via book_layout_solver.group_max_per_page = 1;
  * the title page, chapter openers and panorama halves are Manual pages with one
    full-bleed slot. Our template (resources/autobook.typ) draws the titles on top,
    reading autobook.yaml next to the project;
  * after Fotobuch's first split into pages, autobook decides the final page order
    (export/paginate.py) and fills every photo page evenly (export/fill.py).
After a full `fotobuch rebuild --all`, `autobook fix-dividers` lays the pages out again.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import os
import re
import secrets
import shutil
import subprocess
import threading
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from importlib import resources
from pathlib import Path

from ruamel.yaml import YAML

from autobook.catalog import Catalog
from autobook.export.fill import MAX_TRIM, SIZE_TARGET, page_box, refit_layout
from autobook.export.paginate import Book, ChapterPages, paginate
from autobook.export.profile import Profile, load_profile
from autobook.export.signature import page_signatures
from autobook.export.style import FRAME_MM, OPENER_PREFIX, paint, rgb
from autobook.files import read_json, remove_tree, replace, write_json
from autobook.i18n import format_range
from autobook.jobs import check, unstoppable
from autobook.plan.models import BookPlan, Chapter, PlanPhoto
from autobook.render.pages import (
    COVER_SCRIM,
    OPENER_SHADE,
    WRAP_FOOT,
    WRAP_SPINE,
    hero_crop,
    page_pixels,
    plain_background,
    spread_halves,
    wrap_cover,
)
from autobook.settings import Work, fotobuch_bin, no_window
from autobook.thumbs import open_upright

log = logging.getLogger("autobook.export")

PROJECT = "book"
COVER_GROUP = "00_cover"
GEN_GROUP = "zz_autobook"
COVER_SORT_KEY = "1900-01-01T00:00:00+00:00"
SPINE_CLEARANCE_MM = 5.0  # between the spine and the front cover photo
GEN_SORT_KEY = "2999-12-31T00:00:00+00:00"
FOTOBUCH_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff"}
# an update that changes more photos than this re-lays the book out, if nobody edited it in Fotobuch
BIG_CHANGE_MIN = 20
BIG_CHANGE_SHARE = 0.15
CHECK_S = 0.25  # how often a running Fotobuch looks whether it is to stop
BEFORE = "layout.before"  # the old layout while a new one is made
DROPPED = "layout.dropped-"  # and when that is complete
ANSI = re.compile(r"\x1b\[[0-9;]*m")


class FotobuchError(RuntimeError):
    pass


class PhotosMissing(FotobuchError):
    """Photos of the book are not where they were. Raised before anything in the project is changed."""
    def __init__(self, ids: list[str]):
        super().__init__(f"{len(ids)} photos are not where they were")
        self.ids = ids


class ExportConflict(RuntimeError):
    pass


class Fotobuch:
    """Runs the fotobuch CLI (list arguments only, never through a shell)."""

    def __init__(self, binary: str | None = None):
        self.bin = binary or fotobuch_bin()
        if not self.bin:
            raise FotobuchError("fotobuch binary not found: install it from "
                                "https://github.com/EddyXorb/fotobuch/releases or set FOTOBUCH_BIN")
        self._check: Callable[[], None] | None = None

    @contextmanager
    def may_stop(self, progress) -> Iterator[None]:
        """In this block Fotobuch is ended when someone stops the step. Only where the project it works on is
        thrown away then, or is not changed by the command."""
        self._check = partial(check, progress)
        try:
            yield
        finally:
            self._check = None

    def run(self, args: list[str], cwd: Path) -> str:
        env = {**os.environ, "NO_COLOR": "1", "RUST_LOG": os.environ.get("RUST_LOG", "info")}
        p = subprocess.Popen([self.bin, *map(str, args)], cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, encoding="utf-8", errors="replace", env=env, **no_window())
        try:
            while True:
                try:
                    stdout, stderr = p.communicate(timeout=CHECK_S if self._check else None)
                    break
                except subprocess.TimeoutExpired:
                    self._check()
        except BaseException:
            p.kill()
            p.communicate()  # it has ended and holds no file any more
            raise
        out = ANSI.sub("", (stdout or "") + (stderr or ""))
        if p.returncode != 0:
            tail = "\n".join(out.strip().splitlines()[-25:])
            raise FotobuchError(f"fotobuch {' '.join(map(str, args))} failed (exit {p.returncode}):\n{tail}")
        return out

    def version(self) -> str:
        from autobook.settings import cache_dir

        # fotobuch writes a log/ folder into its working directory; keep that out of the user's cwd
        return self.run(["--version"], cache_dir()).strip().split()[-1]


# ── naming and staging ───────────────────────────────────────────────────────
def slug(text: str, n: int = 30) -> str:
    s = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-").lower()
    return s[:n].strip("-") or "x"


def chapter_group(i: int, ch: Chapter) -> str:
    return f"{i:02d}_{ch.date_from}_{slug(ch.title)}"


def staged_name(photo: PlanPhoto, used: set[str]) -> str:
    stamp = photo.ts.replace("-", "").replace(":", "").replace("T", "-")[:15]
    src = Path(photo.path)
    ext = src.suffix.lower()
    if ext not in FOTOBUCH_EXTS:
        ext = ".jpg"  # HEIC etc. are converted
    base = f"{stamp}_{slug(src.stem, 40)}"
    name, k = base + ext, 2
    while name.lower() in used:
        name, k = f"{base}_{k}{ext}", k + 1
    used.add(name.lower())
    return name


class Made:
    """What the generated images were made from, so an unchanged one is not made again.
    Written only when the whole export worked: after a failed one everything is made again."""

    VERSION = 1  # raise it when the same inputs give another image

    def __init__(self, work: Work):
        self.path = work.render / "made.json"
        try:
            self.old = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.old = {}
        self.keys: dict[str, str] = {}
        self.stamps: dict[str, list] = {}
        self.changed: set[str] = set()

    def stamp(self, path: str | Path) -> list:
        """What tells whether an original is still the same. While it is out of reach (the drive is not
        connected), it counts as unchanged: images made from it before are still good."""
        try:
            now = _stamp(path)
        except FileNotFoundError:
            now = self.old.get(STAMPS, {}).get(str(path))
            if now is None:
                raise
        self.stamps[str(path)] = now
        return now

    def make(self, names: list[str], files: list[Path], what: list, fn, src: str | Path | None = None) -> None:
        """Call fn() unless these files (known as names) were already made from `what`. src: the original."""
        key = hashlib.sha1(json.dumps([self.VERSION, what], default=str).encode()).hexdigest()
        if any({**self.old, **self.keys}.get(n) != key for n in names) or not all(f.exists() for f in files):
            if src is not None:
                os.stat(src)  # out of reach: FileNotFoundError, and the image made before is still known
            known = [n for n in names if n in self.old]
            if known:  # should the layout fail now, they are made again
                for n in known:
                    del self.old[n]
                write_json(self.path, self.old)
            fn()
            self.changed.update(names)
        self.keys.update(dict.fromkeys(names, key))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json(self.path, {**self.keys, STAMPS: self.stamps})


STAMPS = "originals"  # in made.json, next to the names of the images


def missing_originals(photos: Iterable[PlanPhoto]) -> list[str]:
    return [p.id for p in photos if not os.path.isfile(p.path)]


def _need_all(plan: BookPlan, work: Work) -> None:
    """A layout from scratch throws the old one away and takes every photo from its original."""
    gone = missing_originals(plan.all_photos())
    cat = Catalog(work.catalog)
    try:
        for pid in [plan.book.cover_photo, *(ch.divider.photo for ch in plan.chapters if ch.divider.style == "hero")]:
            row = cat.photo(pid) if pid and pid not in gone else None
            if row and not os.path.isfile(row["path"]):
                gone.append(pid)
    finally:
        cat.close()
    if gone:
        raise PhotosMissing(gone)


def _stamp(path: str | Path) -> list:
    st = os.stat(path)
    return [str(path), st.st_mtime_ns, st.st_size]


def link_or_copy(src: Path, dst: Path) -> None:
    """Hard link (no extra space), copy when linking is impossible (other drive, FAT, …)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        if dst.stat().st_size == src.stat().st_size:
            return
        dst.unlink()
    if src.suffix.lower() not in FOTOBUCH_EXTS:
        im = open_upright(src)  # HEIC → JPEG, orientation applied
        im.save(dst, "JPEG", quality=95, subsampling=0, icc_profile=im.info.get("icc_profile"))
        return
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def cover_config(profile: Profile, plan: BookPlan) -> dict:
    """Fotobuch's cover settings. From the sizes typed in from the printer's cover calculator: the
    margin all round becomes the cover's bleed and the spine is fixed. Else the profile's estimate."""
    c = profile.cover
    size = plan.book.cover_size if profile.cover_typed else None
    mode = "spread-full" if plan.book.cover_wrap else c.get("mode", "front-full")
    if size:
        return {"mode": mode, "front_back_width_mm": size.width_mm - 2 * size.margin_mm,
                "height_mm": size.height_mm - 2 * size.margin_mm, "bleed_mm": size.margin_mm,
                "spine_mode": "fixed", "spine_width_mm": size.spine_mm, "spine_clearance_mm": SPINE_CLEARANCE_MM}
    return {"mode": mode, "front_back_width_mm": float(c["front_back_width_mm"]), "height_mm": float(c["height_mm"]),
            "bleed_mm": float(c.get("bleed_mm", profile.bleed_mm)), "spine_mode": "auto",
            "spine_mm_per_10_pages": float(c.get("spine_mm_per_10_pages", 1.0)),
            "spine_clearance_mm": SPINE_CLEARANCE_MM}


def cover_spine(cfg: dict, pages: int) -> tuple[float, float, float]:
    """Where the spine starts and ends and how wide the whole cover is (mm, without bleed), like the template."""
    fb = cfg["front_back_width_mm"]
    if cfg["spine_mode"] == "fixed":
        return (fb - cfg["spine_width_mm"]) / 2, (fb + cfg["spine_width_mm"]) / 2, fb
    spine = pages / 10 * cfg["spine_mm_per_10_pages"]
    return fb / 2, fb / 2 + spine, fb + spine


def cover_photo_px(cfg: dict, dpi: float, pages: int = 0) -> tuple[int, int]:
    """Pixels of the cover photo as the template draws it: Fotobuch's slot (from the spine's
    clearance to the outer edge) and the bleed on its three outer sides; all round: the whole cover
    (its spine grows with the page count)."""
    if cfg.get("mode") == "spread-full":
        total = cover_spine(cfg, pages)[2] + 2 * cfg["bleed_mm"]
        return round(total / 25.4 * dpi), round((cfg["height_mm"] + 2 * cfg["bleed_mm"]) / 25.4 * dpi)
    spine = cfg["spine_width_mm"] / 2 if cfg["spine_mode"] == "fixed" else 0.0  # auto: the spine starts at the middle
    w = cfg["front_back_width_mm"] / 2 - spine - cfg["spine_clearance_mm"] + cfg["bleed_mm"]
    h = cfg["height_mm"] + 2 * cfg["bleed_mm"]
    return round(w / 25.4 * dpi), round(h / 25.4 * dpi)


def stage_cover(plan: BookPlan, work: Work, cat: Catalog, cfg: dict, dpi: float, pages: int, made: Made,
                name: str = "cover.jpg") -> dict:
    """The cover photo, cut to its place on the cover (your cut or the faces kept in view) and darker
    at the top under the white title. Returns the cover info for the manifest."""
    from autobook.ai.focus import known_focus

    pid = plan.book.cover_photo
    row = cat.photo(pid) if pid else None
    if not row:
        return {}
    dst = work.staging / COVER_GROUP / name
    crop, focus, size = plan.book.crops.get(pid), known_focus(cat).get(pid), cover_photo_px(cfg, dpi, pages)
    wrap = cfg.get("mode") == "spread-full"
    x0, x1, total = cover_spine(cfg, pages)
    b, full = cfg["bleed_mm"], total + 2 * cfg["bleed_mm"]
    spine = ((x0 + b) / full, (x1 + b) / full) if wrap and plan.book.cover_spine == "photo" else None

    def make():
        tmp = dst.with_name("new-" + name)
        if wrap:
            wrap_cover(row["path"], tmp, size, spine, full, crop, focus)
        else:
            hero_crop(row["path"], tmp, size, crop, focus, COVER_SCRIM, top=True)
        os.replace(tmp, dst)  # also breaks a hard link to an original instead of writing through it

    made.make([COVER_GROUP], [dst], [made.stamp(row["path"]), size, crop, focus, COVER_SCRIM, name,
                                     *([WRAP_FOOT, WRAP_SPINE, spine] if wrap else [])], make, src=row["path"])
    return {"plan_id": pid, "fid": f"{COVER_GROUP}/{name}"}


def add_files(fb: Fotobuch, project_dir: Path, files: list[Path], *flags: str, chunk: int = 40) -> None:
    """`fotobuch add` for single files (their folder is the group), in chunks that keep command lines
    short (Windows). A whole folder would also bring back photos that were taken out of the book."""
    for i in range(0, len(files), chunk):
        fb.run(["add", *flags, *files[i:i + chunk]], project_dir)


def project_sha(project_dir: Path) -> str:
    """Fingerprint of the project file, to tell whether someone edited the layout in Fotobuch."""
    return hashlib.sha1((project_dir / f"{PROJECT}.yaml").read_bytes()).hexdigest()


# ── YAML helpers ─────────────────────────────────────────────────────────────
def _yaml() -> YAML:
    y = YAML()
    y.preserve_quotes = True
    y.width = 4096
    return y


_loaded: dict[str, tuple] = {}  # the last project file read (reading a big one takes a second)
_loading = threading.Lock()


def read_state(project_dir: Path):
    """The project file, to look at only: the same object is handed out until the file changes."""
    path = project_dir / f"{PROJECT}.yaml"
    with _loading:
        stamp = _file_stamp(path)
        if str(path) not in _loaded or _loaded[str(path)][0] != stamp:
            with open(path, encoding="utf-8") as f:
                data = _yaml().load(f)
            _loaded.clear()
            _loaded[str(path)] = (stamp, data)
        return _loaded[str(path)][1]


def _file_stamp(path: Path) -> tuple:
    st = path.stat()
    return st.st_mtime_ns, st.st_size, st.st_ino


def _remember(project_dir: Path, data) -> None:
    """data was just saved and is not changed any more: no need to read it again, unless Fotobuch changes the file."""
    path = project_dir / f"{PROJECT}.yaml"
    with _loading:
        _loaded.clear()
        _loaded[str(path)] = (_file_stamp(path), data)


def load_state(project_dir: Path):
    """The project file, to change and save."""
    data = read_state(project_dir)
    # ruamel's timestamps lose their time zone when copied: the copy shares them (nothing changes them)
    return copy.deepcopy(data, {id(t): t for t in _stamps_in(data)})


def _stamps_in(node):
    if isinstance(node, datetime):
        yield node
    elif isinstance(node, (dict, list)):
        for x in node.values() if isinstance(node, dict) else node:
            yield from _stamps_in(x)


def save_state(project_dir: Path, data) -> None:
    path = project_dir / f"{PROJECT}.yaml"
    tmp = path.with_suffix(".yaml.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        _yaml().dump(data, f)
    replace(tmp, path)


def apply_order_and_weights(data, sort_keys: dict[str, str], weights: dict[str, float]) -> None:
    for g in data["photos"]:
        if g["group"] in sort_keys:
            g["sort_key"] = sort_keys[g["group"]]
        for f in g["files"]:
            if f["id"] in weights:
                f["area_weight"] = float(weights[f["id"]])
    data["photos"].sort(key=lambda g: str(g["sort_key"]))


def _full_bleed_page(pid: str, cfg) -> dict:
    b, m = float(cfg["bleed_mm"]), float(cfg.get("margin_mm", 0.0))
    return {"page": 0, "photos": [pid],
            "slots": [{"x_mm": -(b + m), "y_mm": -(b + m),
                       "width_mm": float(cfg["page_width_mm"]) + 2 * b,
                       "height_mm": float(cfg["page_height_mm"]) + 2 * b}],
            "mode": "manual"}


def inner_page_count(data) -> int:
    cfg = data["config"]["book"]
    has_cover = bool(cfg.get("cover", {}) and cfg["cover"].get("active"))
    return len(data["layout"]) - (1 if has_cover else 0)


# ── generated images and sidecar ─────────────────────────────────────────────
@dataclass
class Generated:
    files: dict[str, Path] = field(default_factory=dict)  # staged filename -> rendered file
    dividers: list[tuple[str, str]] = field(default_factory=list)  # (chapter group, filename)
    info: dict[str, dict] = field(default_factory=dict)  # filename -> sidecar info
    title: str | None = None  # filename of the title page (page 1)
    spreads: dict[str, list[tuple[float, str, str]]] = field(default_factory=dict)  # group -> (time, left, right)


def _plain(made: Made, name: str, dst: Path, px: tuple[int, int], paper: tuple[int, int, int]) -> None:
    made.make([name], [dst], ["plain", name, px, paper], lambda: plain_background(dst, px, paper))


TITLE_PAGE = "ab_title.jpg"


def render_generated(plan: BookPlan, work: Work, profile: Profile, cat: Catalog,
                     groups: dict[str, str], made: Made) -> Generated:
    """Full pages made by autobook: the title page, chapter pages (the hero photo cropped to the
    full page, or plain paper in the page colour) and panoramas across two pages."""
    from autobook.ai.focus import known_focus

    px = page_pixels(profile.page_width_mm, profile.page_height_mm, profile.bleed_mm, profile.dpi)
    focus = known_focus(cat)
    gen = Generated()
    dst = work.render / TITLE_PAGE
    _plain(made, TITLE_PAGE, dst, px, rgb(paint(plan.book.background)["bg"]))
    gen.files[TITLE_PAGE] = dst
    gen.title = TITLE_PAGE
    gen.info[TITLE_PAGE] = {"kind": "divider", "style": "plain", "title": plan.book.title,
                            "subtitle": plan.book.subtitle,
                            "date": format_range(_date(plan.book.date_from), _date(plan.book.date_to),
                                                 plan.book.language)}
    missing: list[str] = []
    spread_w = round((2 * profile.page_width_mm + 2 * profile.bleed_mm) / 25.4 * profile.dpi)
    for ch in plan.chapters:
        for p in ch.photos:
            if p.layout != "spread":
                continue
            left, right = f"ab_pano_{p.id}_l.jpg", f"ab_pano_{p.id}_r.jpg"
            halves, crop, at = [work.render / left, work.render / right], plan.book.crops.get(p.id), focus.get(p.id)
            try:
                made.make([left, right], halves, ["spread", made.stamp(p.path), px, spread_w, crop, at],
                          lambda p=p, halves=halves, crop=crop, at=at:
                          spread_halves(p.path, *halves, px, spread_w, crop, at), src=p.path)
            except FileNotFoundError:
                missing.append(p.id)
                continue
            except Exception:  # a broken file must not stop the export: the photo is left out
                log.warning("left out of the book, cannot be read: %s", p.path, exc_info=True)
                continue
            for name in (left, right):
                gen.files[name] = work.render / name
                gen.info[name] = {"kind": "spread"}
            gen.spreads.setdefault(groups[ch.id], []).append((_secs(p.ts), f"{GEN_GROUP}/{left}",
                                                              f"{GEN_GROUP}/{right}"))
    for ch in plan.chapters:
        name = f"ab_div_{ch.id}.jpg"
        dst = work.render / name
        style = ch.divider.style
        paper = rgb(paint(plan.book.page_colors.get(OPENER_PREFIX + ch.id, plan.book.background))["bg"])
        try:
            if style == "hero" and ch.divider.photo and cat.photo(ch.divider.photo):
                src = cat.photo(ch.divider.photo)["path"]
                crop, at = plan.book.crops.get(ch.divider.photo), focus.get(ch.divider.photo)
                made.make([name], [dst], ["hero", made.stamp(src), px, crop, at, OPENER_SHADE],
                          lambda src=src, dst=dst, crop=crop, at=at: hero_crop(src, dst, px, crop, at, OPENER_SHADE),
                          src=src)
            else:
                style = "plain"
                _plain(made, name, dst, px, paper)
        except FileNotFoundError:
            missing.append(ch.divider.photo)
            continue
        except Exception:  # a broken hero file must not stop the export
            log.warning("plain chapter page %r, its photo cannot be read", ch.title, exc_info=True)
            style = "plain"
            _plain(made, name, dst, px, paper)
        gen.files[name] = dst
        gen.dividers.append((groups[ch.id], name))
        gen.info[name] = {"kind": "divider", "style": style, "title": ch.title, "subtitle": ch.subtitle,
                          "date": format_range(_date(ch.date_from), _date(ch.date_to), plan.book.language)}
    if missing:
        raise PhotosMissing(missing)
    return gen


def _date(iso: str):
    from datetime import date

    return date.fromisoformat(iso[:10])


def page_fills(plan: BookPlan, photos: dict[str, dict]) -> dict[str, dict[str, str]]:
    """Fotobuch photo id -> page colours, for pages with their own colour (keyed by their first photo)."""
    fills = {}
    for key, colour in plan.book.page_colors.items():
        if key.startswith(OPENER_PREFIX):
            fills[f"{GEN_GROUP}/ab_div_{key.removeprefix(OPENER_PREFIX)}.jpg"] = paint(colour)
        elif key in photos:
            fills[photos[key]["fid"]] = paint(colour)
    return fills


def photo_crops(plan: BookPlan, photos: dict[str, dict]) -> dict[str, list[float]]:
    """Fotobuch photo id -> where the template cuts it (the cover photo is staged already cut)."""
    return {photos[pid]["fid"]: [round(x, 4), round(y, 4)] for pid, (x, y) in plan.book.crops.items() if pid in photos}


def photo_focus(photos: dict[str, dict], focus: dict[str, tuple[float, float]]) -> dict[str, list[float]]:
    """Fotobuch photo id -> where the faces are (0..1 of the photo), for photos without your own cut."""
    return {photos[pid]["fid"]: list(xy) for pid, xy in focus.items() if pid in photos}


def write_sidecar(project_dir: Path, plan: BookPlan, gen: Generated, extra_end: list[str] | None = None,
                  photos: dict[str, dict] | None = None,
                  focus: dict[str, tuple[float, float]] | None = None) -> None:
    fid = lambda name: f"{GEN_GROUP}/{name}"  # noqa: E731
    dividers = {fid(n): {k: v for k, v in info.items() if k != "kind"}
                for n, info in gen.info.items() if info["kind"] == "divider"}
    full = {fid(n): {"kind": "blank"} for n in extra_end or []}  # no page number on padding pages
    full.update({fid(n): {"kind": "spread"} for n, info in gen.info.items() if info["kind"] == "spread"})
    dates = format_range(_date(plan.book.date_from), _date(plan.book.date_to), plan.book.language)
    side = {
        "style": {"font": "Libertinus Serif", "ink": "#2d3a45", "accent": "#c4502a", "safe_margin_mm": 12},
        "page_numbers": {"enabled": True},
        "frame_mm": FRAME_MM[plan.book.frame],
        "paper": paint(plan.book.background),
        "fills": page_fills(plan, photos or {}),
        "crops": photo_crops(plan, photos or {}),
        "focus": photo_focus(photos or {}, focus or {}),
        "cover": {"title": plan.book.title, "subtitle": plan.book.subtitle, "dates": dates,
                  "back_text": f"{plan.book.title} · {dates}", "scrim": True, **paint(plan.book.cover_color),
                  # black on white as ever, else the colour's own ink
                  "spine_ink": "#000000" if plan.book.cover_color == "white" else paint(plan.book.cover_color)["ink"],
                  "wrap": plan.book.cover_wrap, "spine": plan.book.cover_spine},
        "dividers": dividers,
        "fullpage": full,
    }
    with open(project_dir / "autobook.yaml", "w", encoding="utf-8") as f:
        _yaml().dump(side, f)


def _template() -> str:
    tpl = resources.files("autobook.resources").joinpath("autobook.typ").read_text(encoding="utf-8")
    return tpl.replace("{project_name}", PROJECT)


def install_template(project_dir: Path) -> None:
    (project_dir / f"{PROJECT}.typ").write_text(_template(), encoding="utf-8")


def template_current(project_dir: Path) -> bool:
    """False for a book laid out by an older autobook (it is laid out again to get even pages and colours)."""
    try:
        return (project_dir / f"{PROJECT}.typ").read_text(encoding="utf-8") == _template()
    except OSError:
        return False


# ── export ───────────────────────────────────────────────────────────────────
@dataclass
class ExportResult:
    project_dir: Path
    pdf: Path
    pages: int
    warnings: list[str]
    mode: str  # "fresh" | "update"
    blank_pages: int = 0  # white pages added at the end to reach the printer's minimum page count


def solver_settings(plan: BookPlan, profile: Profile) -> dict[str, object]:
    """Page budget for Fotobuch's page solver (it tends towards page_min, so set it with care)."""
    n = plan.photo_count()
    chapters = len(plan.chapters)
    extra = chapters  # chapter opener pages
    per_page = max(1.0, plan.book.photos_per_page)
    target = max(chapters, round(n / per_page))
    floor = max(chapters, int(profile.print.get("page_count_min", 0) or 0) - extra)
    target = min(n, max(target, floor))  # never more pages than photos
    page_min = min(target, max(floor, round(target * 0.92)))
    return {
        "book_layout_solver.group_max_per_page": 1,
        "book_layout_solver.group_min_photos": 1,
        "book_layout_solver.photos_per_page_min": 1,
        # room above the average, so dense books can still mix big and small photos
        "book_layout_solver.photos_per_page_max": max(profile.photos_per_page_max, math.ceil(per_page) + 1),
        "book_layout_solver.page_target": target,
        "book_layout_solver.page_min": page_min,
        "book_layout_solver.page_max": max(chapters, round(target * 1.15)) + 1,
    }


def export(plan: BookPlan, work: Work, profile: Profile | str | None = None, *, fresh: bool = False,
           fb: Fotobuch | None = None, progress=lambda *a: None, guides: bool | None = None) -> ExportResult:
    """guides: show Fotobuch's PREVIEW watermark and bleed/margin lines in the preview PDF.
    None = off for a new project, unchanged for an update. The release PDF never has them."""
    profile = load_profile(profile or plan.book.profile) if not isinstance(profile, Profile) else profile
    fb = fb or Fotobuch()
    project_dir = work.project_parent / PROJECT
    note = None
    undo_unfinished(work)
    if project_dir.exists() and not fresh:
        before = read_json(work.manifest, {}).get("profile")
        if not before or before == profile.name or _same_pages(before, profile):
            return _update(plan, work, profile, fb, project_dir, progress, guides)
        note = f"new format ({before} -> {profile.name}): laid out from scratch"  # nothing of the old pages fits
    _need_all(plan, work)
    if project_dir.exists():
        if not (project_dir / f"{PROJECT}.yaml").exists():
            raise ExportConflict(f"{project_dir} exists but is not an autobook/Fotobuch project; not deleting it")
    r = _fresh(plan, work, profile, fb, project_dir, progress, bool(guides))
    if note:
        r.warnings.insert(0, note)
    return r


def _same_pages(name: str, profile: Profile) -> bool:
    try:
        return load_profile(name).same_pages(profile)
    except ValueError:  # a profile file that is gone
        return False


def _guide_settings(on: bool) -> dict[str, bool]:
    return {"preview.show_preview_watermark": on, "preview.show_borders": on}


def _stage(plan: BookPlan, work: Work, progress) -> tuple[dict, dict[str, str]]:
    """Stage chapter files. Returns (photos manifest, chapter id -> group)."""
    groups = {ch.id: chapter_group(i, ch) for i, ch in enumerate(plan.chapters, 1)}
    photos: dict[str, dict] = {}
    for ch in plan.chapters:
        used: set[str] = set()
        g = groups[ch.id]
        existing = work.staging / g
        if existing.exists():
            used.update(p.name.lower() for p in existing.iterdir())
        for p in ch.photos:
            if p.layout == "spread":  # drawn by autobook across two pages, not a Fotobuch photo
                continue
            check(progress)
            name = staged_name(p, used)
            link_or_copy(Path(p.path), work.staging / g / name)
            photos[p.id] = {"fid": f"{g}/{name}", "group": g, "file": name, "chapter": ch.id,
                            "weight": p.weight}
    return photos, groups


def _stage_generated(gen: Generated, work: Work, made: Made) -> list[Path]:
    """Put the generated images that are new or changed where Fotobuch takes them from; returns those."""
    gdir = work.staging / GEN_GROUP
    gdir.mkdir(parents=True, exist_ok=True)
    out = []
    for name, src in gen.files.items():
        dst = gdir / name
        if name in made.changed or not dst.exists():
            dst.unlink(missing_ok=True)
            shutil.copy2(src, dst)
            out.append(dst)
    return out


def _sort_keys(plan: BookPlan, groups: dict[str, str]) -> dict[str, str]:
    """Strictly increasing sort keys in book order (theme chapters are not chronological)."""
    keys = [f"{ch.date_from}T00:{i // 60:02d}:{i % 60:02d}+00:00" for i, ch in enumerate(plan.chapters)]
    if any(a >= b for a, b in zip(keys, keys[1:])):
        keys = [f"2000-01-01T00:{i // 60:02d}:{i % 60:02d}+00:00" for i in range(len(plan.chapters))]
    return {groups[ch.id]: k for ch, k in zip(plan.chapters, keys)}


def book_pages(data, plan: BookPlan, photos: dict[str, dict], gen: Generated, profile: Profile,
               seen: frozenset = frozenset(), laid_out: str = "use") -> Book:
    """What paginate needs: the pages per chapter (your own split; else the pages as last laid out;
    else Fotobuch's first split), photo shapes and times, the generated pages and the printer's page rules.
    seen: the pages of the last layout (sets of photo ids): they are kept as they are.
    laid_out: "use" the plan's pages as last laid out, only where they hold "exactly" the chapter's
    photos (a layout from scratch), or "ignore" them (the pages are wanted anew)."""
    cfg = data["config"]["book"]
    files = {str(f["id"]): f for g in data["photos"] for f in g["files"]}
    most = int(data["config"].get("book_layout_solver", {}).get("photos_per_page_max", 6))
    fid_of = {pid: v["fid"] for pid, v in photos.items() if v["fid"] in files}
    pid_of = {fid: pid for pid, fid in fid_of.items()}
    time = {fid: _secs(str(f["timestamp"])) for fid, f in files.items() if f.get("timestamp")}
    known = set(fid_of.values())
    by_group: dict[str, list[list[str]]] = {}
    for page in data["layout"][(1 if (cfg.get("cover") or {}).get("active") else 0):]:
        ids = [str(x) for x in page["photos"] if str(x) in known]
        if ids:
            by_group.setdefault(ids[0].split("/")[0], []).append(ids)
    chapters = []
    for ch, (group, opener) in zip(plan.chapters, gen.dividers):
        mine = [fid_of[p.id] for p in ch.photos if p.id in fid_of]
        held = {i for pg in ch.laid_out or [] for i in pg}
        kept = seen
        if ch.pages:  # your own split: photos that left the chapter drop out
            pages = [[fid_of[i] for i in pg if i in fid_of and fid_of[i] in mine] for pg in ch.pages]
        elif ch.laid_out and (laid_out == "use" or (laid_out == "exactly" and held == {pid_of[f] for f in mine})):
            pages = [[fid_of[i] for i in pg if i in fid_of and fid_of[i] in mine] for pg in ch.laid_out]
            kept = frozenset(frozenset(pg) for pg in ch.laid_out)
        else:
            pages = [[i for i in pg if i in mine] for pg in by_group.get(group, [])]
            if ch.laid_out == []:  # this chapter's pages are wanted anew
                kept = frozenset()
        pages = [pg for pg in pages if pg]
        placed = {i for pg in pages for i in pg}
        for fid in mine:  # new in the chapter: onto the page whose photos are closest in time
            if fid in placed:
                continue
            if pages:
                best = min(pages, key=lambda pg: min(abs(time.get(i, 0) - time.get(fid, 0)) for i in pg))
                best.append(fid)
                best.sort(key=lambda i: time.get(i, 0))
            else:
                pages.append([fid])
        pages = [part for pg in pages for part in _split_full(pg, most)]  # many new photos: more pages
        chapters.append(ChapterPages(group=group, opener=f"{GEN_GROUP}/{opener}", pages=pages,
                                     custom=bool(ch.pages), spreads=gen.spreads.get(group, []),
                                     settled=[frozenset(pid_of[i] for i in pg) in kept for pg in pages]))
    return Book(
        chapters=chapters,
        shape={fid: (f["width_px"] / f["height_px"], float(f.get("area_weight", 1.0))) for fid, f in files.items()},
        time=time,
        box=page_box(cfg, FRAME_MM[plan.book.frame]), gap=float(cfg["gap_mm"]),
        max_per_page=most,
        title=f"{GEN_GROUP}/{gen.title}" if gen.title else None, per_page=plan.book.photos_per_page,
        own_page=frozenset(fid_of[p.id] for p in plan.all_photos() if p.layout == "page" and p.id in fid_of),
        placed=frozenset(fid_of[p.id] for p in plan.all_photos() if p.placed and p.id in fid_of),
        page_step=int(profile.print.get("page_count_step", 1) or 1),
        min_pages=int(profile.print.get("page_count_min", 0) or 0),
        max_pages=int(profile.print.get("page_count_max", 0) or 0))


def _split_full(ids: list[str], most: int) -> list[list[str]]:
    """A page with more photos than a page holds, as several even pages (in order)."""
    n = math.ceil(len(ids) / most)
    size = math.ceil(len(ids) / n)
    return [ids[i:i + size] for i in range(0, len(ids), size)]


@dataclass
class Finished:
    pages: int  # inner pages
    pdf: Path
    blank: int
    manifest: dict  # what the next layout and the previews need: fits, pages, sigs


def _finish(plan, work, profile, fb, project_dir, data, gen, cat, made, warnings, photos, *,
            seen: frozenset = frozenset(), laid_out: str = "use", fits: dict | None = None,
            spaces: list[tuple[list[str], list]] = ()) -> Finished:
    """Decide the pages (paginate), add blank pages only where nothing else works, fill every
    photo page evenly, write the sidecar, build. spaces: the pages before (photos and their slots)."""
    _check_generated(data, gen)
    book = book_pages(data, plan, photos, gen, profile, seen, laid_out)
    res = paginate(book)
    blanks = [f"ab_blank_{i + 1}.jpg" for i in range(sum(p.kind == "blank" for p in res.pages) + res.blanks)]
    if res.blanks:
        inner = len(res.pages)
        warnings.append(f"only {inner} pages: {res.blanks} blank pages added at the end to reach the printer's "
                        f"minimum of {inner + res.blanks} (add photos to fill them)")
    if blanks:  # distinct files: Fotobuch keeps one photo per content hash
        px = page_pixels(profile.page_width_mm, profile.page_height_mm, profile.bleed_mm, profile.dpi)
        paper = rgb(paint(plan.book.background)["bg"])
        for b in blanks:
            gen.files[b] = work.render / b
            _plain(made, b, gen.files[b], px, paper)  # like the photo pages around them
        data = _add_generated(fb, project_dir, data, gen, work, made, blanks)
        _check_generated(data, gen)
    if plan.book.cover_wrap:  # its spine, and with it the whole cover, is as wide as the book is thick
        staged = next((Path(str(f["source"])) for g in data["photos"] if g["group"] == COVER_GROUP
                       for f in g["files"]), None)
        made.changed.discard(COVER_GROUP)
        if staged:
            try:
                stage_cover(plan, work, cat, cover_config(profile, plan), profile.dpi, len(res.pages) + res.blanks,
                            made, staged.name)
            except FileNotFoundError as e:
                raise PhotosMissing([plan.book.cover_photo]) from e
        if COVER_GROUP in made.changed:
            save_state(project_dir, data)
            add_files(fb, project_dir, [staged], "--update")
            data = load_state(project_dir)
    cfg = data["config"]["book"]
    free = iter(f"{GEN_GROUP}/{b}" for b in blanks)
    has_cover = bool((cfg.get("cover") or {}).get("active"))
    pages = data["layout"][:1] if has_cover else []
    for p in res.pages:
        if p.kind == "photos":
            hand = book.placed.intersection(p.ids)
            pages.append({"page": 0, "photos": p.ids, "slots": _spaces_before(p.ids, spaces) if hand else [],
                          "mode": "manual"})
        else:
            pages.append(_full_bleed_page(next(free) if p.kind == "blank" else p.ids[0], cfg))
    pages += [_full_bleed_page(b, cfg) for b in free]
    for i, page in enumerate(pages):
        page["page"] = i
    data["layout"] = pages
    _gen_group_sort_key(data)
    by_fid = {photos[p.id]["fid"]: p for p in plan.all_photos() if p.id in photos}
    uneven, fits = refit_layout(data, FRAME_MM[plan.book.frame], full_page=book.own_page, placed=book.placed,
                                fits=fits, wishes={f: p.size for f, p in by_fid.items() if p.size in SIZE_TARGET},
                                rank={f: p.scores.final for f, p in by_fid.items()})
    if uneven:
        warnings.append(f"{uneven} page(s) would need more than {MAX_TRIM:.0%} of a photo trimmed to fill them: "
                        "they have a little extra space on two sides")
    save_state(project_dir, data)
    _remember(project_dir, data)
    install_template(project_dir)  # books laid out with an older autobook get the current one
    from autobook.ai.focus import known_focus

    write_sidecar(project_dir, plan, gen, blanks, photos, known_focus(cat))
    out = fb.run(["build"], project_dir)
    # "N photo(s) but M slot(s)" is Fotobuch's normal state between `place` and `build`
    warnings += [ln.strip() for ln in out.splitlines() if "WARN" in ln and "slot(s)" not in ln]
    built = read_state(project_dir)
    by_group = {group: ch.id for ch, (group, _) in zip(plan.chapters, gen.dividers)}
    split: dict[str, list] = {ch.id: [] for ch in plan.chapters}
    pid_of = {v["fid"]: pid for pid, v in photos.items()}
    for p in res.pages:
        if p.kind == "photos":
            split[by_group[p.chapter]].append([pid_of[i] for i in p.ids])
    return Finished(inner_page_count(built), project_dir / f"{PROJECT}.pdf", res.blanks,
                    {"fits": fits, "pages": split, "sigs": page_signatures(project_dir, built)})


def _spaces_before(ids: list[str], spaces) -> list:
    """The slots of the page these photos were on before one was swapped: the page with as many photos
    that has the most of them at the same place (or the same photos in another order)."""
    best, most = [], 0
    for was, slots in spaces:
        if len(was) == len(ids) and len(slots) == len(ids):
            same = len(ids) if set(was) == set(ids) else sum(a == b for a, b in zip(was, ids))
            if same > most:
                best, most = slots, same
    return [dict(s) for s in best]


def _add_generated(fb, project_dir, data, gen: Generated, work: Work, made: Made, names: list[str] | None = None):
    """Give Fotobuch the generated images that are new or changed. Saves and reloads the project when needed."""
    known = {str(f["id"]) for g in data["photos"] for f in g["files"]}
    changed = _stage_generated(gen, work, made)
    missing = [work.staging / GEN_GROUP / n for n in (names or gen.files) if f"{GEN_GROUP}/{n}" not in known]
    todo = list(dict.fromkeys(changed + missing))
    if not todo:
        return data
    save_state(project_dir, data)
    add_files(fb, project_dir, todo, "--update")
    return load_state(project_dir)


def _check_generated(data, gen: Generated) -> None:
    known = {str(f["id"]) for g in data["photos"] for f in g["files"]}
    missing = [n for n in gen.files if f"{GEN_GROUP}/{n}" not in known]
    if missing:
        raise FotobuchError(f"fotobuch did not import generated pages: {', '.join(missing)}")


def _gen_group_sort_key(data) -> None:
    for g in data["photos"]:
        if g["group"] == GEN_GROUP:
            g["sort_key"] = GEN_SORT_KEY
        if g["group"] == COVER_GROUP:
            g["sort_key"] = COVER_SORT_KEY
    data["photos"].sort(key=lambda g: str(g["sort_key"]))


def _fresh(plan, work, profile, fb, project_dir, progress, guides: bool, laid_out: str = "ignore") -> ExportResult:
    """Lay the whole book out. The layout there is steps aside meanwhile and comes back when this is stopped or
    fails."""
    try:
        _step_aside(work)
        with fb.may_stop(progress):
            return _new_project(plan, work, profile, fb, project_dir, progress, guides, laid_out)
    except BaseException:
        try:
            undo_unfinished(work)
        except OSError:  # a file is open: the next layout begins with this
            log.warning("cannot bring back the old layout of %s yet", work.root.name, exc_info=True)
        raise


def _layout_dirs(work: Work) -> dict[str, Path]:
    return {"project": work.project_parent / PROJECT, "staging": work.staging}


def _originals(work: Work) -> list[str]:
    cat = Catalog(work.catalog)
    try:
        return [r["path"] for r in cat.photos(active_only=False)]
    finally:
        cat.close()


def _step_aside(work: Work) -> None:
    before = work.root / BEFORE
    before.mkdir()
    dirs = _layout_dirs(work)
    write_json(before / "was.json", [name for name, d in dirs.items() if d.exists()])
    if work.manifest.exists():
        shutil.copy2(work.manifest, before / work.manifest.name)
    for name, d in dirs.items():
        if d.exists():
            replace(d, before / name)


def _let_go(work: Work) -> None:
    """The new layout is complete: the old one goes."""
    replace(work.root / BEFORE, work.root / f"{DROPPED}{secrets.token_hex(4)}")  # at once: it cannot come back now
    for old in work.root.glob(f"{DROPPED}*"):
        try:
            remove_tree(old, _originals(work))
        except OSError as e:  # a file of it is open: the next layout tries again
            log.warning("cannot remove the old layout of %s yet: %s", work.root.name, e)


def undo_unfinished(work: Work) -> None:
    """Bring back the layout that stepped aside for one that was not finished (stopped, failed, or autobook was
    closed). Can itself be interrupted and done again."""
    before = work.root / BEFORE
    if not before.exists():
        return
    was = read_json(before / "was.json")
    if was is not None:  # else nothing had been moved yet
        originals = _originals(work)
        for name, d in _layout_dirs(work).items():
            if (before / name).exists():
                remove_tree(d, originals)
                replace(before / name, d)
            elif name not in was:  # the first layout: there was nothing
                remove_tree(d, originals)
        if (before / work.manifest.name).exists():
            replace(before / work.manifest.name, work.manifest)
        elif "project" not in was:
            work.manifest.unlink(missing_ok=True)
    remove_tree(before)


def _new_project(plan, work, profile, fb, project_dir, progress, guides: bool, laid_out: str) -> ExportResult:
    work.project_parent.mkdir(parents=True, exist_ok=True)
    cat = Catalog(work.catalog)
    warnings: list[str] = []
    made = Made(work)
    try:
        progress("stage", 0, 1)
        photos, groups = _stage(plan, work, progress)
        cover_cfg = cover_config(profile, plan)
        about = int(profile.print.get("page_count_min", 0) or 0)  # _finish makes it fit the real page count
        cover = stage_cover(plan, work, cat, cover_cfg, profile.dpi, about, made) if profile.cover_enabled else {}
        progress("render", 0, 1)
        gen = render_generated(plan, work, profile, cat, groups, made)
        args = ["project", "new", PROJECT, "--width", profile.page_width_mm, "--height", profile.page_height_mm,
                "--bleed", profile.bleed_mm, "--margin-mm", profile.margin_mm,
                "--parent-dir", work.project_parent, "--quiet"]
        use_cover = bool(cover)
        if use_cover:
            args += ["--with-cover", "--cover-width", cover_cfg["front_back_width_mm"],
                     "--cover-height", cover_cfg["height_mm"]]
            args += (["--spine-mm", cover_cfg["spine_width_mm"]] if cover_cfg["spine_mode"] == "fixed"
                     else ["--spine-grow-per-10-pages-mm", cover_cfg["spine_mm_per_10_pages"]])
        progress("fotobuch", 0, 4)
        fb.run(args, work.project_parent)
        install_template(project_dir)
        write_sidecar(project_dir, plan, gen)  # minimal sidecar so previews compile
        settings: dict[str, object] = {"book.gap_mm": profile.gap_mm, "book.dpi": profile.dpi,
                                       "preview.show_slot_info": False, **_guide_settings(guides)}
        if use_cover:
            settings["book.cover.mode"] = cover_cfg["mode"]
        settings.update(solver_settings(plan, profile))
        for k, v in settings.items():
            fb.run(["config", "set", k, str(v).lower() if isinstance(v, bool) else str(v)], project_dir)
        add_dirs = ([work.staging / COVER_GROUP] if use_cover else []) + \
                   [work.staging / groups[ch.id] for ch in plan.chapters if ch.photos]
        fb.run(["add", "--allow-duplicates", *add_dirs], project_dir)
        data = load_state(project_dir)
        keys = _sort_keys(plan, groups)
        if use_cover:
            keys[COVER_GROUP] = COVER_SORT_KEY
            data["config"]["book"]["cover"].update(cover_cfg)
        apply_order_and_weights(data, keys, {v["fid"]: v["weight"] for v in photos.values()})
        data["config"]["book"]["title"] = str(plan.book.title)  # spine text; YAML keeps it a string
        save_state(project_dir, data)
        progress("fotobuch", 1, 4)
        fb.run(["build"], project_dir)  # first build: solver lays out all chapters
        data = _add_generated(fb, project_dir, load_state(project_dir), gen, work, made)
        progress("fotobuch", 2, 4)
        done = _finish(plan, work, profile, fb, project_dir, data, gen, cat, made, warnings, photos,
                       laid_out=laid_out)
        progress("fotobuch", 4, 4)
        manifest = {"project_dir": str(project_dir), "profile": profile.name, "fotobuch": fb.version(),
                    "chapters": [{"id": ch.id, "group": groups[ch.id]} for ch in plan.chapters],
                    "photos": photos, "cover": cover, "project_sha": project_sha(project_dir), **done.manifest}
        with unstoppable(progress):
            write_json(work.manifest, manifest, indent=2)
            _let_go(work)
            made.save()  # not before: it says what is in this project, not in the old one
        return ExportResult(project_dir, done.pdf, done.pages, warnings, "fresh", done.blank)
    finally:
        cat.close()


def _update(plan, work, profile, fb, project_dir, progress, guides: bool | None = None) -> ExportResult:
    """Apply plan changes to an existing project. Pages whose photos did not change stay as they are."""
    if not work.manifest.exists():
        raise ExportConflict("project exists but export_manifest.json is missing; use --fresh")
    old = json.loads(work.manifest.read_text(encoding="utf-8"))
    untouched = old.get("project_sha") == project_sha(project_dir)
    new_chapters = {c["id"] for c in old["chapters"]} != {c.id for c in plan.chapters}  # a new order alone is fine
    if new_chapters and not untouched:
        raise ExportConflict("the chapter structure changed; re-export with --fresh "
                             "(manual layout edits in Fotobuch will be lost)")
    if old.get("profile") != profile.name and not _same_pages(old.get("profile", ""), profile):
        raise ExportConflict(f"profile changed ({old.get('profile')} -> {profile.name}); use --fresh")
    cover_changed = old.get("cover", {}).get("plan_id") != plan.book.cover_photo
    if cover_changed and not (old.get("cover") and plan.book.cover_photo):
        raise ExportConflict("the book gained or lost its cover photo; use --fresh")
    new_ids = {p.id for p in plan.all_photos() if p.layout != "spread"}
    changes = len(new_ids ^ set(old["photos"]))
    if untouched and (new_chapters or changes > max(BIG_CHANGE_MIN, BIG_CHANGE_SHARE * len(new_ids))):
        # nothing done by hand to lose and a lot to change: a new layout is faster and better balanced. Chapters
        # with the same photos keep their pages
        if guides is None:
            guides = bool(read_state(project_dir)["config"].get("preview", {}).get("show_borders", False))
        _need_all(plan, work)
        r = _fresh(plan, work, profile, fb, project_dir, progress, guides, laid_out="exactly")
        what = "the chapters changed" if new_chapters else f"{changes} photos changed"
        r.warnings.insert(0, f"{what} and the layout had no manual edits: laid out from scratch")
        return r
    groups = {c["id"]: c["group"] for c in old["chapters"]}
    old_photos: dict[str, dict] = old["photos"]
    data = load_state(project_dir)
    plan_of = {v["fid"]: pid for pid, v in old_photos.items()}
    spaces = [([str(x) for x in page["photos"]], page.get("slots") or []) for page in data["layout"]]
    seen = frozenset(frozenset(plan_of[str(x)] for x in page["photos"]) for page in data["layout"]
                     if page["photos"] and all(str(x) in plan_of for x in page["photos"]))
    cover_cfg = cover_config(profile, plan)
    book_cfg = data["config"]["book"]
    book_cfg.update(gap_mm=profile.gap_mm, dpi=profile.dpi)  # the same pages may come from another printer's profile
    book_cfg["title"] = str(plan.book.title)
    if (book_cfg.get("cover") or {}).get("active"):
        book_cfg["cover"].update(cover_cfg)  # `build` lays the cover out again when its size changed
    if guides is not None:
        for k, v in _guide_settings(guides).items():
            section, key = k.split(".")
            data["config"].setdefault(section, {})[key] = v
    old["profile"] = profile.name
    cat = Catalog(work.catalog)
    warnings: list[str] = []
    made = Made(work)
    try:
        renewed: list[Path] = []  # same file name, new content: Fotobuch re-reads it and keeps the layout
        gone: list[str] = []  # originals that are needed now and are not there
        if old.get("cover"):
            staged = work.staging / old["cover"]["fid"]
            try:
                stage_cover(plan, work, cat, cover_cfg, profile.dpi, inner_page_count(data), made, staged.name)
            except FileNotFoundError:
                gone.append(plan.book.cover_photo)
            if COVER_GROUP in made.changed:
                renewed.append(staged)
            if cover_changed:
                old["cover"]["plan_id"] = plan.book.cover_photo
                warnings.append("cover photo replaced")
        # a photo moved to another chapter leaves its old chapter's group and comes back in the new one
        chapter_of = {p.id: ch.id for ch in plan.chapters for p in ch.photos}
        stays = {k for k, v in old_photos.items() if k in new_ids and v.get("chapter") == chapter_of.get(k)}
        removed = {v["fid"] for k, v in old_photos.items() if k not in stays}
        _take_out(data, removed)
        photos = {k: v for k, v in old_photos.items() if k in stays}
        added: list[Path] = []
        for ch in plan.chapters:
            g = groups[ch.id]
            used = {v["file"].lower() for v in photos.values() if v["group"] == g}
            for p in ch.photos:
                if p.layout == "spread":
                    continue
                if p.id in photos:
                    photos[p.id]["weight"] = p.weight
                    continue
                if not os.path.isfile(p.path):
                    gone.append(p.id)
                    continue
                name = staged_name(p, used)
                link_or_copy(Path(p.path), work.staging / g / name)
                photos[p.id] = {"fid": f"{g}/{name}", "group": g, "file": name, "chapter": ch.id,
                                "weight": p.weight}
                added.append(work.staging / g / name)
        try:
            gen = render_generated(plan, work, profile, cat, groups, made)
        except PhotosMissing as e:
            gone += e.ids
        if gone:  # nothing in the project has changed yet
            raise PhotosMissing(list(dict.fromkeys(gone)))
        with unstoppable(progress):
            if added or renewed:
                save_state(project_dir, data)
                add_files(fb, project_dir, added, "--allow-duplicates")
                add_files(fb, project_dir, renewed, "--update")
                data = load_state(project_dir)
            data = _add_generated(fb, project_dir, data, gen, work, made)
            # chapters moved by hand: the groups follow the plan's order (the pages are laid out in it anyway)
            apply_order_and_weights(data, _sort_keys(plan, groups), {v["fid"]: v["weight"] for v in photos.values()})
            done = _finish(plan, work, profile, fb, project_dir, data, gen, cat, made, warnings, photos, seen=seen,
                           fits=old.get("fits"), spaces=spaces)
            old.update(done.manifest)
            old["photos"] = photos
            old["chapters"] = [{"id": ch.id, "group": groups[ch.id]} for ch in plan.chapters]
            # edited in Fotobuch once: that stays known until a fresh layout, or a later update would throw it away
            old["project_sha"] = project_sha(project_dir) if untouched else None
            made.save()
            write_json(work.manifest, old, indent=2)
        warnings.insert(0, f"update: {len(added)} added, {len(removed)} removed")
        return ExportResult(project_dir, done.pdf, done.pages, warnings, "update", done.blank)
    finally:
        cat.close()


def _take_out(data, fids: set[str]) -> None:
    """Take photos out of the project: their entries and their places on the pages."""
    if not fids:
        return
    for g in data["photos"]:
        g["files"][:] = [f for f in g["files"] if str(f["id"]) not in fids]
    data["photos"][:] = [g for g in data["photos"] if g["files"]]
    for page in data["layout"]:
        keep = [k for k, x in enumerate(page["photos"]) if str(x) not in fids]
        if len(keep) < len(page["photos"]):
            slots = page.get("slots") or []
            page["photos"] = [page["photos"][k] for k in keep]
            page["slots"] = [slots[k] for k in keep if k < len(slots)]
    data["layout"][:] = [p for p in data["layout"] if p["photos"]]
    for i, page in enumerate(data["layout"]):
        page["page"] = i


def _secs(ts: str) -> float:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")[:19]).timestamp()


def fix_dividers(work: Work, fb: Fotobuch | None = None) -> list[str]:
    """Put the title page, chapter pages and panoramas back in place after a manual
    `fotobuch rebuild --all`: an update lays out the pages again and keeps the rest."""
    warnings = export(BookPlan.load(work.plan), work, fb=fb).warnings
    manifest = json.loads(work.manifest.read_text(encoding="utf-8"))
    manifest["project_sha"] = None  # edited in Fotobuch: big changes patch instead of starting over
    write_json(work.manifest, manifest, indent=2)
    return warnings
