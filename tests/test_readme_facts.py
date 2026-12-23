"""The README's "What is actually here" table may not state a figure the codebase disagrees with.

Its endpoint and test counts were typed by hand and went stale three times before the
landing page got a guard of its own (tests/test_landing_facts.py); the README did not, and
by December 2026 it still said 125 endpoints over 44 models and 1,472 tests against 173,
53 and 3,194. These are the same figures, so they are held to the same rules: a count of
something the code defines exactly is stated exactly, and a count that grows with every
change is a floor that may never overclaim and may not sink below 85% of the real figure.
"""
import pathlib
import re

import pytest

from tests.test_landing_facts import _actual_operations, _as_int

README = pathlib.Path("README.md")


def _row(label: str) -> str:
    m = re.search(rf"^\| {re.escape(label)} \| (.+?) \|\s*$", README.read_text(), re.M)
    assert m, f"the README table has no '{label}' row; if it was renamed, update this test"
    return m.group(1)


def _floor_holds(claimed: int, actual: int, what: str):
    assert claimed <= actual, f"the README claims {claimed} {what}; there are {actual}"
    assert claimed >= actual * 0.85, (
        f"the README's floor of {claimed} {what} is well below the real {actual}; round "
        f"it up")


def test_the_framework_row_matches_the_registry():
    from collections import Counter

    from app.reports.framework_guidance import FRAMEWORKS
    entries = list(FRAMEWORKS.values()) if isinstance(FRAMEWORKS, dict) else FRAMEWORKS
    by = Counter(f["platform_support"] for f in entries)
    assert _row("Framework registry") == (
        f"{len(entries)} entries — {by['built']} `built`, {by['partial']} `partial`, "
        f"{by['reference']} `reference`")


def test_the_api_row_states_the_real_endpoint_and_model_counts():
    from app.database import Base
    m = re.fullmatch(r"([\d,]+) endpoints over ([\d,]+) ORM models", _row("API"))
    assert m, "the API row no longer reads '<n> endpoints over <m> ORM models'"
    assert _as_int(m.group(1)) == _actual_operations()
    assert _as_int(m.group(2)) == len(list(Base.registry.mappers))


def test_the_engine_row_is_a_floor_that_holds():
    m = re.fullmatch(r"([\d,]+)\+ lines of Python across ([\d,]+)\+ modules", _row("Engine"))
    assert m, "the Engine row no longer reads '<n>+ lines of Python across <m>+ modules'"
    modules = sorted(pathlib.Path("app").rglob("*.py"))
    lines = sum(len(p.read_text().splitlines()) for p in modules)
    _floor_holds(_as_int(m.group(1)), lines, "lines")
    _floor_holds(_as_int(m.group(2)), len(modules), "modules")


# Each place the README says a run freezes who added the crosswalk rows a hop rested on.
FROZEN_ROW_CLAIMS = (
    "who added each row that answered it",
    "who added each crosswalk row a line's hop resolved through onto that hop",
)


def test_each_claim_that_a_run_freezes_who_added_each_row_states_the_cap():
    """A run freezes who added at most MAX_FROZEN_ROWS_PER_HOP rows per hop; any beyond
    count as no actor recorded, and the line and the evidence pack say so. A claim of
    "each row" with no cap overstates what a filed run records about a wide mapping."""
    from app.services.attribution_crosswalk import MAX_FROZEN_ROWS_PER_HOP
    text = " ".join(README.read_text().split())
    for claim in FROZEN_ROW_CLAIMS:
        assert text.count(claim) == 1, (
            f"the README no longer says {claim!r} once; if it was reworded, update this test")
        after = text[text.index(claim) + len(claim):]
        m = re.match(r", up to ([\d,]+) rows per hop\b(.{0,120})", after)
        assert m, f"{claim!r} is not followed by the cap: {after[:120]!r}"
        assert _as_int(m.group(1)) == MAX_FROZEN_ROWS_PER_HOP, m.group(0)
        assert "no actor recorded" in m.group(2) and "say so" in m.group(2), m.group(0)


def test_the_tests_row_is_a_floor_that_holds(request):
    collected = len(request.session.items)
    if collected < 100:
        pytest.skip(f"only {collected} tests collected — run the full suite to check this")
    m = re.match(r"([\d,]+)\+,", _row("Tests"))
    assert m, "the Tests row no longer starts with a '<n>+,' floor"
    _floor_holds(_as_int(m.group(1)), collected, "tests")
