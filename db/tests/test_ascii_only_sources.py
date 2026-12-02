"""Guard test: db SQL and Python sources must be pure ASCII.

Non-ASCII characters in comments and docstrings (em dashes, arrows, the
section sign, byte-order marks) render inconsistently across editors,
terminals, and diff tools, and trip Snowflake clients that assume a
single-byte encoding. Keep the DDL and Snowpark sources ASCII-only.
"""

from pathlib import Path

import pytest


DB_ROOT = Path(__file__).resolve().parent.parent
SCANNED_DIRS = ("schema", "migrations", "admin", "snowpark", "tests")
SCANNED_SUFFIXES = (".sql", ".py")


def _iter_source_files():
    for directory in SCANNED_DIRS:
        base = DB_ROOT / directory
        if not base.exists():
            continue
        for path in base.rglob("*"):
            if path.suffix in SCANNED_SUFFIXES and "__pycache__" not in path.parts:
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
