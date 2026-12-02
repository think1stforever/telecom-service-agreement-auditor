"""Guard test: function-app Python sources must be pure ASCII.

Non-ASCII characters in comments and docstrings (em dashes, smart quotes,
byte-order marks) render inconsistently across editors, terminals, and diff
tools and add review noise. Keep the function-app sources ASCII-only.
"""

from pathlib import Path

import pytest


APP_ROOT = Path(__file__).resolve().parent.parent
SCANNED_DIRS = ("src", "tests")


def _iter_source_files():
    for directory in SCANNED_DIRS:
        base = APP_ROOT / directory
        if not base.exists():
            continue
        for path in base.rglob("*.py"):
            if "__pycache__" not in path.parts:
                yield path


def _non_ascii_locations(path: Path):
    locations = []
    text = path.read_text(encoding="utf-8")
    for line_number, line in enumerate(text.splitlines(), start=1):
        offenders = {char for char in line if ord(char) > 127}
        if offenders:
            rendered = " ".join(sorted(f"U+{ord(char):04X}" for char in offenders))
            locations.append(f"{path}:{line_number}: {rendered}")
    return locations


@pytest.mark.parametrize("path", list(_iter_source_files()), ids=str)
def test_source_file_is_ascii_only(path: Path):
    offenders = _non_ascii_locations(path)
    assert not offenders, "Non-ASCII characters found:\n" + "\n".join(offenders)
