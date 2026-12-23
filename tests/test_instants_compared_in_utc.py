"""An instant is read as one, normalised to UTC, and compared as a moment, never as text.

"2027-01-01T10:00:00+05:00" is 05:00Z. As text it sorts after "2027-01-01T09:00:00+00:00",
so /mappings/audit/as_at answered for an hour the decision had not yet been made in, and
the E1-7 credits cutoff counted a credit retired an hour after it. Text that is not an
instant at all ("zzz") was answered as if it were one. Both now read the parameter with
calc.parse_instant (the rule every credential expiry uses), refuse what it cannot read
with a 400, and compare aware UTC datetimes.

The times below are the server's own stamps, read back through the API, shifted by an
hour and respelled in another offset; whether each answer is right is decided by the
moment, not by the string.
"""
import itertools
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_mod
from app.database import Base
from app.models import CarbonCredit, EmissionFactor, MappingAuditEvent

PLUS5, MINUS5 = timezone(timedelta(hours=5)), timezone(timedelta(hours=-5))
HOUR = timedelta(hours=1)
_N = itertools.count(1)


class Env:
    pass


@pytest.fixture
def env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    e = Env()
    e.Session = sessionmaker(bind=engine)
    s = e.Session()
    s.add(EmissionFactor(source="T", version="1", geography="GB", year=2025,
                         category="electricity", subcategory="", unit="kWh",
                         gwp_set="AR6", value=0.2))
    s.commit()
    e.factor = s.query(EmissionFactor).one().id
    s.close()

    def override():
        d = e.Session()
        try:
            yield d
        finally:
            d.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    e.c = TestClient(main_mod.app)
    e.h = {"X-API-Key": e.c.post("/organisations", params={"name": f"I{next(_N)}"}
                                 ).json()["api_key"]}
    body = ("date,category,subcategory,description,quantity,unit,geo\n"
            "2025-06-01,electricity,,June power,1000,kWh,GB\n")
    assert e.c.post("/activities/upload_csv", headers=e.h, files={
        "file": ("p.csv", body.encode(), "text/csv")}).status_code == 200
    e.activity = e.c.get("/activities", headers=e.h).json()["items"][0]["id"]
    yield e
    main_mod.app.dependency_overrides.clear()


# --- GET /mappings/audit/as_at ---------------------------------------------------------

def _as_at(e, at):
    return e.c.get("/mappings/audit/as_at", headers=e.h,
                   params={"activity_id": e.activity, "at": at})


def _first_decision(e):
    """The upload's automatic binding: the journal's only event, stamped by the server."""
    [ev] = e.c.get("/mappings/audit", headers=e.h,
                   params={"activity_id": e.activity}).json()["events"]
    assert ev["action"] == "auto_mapped" and ev["to_factor_id"] == e.factor
    return datetime.fromisoformat(ev["at"])


def test_an_hour_before_the_decision_is_unknown_in_any_spelling(env):
    """T4: one hour BEFORE the binding, written in +05:00, was answered determinable with
    the factor; the same moment written in UTC was (rightly) not."""
    before = _first_decision(env) - HOUR
    for spelling in (before.astimezone(timezone.utc).isoformat(),
                     before.astimezone(PLUS5).isoformat(),
                     before.astimezone(MINUS5).isoformat()):
        r = _as_at(env, spelling)
        assert r.status_code == 200, r.text
        assert r.json()["determinable"] is False, (spelling, r.json())
        assert r.json()["as_at"] == before.astimezone(timezone.utc).isoformat()


def test_an_hour_after_the_decision_is_the_binding_in_any_spelling(env):
    """T4: one hour AFTER, written in -05:00, was answered 'no decision by then'."""
    after = _first_decision(env) + HOUR
    for spelling in (after.astimezone(timezone.utc).isoformat(),
                     after.astimezone(MINUS5).isoformat(),
                     after.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")):  # no offset: UTC
        r = _as_at(env, spelling).json()
        assert (r["determinable"], r.get("factor_id"), r.get("action")) == (
            True, env.factor, "auto_mapped"), (spelling, r)


@pytest.mark.parametrize("at", ["zzz", "not a time", "01/02/2027 10:00", "2027-13-01", ""])
def test_a_time_that_is_not_an_instant_is_refused(env, at):
    """T4: 'zzz' and 'not a time' were answered as if they were moments."""
    r = _as_at(env, at)
    assert r.status_code == 400, r.text
    assert "at must be an ISO 8601 date or date-time" in r.json()["detail"]


@pytest.mark.parametrize("at", ["9999-12-31T23:59:59-12:00", "0001-01-01T00:00:00+14:00"])
def test_an_instant_that_cannot_be_placed_in_utc_is_refused_for_that_reason(env, at):
    """Both are ISO 8601 instants (calc.parse_instant reads them), but each is past the end
    of the range a UTC datetime holds (years 0001 to 9999 in UTC), so it cannot be compared
    as a moment. It was refused as 'must be an ISO 8601 date or date-time', which it is.
    Refused, saying why. The E1-7 cutoff is read by the same rule."""
    r = _as_at(env, at)
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert "outside the range" in detail and "must be an ISO 8601" not in detail, detail
    run = env.c.post("/calculate/run", headers=env.h).json()["run"]["id"]
    r = env.c.get("/reports/esrs_e1", headers=env.h, params={
        "run_id": run, "net_revenue_millions": 10, "revenue_period_days": 365,
        "credits_as_of": at})
    assert r.status_code == 400 and "outside the range" in r.json()["detail"], r.text


def test_a_decision_whose_time_cannot_be_read_leaves_the_binding_unknown(env):
    """A later override journalled with an unreadable time may or may not have been made
    by the moment asked about, so the binding then cannot be stated. As text, 'garbage'
    sorted after every date and the earlier binding was reported as the answer."""
    after = _first_decision(env) + HOUR
    eid = _plant(env, MappingAuditEvent(activity_id=env.activity, action="overridden",
                                        from_factor_id=env.factor, to_factor_id=None,
                                        at="garbage"))
    r = _as_at(env, after.isoformat()).json()
    assert r["determinable"] is False and f"[{eid}]" in r["reason"], r


def _plant(e, row):
    s = e.Session()
    row.organisation_id = s.get(main_mod.ActivityRecord, e.activity).organisation_id
    s.add(row); s.commit(); rid = row.id
    s.close()
    return rid


def test_a_decision_stamped_in_another_offset_is_placed_by_its_moment(env):
    """The journal takes a caller's time (mapping_audit.record(now=...)), in any offset.
    An override stamped 15:00+05:00 is 10:00Z: made by 11:00Z, not by 09:00Z. As text,
    '15:00' sorted after '11:00' and the override was missed."""
    _plant(env, MappingAuditEvent(activity_id=env.activity, action="overridden",
                                  from_factor_id=env.factor, to_factor_id=None,
                                  at="2027-01-01T15:00:00+05:00"))
    r = _as_at(env, "2027-01-01T11:00:00Z").json()
    assert (r["determinable"], r.get("action"), r.get("factor_id")) == (True, "overridden", None)
    r = _as_at(env, "2027-01-01T09:00:00Z").json()       # the upload's binding still stood
    assert (r.get("action"), r.get("factor_id")) == ("auto_mapped", env.factor)


# --- GET /reports/esrs_e1?credits_as_of= -------------------------------------------------

def _retired_credit(e):
    """A 3 tCO2e removal credit retired against the run: (run id, retirement instant)."""
    run = e.c.post("/calculate/run", headers=e.h).json()["run"]["id"]
    cid = e.c.post("/credits", headers=e.h, params={
        "registry": "Verra", "quantity_tco2e": 3.0, "credit_type": "removal",
        "serial_number": f"VCS-{next(_N)}"}).json()["id"]
    assert e.c.post(f"/credits/{cid}/retire", headers=e.h,
                    params={"run_id": run}).status_code == 200
    [c] = e.c.get("/credits", headers=e.h).json()["items"]
    return run, datetime.fromisoformat(c["retirement_date"])


def _credits(e, run, as_of):
    return e.c.get("/reports/esrs_e1", headers=e.h, params={
        "run_id": run, "net_revenue_millions": 10, "revenue_period_days": 365,
        "credits_as_of": as_of})


@pytest.mark.parametrize("shift,zone,counted", [
    (-HOUR, timezone.utc, False), (-HOUR, PLUS5, False),
    (+HOUR, timezone.utc, True), (+HOUR, MINUS5, True),
])
def test_a_credit_is_counted_by_the_moment_of_the_cutoff_not_its_spelling(
        env, shift, zone, counted):
    """RPT-02: an hour BEFORE the retirement written in +05:00 counted the credit (3 t);
    an hour AFTER written in -05:00 dropped it."""
    run, retired = _retired_credit(env)
    cutoff = retired + shift
    r = _credits(env, run, cutoff.astimezone(zone).isoformat())
    assert r.status_code == 200, r.text
    pc = r.json()["e1_7_removals_and_credits"]["purchased_credits"]
    assert (pc["credit_count"], pc["credits_retired_total_tco2e"]) == (
        (1, 3.0) if counted else (0, 0.0))
    assert pc["as_of"] == cutoff.astimezone(timezone.utc).isoformat()


def test_a_cutoff_with_no_offset_is_read_as_utc(env):
    """'2026-12-23 12:00:00' (no offset, space separator) two hours after the retirement
    is a UTC moment after it: counted. As text, ' ' sorted before 'T' and dropped it."""
    run, retired = _retired_credit(env)
    naive = (retired + 2 * HOUR).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    pc = _credits(env, run, naive).json()["e1_7_removals_and_credits"]["purchased_credits"]
    assert pc["credit_count"] == 1


def test_a_date_alone_is_midnight_utc_at_its_start(env):
    """Kept as it was (the verifier's reading): the retirement's own day, written as a
    date, is 00:00Z that day, so a credit retired later that day is not counted; the next
    day counts it."""
    run, retired = _retired_credit(env)
    day = retired.astimezone(timezone.utc).date()
    same = _credits(env, run, day.isoformat()).json()["e1_7_removals_and_credits"]
    nxt = _credits(env, run, (day + timedelta(days=1)).isoformat()).json()[
        "e1_7_removals_and_credits"]
    assert (same["credit_count"], same["as_of"]) == (0, f"{day.isoformat()}T00:00:00+00:00")
    assert nxt["credit_count"] == 1


@pytest.mark.parametrize("as_of", ["not-a-date", "24/12/2026", "2026-12-32", "xyz", ""])
def test_a_cutoff_that_is_not_an_instant_is_refused_on_every_surface(env, as_of):
    """RPT-02: these were answered 200 and stamped onto the filing as its cutoff. The
    report, its export and its checklist refuse them alike."""
    run, _ = _retired_credit(env)
    q = {"run_id": run, "net_revenue_millions": 10, "revenue_period_days": 365,
         "credits_as_of": as_of}
    for path, extra in (("/reports/esrs_e1", {}), ("/export/esrs_e1", {"format": "csv"}),
                        ("/compliance/esrs_e1", {})):
        r = env.c.get(path, headers=env.h, params={**q, **extra})
        assert r.status_code == 400, (path, r.text)
        assert "credits_as_of must be an ISO 8601 date or date-time" in r.json()["detail"]


def test_a_cutoff_that_is_not_an_instant_is_refused_before_any_run_exists(env):
    """Read where it enters, whatever the data: with no run the report was a 200 saying
    so, over a cutoff it never read."""
    r = env.c.get("/reports/esrs_e1", headers=env.h, params={
        "net_revenue_millions": 10, "credits_as_of": "xyz"})
    assert r.status_code == 400, r.text


def test_a_retirement_recorded_in_another_offset_is_placed_by_its_moment(env):
    """A 5 t credit retired at 15:00+05:00 on 1 January 2026 (10:00Z) was retired by an
    11:00Z cutoff that day; the 3 t one retired today was not. As text, '15:00' sorted
    after '11:00' and neither counted."""
    run, _ = _retired_credit(env)
    _plant(env, CarbonCredit(registry="Verra", serial_number="VCS-offset", quantity_tco2e=5.0,
                             credit_type="removal", retired=True, applied_to_run_id=run,
                             retirement_date="2026-01-01T15:00:00+05:00"))
    pc = _credits(env, run, "2026-01-01T11:00:00Z").json()[
        "e1_7_removals_and_credits"]["purchased_credits"]
    assert (pc["credit_count"], pc["credits_retired_total_tco2e"]) == (1, 5.0)


def test_a_credit_whose_retirement_cannot_be_read_is_named_not_counted(env):
    run, retired = _retired_credit(env)
    cid = _plant(env, CarbonCredit(registry="Verra", serial_number="VCS-garbled",
                                   quantity_tco2e=5.0, credit_type="removal", retired=True,
                                   retirement_date="garbled", applied_to_run_id=run))
    pc = _credits(env, run, (retired + HOUR).isoformat()).json()[
        "e1_7_removals_and_credits"]["purchased_credits"]
    assert (pc["credit_count"], pc["credits_retired_total_tco2e"]) == (1, 3.0)
    assert pc.get("retirement_date_unreadable_credit_ids") == [cid]
