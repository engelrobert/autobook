"""What each page of the laid-out book depends on, so a page that did not change is not drawn again."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from ruamel.yaml import YAML


MADE = ("00_cover", "zz_autobook")  # groups of images made by autobook (as in export/fotobuch.py)


def page_signatures(project_dir: Path, data) -> list[str]:
    """One signature per page in PDF order: the same signature means the same picture.
    data: the Fotobuch project (book.yaml) as loaded; the rest is read from the project folder."""
    side_file = project_dir / "autobook.yaml"
    side = YAML(typ="safe").load(side_file.read_text(encoding="utf-8")) if side_file.exists() else {}
    template = (project_dir / "book.typ").read_bytes() if (project_dir / "book.typ").exists() else b""
    cfg, preview = data["config"]["book"], data["config"].get("preview") or {}
    cover = cfg.get("cover") or {}
    files = {str(f["id"]): (_stamp(str(f["source"]), str(g["group"]) in MADE), int(f["width_px"]), int(f["height_px"]))
             for g in data["photos"] for f in g["files"]}
    book = [hashlib.sha1(template).hexdigest(), _plain({k: v for k, v in cfg.items() if k not in ("cover", "title")}),
            _plain(preview), side.get("style"), side.get("page_numbers"), side.get("frame_mm"), side.get("paper")]
    part = {k: side.get(k) or {} for k in ("crops", "focus", "fills", "dividers", "fullpage")}
    has_cover = bool(cover.get("active"))
    out = []
    for i, page in enumerate(data["layout"]):
        ids = [str(x) for x in page["photos"]]
        what = [book, ids, [[float(s[k]) for k in ("x_mm", "y_mm", "width_mm", "height_mm")]
                            for s in page.get("slots") or []],
                [[files.get(x), *(v.get(x) for v in part.values())] for x in ids]]
        if has_cover and i == 0:  # its spine grows with the page count
            what += [_plain(cover), str(cfg.get("title")), side.get("cover"),
                     len(data["layout"])]
        else:
            what.append(i)  # the page number, and which side it is on
        out.append(hashlib.sha1(json.dumps(what, sort_keys=True, default=str).encode()).hexdigest()[:20])
    return out


def _stamp(path: str, made: bool) -> list:
    """Time and size of a photo, the content of an image made by autobook (made again, it is the same
    picture with a new time). Not Fotobuch's hash: `add --update` leaves it as it was."""
    try:
        if made:
            return [hashlib.sha1(Path(path).read_bytes()).hexdigest()]
        st = os.stat(path)
        return [st.st_mtime_ns, st.st_size]
    except OSError:
        return []


def _plain(v):
    """Settings independent of how they were written (4 and 4.0 are the same)."""
    if isinstance(v, dict):
        return {str(k): _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    if isinstance(v, bool) or v is None:
        return v
    return round(float(v), 4) if isinstance(v, (int, float)) else str(v)
