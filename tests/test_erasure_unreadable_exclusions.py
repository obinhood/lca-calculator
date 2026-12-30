"""A row that a run may have left out is redacted, never deleted (lifecycle.exclusion_index).

A run freezes an activity it could not calculate by naming it in `run.notes`; no line item
exists for it. Where those notes cannot be read, the erasure took the run to have left nothing
out: DELETE /activities/{id} answered "deleted", and a retention sweep deleted the row, that
the same request redacts while the notes can be read. Which rows such a run named is not
known, so each row it could have covered counts as one it may have named.

Every run here is computed by the app, over rows it uploaded, on a database the migration
chain built, SQLite and PostgreSQL alike; only the damage to a run's notes, and the states no
request produces at a chosen moment, are stored through the ORM.
"""
import json
import re

import pytest

from app.models import ActivityRecord, CalculationRun, ReportingPeriod
from tests.resolver_util import live, live_both, migrated  # noqa: F401 (fixtures)

COUNTED = "2024-03-01,electricity,,Main meter,100,kWh,GB"
LEFT_OUT = "2024-06-01,electricity,,Meter read by Sam Okoro,-5,kWh,GB"
UNREADABLE = ["{broken", '{"activity_id": 2}', "null", '[{"error": "negative quantity"}]',
              '[{"activity_id": "2"}]', "[2]", "[]", "", None]
NONE_COUNTED = dict(unit_errors=0, data_errors=0, gwp_mismatch=0)
CANNOT_TELL = "cannot be told"


def _org(live, name="Erasing", *lines):
    """An organisation with a 0.17 kg/kWh factor and `lines` uploaded."""
    hdr, org_id = live.org(name)
    live.upload(hdr, *(lines or (COUNTED, LEFT_OUT)))
    return hdr, org_id


@pytest.fixture
def filed(live_both):
    """One counted row and one left out (a negative quantity), and the run over both: 100 kWh
    at 0.17 is 17.0 kg."""
    live_both.factor("electricity", 0.17, year=2024)
    hdr, org_id = _org(live_both)
    run = live_both.run(hdr)["run"]["id"]
    counted, left_out = (live_both.row(d)["id"] for d in ("Main meter", "Meter read by Sam Okoro"))
    with live_both.Session() as db:
        assert [e["activity_id"] for e in json.loads(db.get(CalculationRun, run).notes)] == [
            left_out]
        assert db.get(CalculationRun, run).total_co2e == pytest.approx(17.0)
    return live_both, hdr, run, counted, left_out


def _store(live, run_id, notes, **columns):
    with live.Session() as db:
        db.query(CalculationRun).filter(CalculationRun.id == run_id).update(
            {"notes": notes, **columns})
        db.commit()


def _delete(live, hdr, activity_id, expect=200, **params):
    r = live.client.delete(f"/activities/{activity_id}", headers=hdr, params=params)
    assert r.status_code == expect, r.text
    return r.json()


def _stored(live, hdr):
    return {a["id"]: a for a in live.client.get("/activities", headers=hdr).json()["items"]}


@pytest.mark.parametrize("notes", UNREADABLE)
def test_a_row_an_unreadable_run_may_have_left_out_is_redacted(filed, notes):
    """Was {"action": "deleted"} and the row gone. The run is named with `frozen_as` null and
    the reason beside it, and the note gives that reason instead of saying the run froze it."""
    live, hdr, run, counted, left_out = filed
    _store(live, run, notes)
    out = _delete(live, hdr, left_out)
    assert out["action"] == "redacted", out
    (held,) = out["blocking_runs"]
    assert (held["run_id"], held["frozen_as"], held["frozen_lines"]) == (run, None, 0)
    assert "cannot be read" in held["frozen_as_note"] and CANNOT_TELL in held["frozen_as_note"]
    assert f"run(s) {run} could have covered" in out["note"] and CANNOT_TELL in out["note"]
    assert "froze this activity" not in out["note"], out["note"]
    row = _stored(live, hdr)[left_out]
    assert row["description"].startswith("[redacted ") and row["quantity"] == -5
    # The row it has a line on is frozen by the line, and the answer says that and no more.
    line = _delete(live, hdr, counted)
    assert [b["frozen_as"] for b in line["blocking_runs"]] == ["line"]
    assert "1 filed run(s) froze this activity" in line["note"]
    assert CANNOT_TELL not in line["note"]


def test_a_hard_delete_is_refused_and_its_remedy_is_taken(filed):
    """mode=hard answered 200 and deleted the row. The 409 does not say that the run froze it,
    nor that lines would be dropped, and the parameter its remedy prints redacts the row."""
    live, hdr, run, _, left_out = filed
    _store(live, run, "{broken")
    said = _delete(live, hdr, left_out, 409, mode="hard")["error"]["context"]
    assert (said["action"], [b["run_id"] for b in said["blocking_runs"]]) == ("blocked", [run])
    assert f"run(s) {run} could have covered" in said["reason"].lower(), said["reason"]
    assert CANNOT_TELL in said["reason"] and "froze" not in said["reason"], said["reason"]
    assert left_out in _stored(live, hdr)
    key, value = said["remedy"].split("=")
    assert f"{key}={value}" in said["reason"]
    done = _delete(live, hdr, left_out, **{key: value})
    assert done["action"] == "redacted" and done["blocking_runs"][0]["frozen_as"] is None


@pytest.mark.parametrize("notes", [None, "", "[]", "{broken"])
def test_a_run_that_left_nothing_out_holds_no_row(filed, notes):
    """By its own count, whatever is stored beside that."""
    live, hdr, run, _, left_out = filed
    _store(live, run, notes, **NONE_COUNTED)
    out = _delete(live, hdr, left_out)
    assert out["action"] == "deleted" and "blocking_runs" not in out
    assert left_out not in _stored(live, hdr)


def test_a_readable_run_beside_an_unreadable_one_is_told_apart(filed):
    """Two runs left the row out; the notes of the second cannot be read. One froze it, of the
    other it is not known, and the note says each of the run it is true of."""
    live, hdr, first, _, left_out = filed
    second = live.run(hdr)["run"]["id"]
    _store(live, second, "{broken")
    out = _delete(live, hdr, left_out)
    assert {b["run_id"]: b["frozen_as"] for b in out["blocking_runs"]} == {
        first: "exclusion", second: None}
    assert "1 filed run(s) froze this activity" in out["note"]
    assert f"run(s) {second} could have covered" in out["note"]


def test_an_entry_that_can_be_read_is_still_an_exclusion_with_its_reason(filed):
    """One entry names the row and the other names none: the row is known to be left out."""
    live, hdr, run, _, left_out = filed
    _store(live, run, json.dumps([{"activity_id": left_out, "error": "negative quantity"},
                                  {"error": "unknown unit"}]))
    (held,) = _delete(live, hdr, left_out)["blocking_runs"]
    assert (held["frozen_as"], held["exclusion_reason"]) == ("exclusion", "negative quantity")


BEFORE, RUN_AT, AFTER = ("2026-01-01T00:00:00+00:00", "2026-02-01T00:00:00+00:00",
                         "2026-03-01T00:00:00+00:00")
IN_2025 = {"date": "2025-06-01"}
WINDOW_2025 = {"coverage_start": "2025-01-01", "coverage_end": "2025-01-31"}


@pytest.mark.parametrize("row, action", [
    ({"date": "2024-12-31"}, "redacted"),                    # the period's last day
    (IN_2025, "deleted"),
    ({"date": "2023-12-31"}, "deleted"),
    ({"date": "not a date"}, "redacted"),                    # kept by every run: a data error
    ({"date": None}, "redacted"),
    # A window decides membership in place of the date, where the run read that window.
    ({**IN_2025, "coverage_start": "2024-12-15", "coverage_end": "2025-01-15",
      "coverage_window_declared_at": BEFORE}, "redacted"),
    ({"date": "2024-12-20", **WINDOW_2025, "coverage_window_declared_at": BEFORE}, "deleted"),
    # Declared after the run, or nobody knows when: the run read the date, or another window.
    ({"date": "2024-12-20", **WINDOW_2025, "coverage_window_declared_at": AFTER}, "redacted"),
    ({"date": "2024-12-20", **WINDOW_2025}, "redacted"),
    # No run covers a row voided before it.
    ({"date": "2024-06-01", "voided_at": BEFORE, "void_reason": "typo"}, "deleted"),
    ({"date": "2024-06-01", "voided_at": AFTER, "void_reason": "typo"}, "redacted"),
    # At the moment of the run, either may have come first.
    ({"date": "2024-06-01", "voided_at": RUN_AT, "void_reason": "typo"}, "redacted"),
    ({"date": "2024-12-20", **WINDOW_2025, "coverage_window_declared_at": RUN_AT}, "redacted"),
])
def test_only_a_row_the_run_could_have_covered_is_held(live_both, row, action):
    """A run of calendar 2024, computed 1 February 2026, whose notes cannot be read. No
    request sets a row's or a run's moment, so each row is stored as an earlier one left it."""
    live_both.factor("electricity", 0.17, year=2024)
    hdr, org_id = _org(live_both)
    period = live_both.post(hdr, "/reporting_periods", label="2024", start_date="2024-01-01",
                            end_date="2024-12-31")["id"]
    run = live_both.run(hdr, reporting_period_id=period)["run"]["id"]
    _store(live_both, run, "{broken", created_at=RUN_AT)
    (aid,) = live_both.add(ActivityRecord(
        organisation_id=org_id, category="electricity", subcategory="", description="Site",
        quantity=-7.0, unit="kWh", geo="GB", **row))
    out = _delete(live_both, hdr, aid)
    assert out["action"] == action, out


@pytest.mark.parametrize("bounds", [None, "soon"])
def test_a_run_whose_scope_or_moment_cannot_be_told_holds_what_it_could_have(filed, bounds):
    """All time covers every row; so does a period, here of 2020, whose bounds cannot be read.
    A run whose moment cannot be read may have been computed before the void or after it.
    Another organisation's run covers none of these."""
    live, hdr, run, _, left_out = filed
    other_hdr, other_org = _org(live, "Another")
    scope = {}
    if bounds:
        scope["reporting_period_id"] = live.post(
            hdr, "/reporting_periods", label="2020", start_date="2020-01-01",
            end_date="2020-12-31")["id"]
    with live.Session() as db:
        theirs = db.query(ActivityRecord.id).filter(
            ActivityRecord.organisation_id == other_org,
            ActivityRecord.quantity < 0).scalar()
        db.query(ActivityRecord).filter(ActivityRecord.id == left_out).update(
            {"voided_at": BEFORE, "void_reason": "typo"})
        db.query(ReportingPeriod).update({"start_date": bounds, "end_date": bounds})
        db.commit()
    _store(live, run, "{broken", created_at="some time in January", **scope)
    assert _delete(live, other_hdr, theirs)["action"] == "deleted"
    assert _delete(live, hdr, left_out)["action"] == "redacted"


def test_retention_redacts_such_a_row_and_says_why(filed):
    """The preview listed the row under would_hard_delete and the sweep deleted it. Both now
    name it and the run under `unreadable_exclusions`, which holds only the rows no run is
    known to have frozen, and which is absent while there are none."""
    live, hdr, run, counted, left_out = filed
    live.post(hdr, "/organisations/retention", retention_days=30)
    before = live.post(hdr, "/retention/preview", as_of="2026-01-01")
    assert sorted(before["would_redact"]) == [counted, left_out]
    assert "unreadable_exclusions" not in before
    _store(live, run, "{broken")
    plan = live.post(hdr, "/retention/preview", as_of="2026-01-01")
    assert (plan["would_hard_delete"], plan["would_redact"]) == ([], [counted, left_out])
    done = live.post(hdr, "/retention/apply", as_of="2026-01-01", confirm=True)
    assert (done["hard_deleted"], done["redacted"]) == ([], [counted, left_out])
    for said in (plan, done):
        why = said["unreadable_exclusions"]
        assert (why["activity_ids"], why["run_ids"]) == ([left_out], [run]), why
        assert "cannot be read" in why["reason"] and CANNOT_TELL in why["reason"]
    assert set(_stored(live, hdr)) == {counted, left_out}


def test_a_row_another_run_is_known_to_have_left_out_is_not_among_them(filed):
    live, hdr, run, counted, left_out = filed
    _store(live, live.run(hdr)["run"]["id"], "{broken")
    live.post(hdr, "/organisations/retention", retention_days=30)
    plan = live.post(hdr, "/retention/preview", as_of="2026-01-01")
    assert plan["would_redact"] == [counted, left_out]
    assert "unreadable_exclusions" not in plan, plan["unreadable_exclusions"]


def test_a_void_does_not_say_that_such_a_run_froze_the_row(filed):
    """`runs_that_froze_it` names the runs known to hold it. The run that cannot say is named
    apart, and only where there is one."""
    live, hdr, run, counted, left_out = filed
    known = live.client.post(f"/activities/{counted}/void", headers=hdr,
                             json={"reason": "typo"}).json()
    assert known["runs_that_froze_it"] == [run]
    assert "runs_that_may_have_left_it_out" not in known and CANNOT_TELL not in known["note"]
    _store(live, run, "{broken")
    out = live.client.post(f"/activities/{left_out}/void", headers=hdr,
                           json={"reason": "typo"}).json()
    assert (out["runs_that_froze_it"], out.get("runs_that_may_have_left_it_out")) == ([], [run])
    assert f"run(s) {run} could have covered" in out["note"] and CANNOT_TELL in out["note"]


def test_the_remedy_of_a_refused_run_names_the_void_where_a_delete_keeps_the_row(filed):
    """A row of 1e308 kWh at 17 kg/kWh makes no finite figure, so the next run is refused with
    a remedy. DELETE redacts the row now that a run may have left it out, and a redacted row
    still counts: the remedy is the void. Called as printed, and the row uploaded again as
    1,000 kWh, the run is 100 x 0.17 + 1,000 x 17 = 17,017 kg."""
    live, hdr, run, _, _ = filed
    _store(live, run, "{broken")
    live.factor("gas", 17.0, year=2024)
    live.upload(hdr, "2024-07-01,gas,,Boiler,1e308,kWh,GB")
    wrong = live.row("Boiler")["id"]
    r = live.client.post("/calculate/run", headers=hdr)
    assert r.status_code == 422, r.text
    whole = r.json()["error"]["message"]
    said = re.search(rf"activity {wrong}: (?:remove|run)[^;]*", whole).group()
    assert f"activity {wrong}: run(s) {run} could have covered" in said, said
    assert "froze it" not in said and "remove it with DELETE" not in said, said
    assert _delete(live, hdr, wrong, reason="correction")["action"] == "redacted"
    method, path = re.search(r"void it with (POST) (/activities/\d+/void)", said).groups()
    assert "`reason`" in said
    done = live.client.request(method, path, headers=hdr, json={"reason": "a typing mistake"})
    assert done.status_code == 200, done.text
    live.upload(hdr, "2024-07-01,gas,,Boiler again,1000,kWh,GB")
    with live.Session() as db:
        assert db.get(CalculationRun, live.run(hdr)["run"]["id"]).total_co2e == \
            pytest.approx(17017.0)
