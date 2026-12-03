"""Undo across restarts: the last versions of the book plan, each with the name of the change that
followed. The versions are files in plan_history; undo.json lists those Undo can go back to."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

from autobook.plan.models import BookPlan

STEPS = 50  # how far Undo goes back
FILES = 80  # plan versions kept on disk (the oldest one, the selection before any change, always stays)
INDEX = "undo.json"


def signature(plan: BookPlan) -> str:
    """The same for plans that say the same; how the pages were last laid out does not count."""
    data = plan.model_dump(mode="json", exclude={"created": True, "chapters": {"__all__": {"laid_out"}}})
    return hashlib.sha1(json.dumps(data, sort_keys=True).encode()).hexdigest()


def steps(folder: Path) -> list[dict]:
    """The versions Undo can go back to, newest first: [{id, label, time}]. label: the change made after it."""
    return [{k: e[k] for k in ("id", "label", "time")} for e in reversed(_read(folder))]


def version(folder: Path, entry: str) -> dict | None:
    if not any(e["id"] == entry for e in _read(folder)):
        return None
    f = folder / f"plan-{entry}.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None


def push(folder: Path, before: dict, label: str) -> None:
    """Keep the version before a change (the plan as a dict) under the name of that change."""
    folder.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    entry = now.strftime("%Y%m%d-%H%M%S-%f")
    (folder / f"plan-{entry}.json").write_text(json.dumps(before, indent=1, ensure_ascii=False), encoding="utf-8")
    entries = [*_read(folder), {"id": entry, "label": label[:120], "time": now.isoformat(timespec="seconds"),
                                "sig": signature(BookPlan.model_validate(before))}][-STEPS:]
    _write(folder, entries)
    files = sorted(folder.glob("plan-*.json"))
    listed = {f"plan-{e['id']}.json" for e in entries}
    for f in files[1:-FILES]:
        if f.name not in listed:
            f.unlink()


def back_to(folder: Path, plan: BookPlan) -> None:
    """The plan was set back to an earlier version: that version and the ones after it leave the list."""
    sig, entries = signature(plan), _read(folder)
    for k in range(len(entries) - 1, -1, -1):
        if entries[k]["sig"] == sig:
            _write(folder, entries[:k])
            return


def clear(folder: Path) -> None:
    """A new selection: Undo starts anew (the old versions stay on disk)."""
    (folder / INDEX).unlink(missing_ok=True)


def _read(folder: Path) -> list[dict]:
    try:
        entries = json.loads((folder / INDEX).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [e for e in entries if (folder / f"plan-{e['id']}.json").exists()]


def _write(folder: Path, entries: list[dict]) -> None:
    tmp = folder / f"{INDEX}.tmp"
    tmp.write_text(json.dumps(entries, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(folder / INDEX)
