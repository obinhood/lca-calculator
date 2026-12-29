"""Positive controls and consumers for the unavailable report's certificates block.

The block is only ADDED (tests/test_hourly_unavailable_certificates): every key and value
an unavailable payload carried on main (b502686) is pinned here and must be unchanged,
and the available path must publish exactly what it did. Every renderer is run over each
shape of the new block, and the catalogue says what the report now does.
"""
import csv
import io
import math

import pytest

from app.models import HourlyLoad, ReportingPeriod
from app.services.hourly_scope2 import match
from tests.green_button_util import api_env
from tests.test_hourly_unavailable_certificates import (
    DATED, H, HALF, NO_WINDOW, WINDOW, _alter, _cert, _mixed, _org_period,
    _register_two, _report, _scenario,
)


@pytest.fixture
def env():
    yield from api_env()


# --- positive controls -------------------------------------------------------------------

AMBIGUOUS_REASON = (
    "every hour of load data in this period is withheld as ambiguous (see "
    "ambiguous_load); nothing can be scored until each meter-hour is stored once, on "
    "the hour, under one id — and two different meters whose ids may be rewrites "
    "of each other are renamed apart")


def _pinned(reason, period):
    """Every key and value each unavailable payload carried on main (b502686)."""
    loads = {"malformed_load_rows": 0, "malformed_load": [], "ambiguous_hours": 0,
             "ambiguous_load": []}
    return {
        "not_found": {"available": False,
                      "reason": "reporting period 999999 not found for this organisation"},
        "no_dates": {"available": False, "period_id": period,
                     "reason": "the reporting period has no usable start/end date; "
                               "hourly matching cannot be scoped without one"},
        "no_load": {"available": False, "period_id": period,
                    "reason": "no hourly load data for this period; an hourly Scope 2 "
                              "figure cannot be derived from annual consumption.",
                    **loads},
        "unreadable": {"available": False, "period_id": period,
                       "reason": "no readable hourly load data for this period; 1 stored "
                                 "load row(s) have an hour_start that cannot be read and "
                                 "may belong to it (see malformed_load).",
                       **loads, "malformed_load_rows": 1,
                       "malformed_load": [{"id": 1, "metering_point": "m",
                                           "stored_as": "not-a-date", "kwh": 50.0}]},
        "ambiguous": {"available": False, "period_id": period,
                      "reason": AMBIGUOUS_REASON, **loads, "ambiguous_hours": 1,
                      "ambiguous_load": [{
                          "hour": H[3], "metering_point": "m", "ids": [1, 2],
                          "stored_as": [H[3], H[3] + "Z"], "kwh": [100.0, 100.0],
                          "reason": "this meter-hour is stored more than once (see "
                                    "stored_as); summing the rows would double count "
                                    "and choosing one would be a guess"}]},
    }[reason]


# Added after the pin, by the meter register (tests/test_hourly_unavailable_register): the
# meter set's label, and with a period window the register block. Only ever ADDED, after
# the pinned keys; with no register every pinned value, the reason included, is unchanged.
REGISTER_KEYS = {"meter_set", "meter_set_note", "hour_coverage"}
# Which figures, if any, were too large for a double (hourly_finite, s2h-v2): every report
# carries it, so it is only ever ADDED, after the pinned keys, and empty here.
FINITE_KEYS = {"figures_not_finite"}


@pytest.mark.parametrize("reason", WINDOW + NO_WINDOW)
def test_every_existing_key_of_an_unavailable_payload_is_unchanged(env, reason):
    """Passes on main and on the fix alike: the block is only added."""
    client, hdr, period, _ = env
    _register_two(client, hdr)
    asked = _scenario(client, hdr, period, reason)
    body = _report(client, hdr, asked)
    assert {k: v for k, v in body.items() if k != "certificates"
            and k not in REGISTER_KEYS | FINITE_KEYS} == _pinned(reason, asked)
    assert list(body)[:len(_pinned(reason, asked))] == list(_pinned(reason, asked))
    added = set(body) - set(_pinned(reason, asked)) - {"certificates"} - FINITE_KEYS
    assert body["figures_not_finite"] == {"count": 0, "figures": [], "hour_rows": 0,
                                          "hours": [], "reason": None}
    if reason in NO_WINDOW:
        # No hours to scope: the label alone, null (tests/test_hourly_unavailable_register).
        assert added == {"meter_set", "meter_set_note"} and body["meter_set"] is None
    else:
        assert added == REGISTER_KEYS
        assert set(body["hour_coverage"]) == {
            "meter_set", "meter_set_note", "meter_register", "warning"}
        # The register block is the available report's, as hourly_meter_register builds it.
        assert set(body["hour_coverage"]["meter_register"]) == {
            "status", "registered_meters", "expected_in_period",
            "expected_without_load_data_count", "expected_without_load_data",
            "with_load_not_in_register_count", "with_load_not_in_register",
            "unreadable_load_not_in_register_count", "unreadable_load_not_in_register",
            "note",
            "register_read_as", "register_last_changed_at", "register_read_note"}


def _available(db):
    """Load in hours 00-19, a 37 kWh certificate in hour 22, one retired elsewhere."""
    org, p = _org_period(db, **DATED)
    other = ReportingPeriod(organisation_id=org.id, label="D2",
                            start_date="2027-01-02", end_date="2027-01-02")
    db.add(other); db.commit(); db.refresh(other)
    db.add_all([HourlyLoad(organisation_id=org.id, metering_point="m", hour_start=h,
                           kwh=100.0, grid_region="GB") for h in H[:20]])
    db.add_all([_cert(org.id, "match", H[0], H[1], 60.0),
                _cert(org.id, "noload", H[22], H[23], 37.0),
                _cert(org.id, "retired", H[3], H[4], 80.0,
                      retired_for_period_id=other.id)])
    db.commit()
    return org, p


def test_the_available_path_is_unchanged(db):
    """Reads only what main published, so it passes on main and on the fix alike: no
    `cannot_match`, no `period_cannot_be_scoped`, the same `excluded` keys, and #131's
    reconciliation wording and terms exactly."""
    org, p = _available(db)
    r = match(db, org.id, p.id)
    c = r["certificates"]
    assert r["available"] is True
    # meter_set / meter_set_note: the meter register's label (hourly_meter_register),
    # beside every statement of completeness. Added after this test was written.
    # apportioned (s2h-v2): a multi-hour certificate is placed by spreading its window,
    # not excluded, so its count left `excluded` for a block that quantifies it.
    # retired_for_no_period: which of `excluded` is claimed in no period's report. Added
    # beside the counts, which it leaves as they were (hourly_retirements).
    # retired_for_restated_periods: those counted here though retired for a frozen period
    # over the same dates. `other` is another day, so its 80 kWh stays excluded below.
    assert list(c) == ["covers", "covers_applies_to", "covers_the_whole_period",
                       "meter_set", "meter_set_note", "excluded", "retired_for_no_period",
                       "retired_for_restated_periods", "apportioned",
                       "surplus_kwh_not_carried_forward", "surplus_note",
                       "coverage_note", "in_hours_with_no_scored_load",
                       "reconciliation"]
    assert c["excluded"] == {"retired_for_another_period": 1, "unparseable_window": 0,
                             "outside_period": 0}
    rec = c["reconciliation"]
    assert [t["term"] for t in rec["terms"]] == [
        "matched", "surplus_not_carried_forward", "rejected_undeliverable",
        "in_hours_with_no_scored_load", "retired_for_another_period",
        "unparseable_window", "outside_period",
        "outside_period_part_of_certificates_straddling_its_edge"]
    assert [t["kwh"] for t in rec["terms"]] == [60.0, 0.0, 0.0, 37.0, 80.0, 0.0, 0.0, 0.0]
    assert rec["certificate_count"] == {
        "held": 3, "retired_for_another_period": 1, "unparseable_window": 0,
        "outside_period": 0, "placed_in_the_period": 2}
    assert rec["tolerance_kwh"] == 9 * (HALF + math.ulp(177.0))
    assert rec["note"] == (
        "Every certificate the organisation holds, accounted for once. The first four "
        "terms are the figures published at `published_as`; the last four are "
        "certificates (or parts of one) never placed in an hour of the period. A "
        "certificate placed in the period may be split across the first four (part "
        "matched, part surplus), so they carry kWh only; certificate_count partitions "
        "the certificates themselves.")
    assert list(rec) == ["covers", "unit", "certificates_held", "certificates_held_kwh",
                         "read_from", "terms", "sum_of_terms_kwh", "difference_kwh",
                         "tolerance_kwh", "tolerance_basis", "certificate_count",
                         "reconciles", "note"]


def test_the_available_path_still_refuses_with_its_own_wording(db, monkeypatch):
    """#131's refusal on the available path keeps naming the matched, surplus and
    rejected figures, which that payload does publish."""
    import app.services.hourly_scope2 as hs
    org, p = _available(db)
    original = hs._certificates_by_hour

    def without_hour_22(*args):
        by_hour, *rest = original(*args)
        return ({key: v for key, v in by_hour.items() if key != (H[22], "GB")}, *rest)
    monkeypatch.setattr(hs, "_certificates_by_hour", without_hour_22)
    rec = match(db, org.id, p.id)["certificates"]["reconciliation"]
    assert rec["reconciles"] is False
    assert ("so the matched, surplus and rejected figures above should not be relied on "
            "until it is resolved: report it.") in rec["withheld_reason"]


# --- every consumer of the payload -------------------------------------------------------

def test_every_renderer_handles_the_unavailable_block(db, monkeypatch):
    """The JSON route is the only surface that serves this payload. The generic CSV and
    PDF renderers are run over each shape anyway (window, no window, breakdown withheld)
    so registering it later cannot crash on the block."""
    from app.reports.export import to_csv, to_pdf
    from app.reports.framework_guidance import with_guidance
    from pypdf import PdfReader

    org, p = _mixed(db, **DATED)
    shown = match(db, org.id, p.id)
    rows = list(csv.reader(io.StringIO(to_csv(shown))))
    assert ["certificates", "in_hours_with_no_scored_load.kwh", "112.0"] in rows
    assert ["certificates", "reconciliation.reconciles", "True"] in rows
    pdf = to_pdf(shown, framework_label="Hourly Scope 2", organisation="Certificates",
                 generated_at="2027-02-01T00:00:00")
    assert "Hourly Scope 2" in "".join(
        pg.extract_text() for pg in PdfReader(io.BytesIO(pdf)).pages)
    assert with_guidance(dict(shown))["certificates"] == shown["certificates"]

    undated, q = _org_period(db, name="Undated")
    db.add(_cert(undated.id, "u", H[3], H[4], 5.0)); db.commit()
    unscoped = match(db, undated.id, q.id)
    rows = list(csv.reader(io.StringIO(to_csv(unscoped))))
    assert ["certificates", "period_cannot_be_scoped.kwh", "5.0"] in rows
    assert to_pdf(unscoped, framework_label="Hourly Scope 2", organisation="U",
                  generated_at="2027-02-01T00:00:00").startswith(b"%PDF")

    _alter(monkeypatch, lambda by_hour, *rest: (
        {k: v for k, v in by_hour.items() if k != (H[3], "GB")}, *rest))
    withheld = match(db, org.id, p.id)
    rows = list(csv.reader(io.StringIO(to_csv(withheld))))
    assert ["certificates", "reconciliation.terms", ""] in rows
    assert to_pdf(withheld, framework_label="Hourly Scope 2", organisation="Certificates",
                  generated_at="2027-02-01T00:00:00").startswith(b"%PDF")


def test_the_catalogue_says_an_unavailable_report_still_lists_certificates():
    import pathlib
    from app.reports.framework_guidance import FRAMEWORKS

    said = " ".join(FRAMEWORKS["ghg_protocol_scope2"]["key_points"])
    assert "Even when the report is unavailable" in said
    ts = pathlib.Path("frontend/src/frameworks.ts").read_text()
    note = ts[ts.index('key: "hourly_scope2"'):]
    note = note[:note.index("params:")]
    assert "Even when the report is unavailable" in note
