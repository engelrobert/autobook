"""Writing the files of a book so that a crash, a full disk or a power cut never leaves half a file.

The new content goes into a temporary file next to the old one, which then takes its place in one
step: there is always either the old version or the new one.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import stat
import time
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

log = logging.getLogger("autobook.files")

RETRY_S = 2.0  # how long to wait for another reader on Windows


def replace(tmp: Path, path: Path) -> None:
    """tmp takes the place of path. Windows refuses that while someone reads the old file (another
    request, a virus scanner): that takes a moment, so it is tried again for a while."""
    until = time.monotonic() + RETRY_S
    while True:
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if time.monotonic() > until:
                raise
            time.sleep(0.02)


def write_text(path: Path, text: str) -> None:
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")  # its own name: two writers never share it
    try:
        with open(tmp, "x", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())  # on the disk before it takes the old one's place
        replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def write_json(path: Path, data, indent: int | None = 1) -> None:
    write_text(path, json.dumps(data, indent=indent, ensure_ascii=False))


_told: set[tuple] = set()


def warn_once(logger: logging.Logger, message: str, *args) -> None:
    """The shelf reads every book again and again: the same problem goes into the log only once."""
    if (message, *map(str, args)) not in _told:
        _told.add((message, *map(str, args)))
        logger.warning(message, *args)


def read_json(path: Path, default=None):
    """For files that can be made again: a missing one gives the default, and so does a damaged one (left
    by an older version or a failing disk), with a line in the log. Never read a plan like this: a damaged
    plan is not the same as no plan."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except ValueError as e:
        warn_once(log, "cannot read %s: %s", path, e)
        return default


def set_aside(path: Path) -> Path:
    """Keep a file that cannot be read under another name (never deleted: someone may still save it)."""
    kept = path.with_name(f"{path.stem}.damaged-{datetime.now():%Y%m%d-%H%M%S-%f}{path.suffix}")
    replace(path, kept)
    return kept


def remove_tree(folder: Path, originals: Iterable[str] = ()) -> None:
    """Delete a folder with its content. Windows refuses to delete read-only files (Git makes its objects
    read-only), so those are made writable first. A staged photo is a link to the original and shares that
    mark with it: originals says where those are, so that they get it back."""
    where: dict[tuple, str] = {}

    def writable_and_retry(func, path, exc):
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return
        if st.st_mode & stat.S_IWRITE:
            raise exc
        if st.st_nlink > 1 and not where:
            for p in originals:
                try:
                    o = os.stat(p)
                    where[(o.st_dev, o.st_ino)] = p
                except OSError:
                    continue
        os.chmod(path, stat.S_IWRITE)
        func(path)
        if original := where.get((st.st_dev, st.st_ino)):
            os.chmod(original, stat.S_IMODE(st.st_mode))

    if folder.exists():
        shutil.rmtree(folder, onexc=writable_and_retry)
