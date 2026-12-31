"""The release build downloads only fixed versions, and the places that name one agree."""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = {p.name: p.read_text(encoding="utf-8") for p in (ROOT / ".github/workflows").glob("*.yml")}


def test_actions_are_pinned_to_a_commit():
    uses = [(name, u) for name, text in WORKFLOWS.items() for u in re.findall(r"uses: *(.+)", text)]
    assert uses
    loose = [x for x in uses if not re.fullmatch(r"[\w./-]+@[0-9a-f]{40} +# v[\d.]+", x[1].strip())]
    assert not loose


def test_every_workflow_uses_the_same_uv():
    found = {name: re.findall(r'^ +version: "([\d.]+)"', text, re.M) for name, text in WORKFLOWS.items()}
    assert all(len(v) == text.count("astral-sh/setup-uv@") for v, text in zip(found.values(), WORKFLOWS.values()))
    assert len({v for vs in found.values() for v in vs}) == 1, found


def test_fotobuch_matches_the_page_template():
    pin = json.loads((ROOT / "packaging/fotobuch.json").read_text(encoding="utf-8"))
    assert (ROOT / f"src/autobook/resources/fotobuch-upstream-{pin['version']}.typ").is_file()
    assert all(re.fullmatch(r"[0-9a-f]{64}", h) for h in pin["sha256"].values())


def test_python_is_an_exact_version():
    assert re.fullmatch(r"3\.\d+\.\d+", (ROOT / ".python-version").read_text(encoding="utf-8").strip())
