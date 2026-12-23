"""Load held under two ids, one of which may be a rewrite of the other, is never summed.

Before the CSV upload read metering_point as text, pandas typed it: "1001" was stored as
"1001.0" in a file with one blank meter cell, "007" as "7", a meter named "NA" as
"default", "TRUE" as "True", "Infinity" as "inf". A spreadsheet that re-saves a file
does the same today. Which id came first is not recorded, and "007" and "7" may be two
real meters, so no stored id is rewritten: an hour two related ids of one entity both
hold is withheld, whoever wrote them, and both are listed by id. Deleting the wrong id's
rows (one call: DELETE /hourly/loads?metering_point=...) or renaming one of two real
meters restores the hour.

Legacy rows are planted directly, as the old upload stored them. Expected figures are
worked by hand beside each test; every value is read back from the report.
"""
import logging

import pytest

from app.models import HourlyLoad, Organisation
from tests.green_button_util import api_env

T = "2027-01-01T{:02d}:00:00"
H = "hour_start,kwh,grid_region,metering_point\n"


@pytest.fixture
def env():
    yield from api_env()


def _plant(*rows_):
    """HourlyLoad rows as the upload stored them before ids were read as text."""
    from app import main as main_mod
    s = next(main_mod.app.dependency_overrides[main_mod.get_db]())
    org = s.query(Organisation).first().id
    made = [HourlyLoad(organisation_id=org, metering_point=p, hour_start=hs if isinstance(
        hs, str) else T.format(hs), kwh=k, grid_region="GB", source_format="csv")
        for p, hs, k in rows_]
    s.add_all(made); s.commit()
    ids = [m.id for m in made]
    s.close()
    return ids


def _csv(client, hdr, body):
    return client.post("/hourly/loads", headers=hdr,
                       files={"file": ("l.csv", body, "text/csv")}).json()


def _report(client, hdr, period):
    return client.get("/reports/hourly_scope2", headers=hdr, params={
        "reporting_period_id": period, "include_hours": True}).json()


def _hours(body):
    return [(h["hour"][11:13], h["load_kwh"]) for h in body["hours"]]


def _drop(client, hdr, **params):
    return client.delete("/hourly/loads", headers=hdr, params=params)


def test_the_reviewers_day_already_stored_twice_is_withheld_then_corrected(env):
    """What the old upload stored for the 48.5 kWh report: meter 1001's day as "1001"
    (24 x 1 kWh), the re-sent day as "1001.0" (24 x 1 kWh), and the unnamed sub-meter's
    0.5 kWh at 00:00. Every hour holds both names, so every hour is withheld: nothing
    is scored, 24 hours are listed. One DELETE of meter "1001.0" removes its 24 rows and
    leaves 24.5 kWh, complete once the sub-meter's other 23 hours are stated as 0 kWh
    (coverage is per meter: until then they are unknown)."""
    client, hdr, period, _ = env
    _plant(*[("1001", h, 1.0) for h in range(24)])
    misread = _plant(*[("1001.0", h, 1.0) for h in range(24)])
    _plant(("default", 0, 0.5))
    body = _report(client, hdr, period)
    assert body["available"] is False and "withheld as ambiguous" in body["reason"]
    assert "renamed apart" in body["reason"]
    assert body["ambiguous_hours"] == 24
    first = [a for a in body["ambiguous_load"] if a["hour"] == T.format(0)]
    assert [(a["metering_point"], a["may_be_the_same_meter_as"], a["kwh"])
            for a in first] == [("1001", ["1001.0"], [1.0]), ("1001.0", ["1001"], [1.0])]
    assert first[1]["ids"] == [misread[0]]
    assert "metering_point=<id>" in first[1]["reason"] and "rename" in first[1]["reason"]
    r = _drop(client, hdr, metering_point="1001.0", reason="correction")
    assert r.status_code == 200
    assert (r.json()["deleted"], r.json()["ids"]) == (24, misread)
    body = _report(client, hdr, period)
    assert body["cfe"]["total_load_kwh"] == 24.5
    assert body["hour_coverage"]["ambiguous_hours"] == 0
    assert body["hour_coverage"]["complete"] is False
    assert [(m["metering_point"], m["hours_present"])
            for m in body["hour_coverage"]["meters"]] == [("default", 1), ("1001", 24)]
    zeros = "".join(f"{T.format(h)},0,GB,\n" for h in range(1, 24))
    assert _csv(client, hdr, H + zeros)["accepted"] == 23
    body = _report(client, hdr, period)
    assert body["cfe"]["total_load_kwh"] == 24.5
    assert body["hour_coverage"]["complete"] is True


def test_only_the_hours_both_names_hold_are_withheld(env):
    """Legacy "1001" holds 00-01 at 1 kWh, legacy "1001.0" holds 01-02 at 4 kWh. Hour 01
    is withheld; 00 scores 1 kWh and 02 scores 4 — each held under one name only."""
    client, hdr, period, _ = env
    _plant(("1001", 0, 1.0), ("1001", 1, 1.0), ("1001.0", 1, 4.0), ("1001.0", 2, 4.0))
    body = _report(client, hdr, period)
    assert _hours(body) == [("00", 1.0), ("02", 4.0)]
    cov = body["hour_coverage"]
    assert cov["ambiguous_hours"] == 1 and cov["complete"] is False
    assert "rename one to be counted" in cov["warning"]


def test_a_legacy_7_beside_meter_007_re_sent_now_is_withheld(env):
    """The old upload stored "007" as "7". Meter 007's 00:00 (2 kWh) re-sent now is
    stored as "007" beside the legacy "7" (2 kWh): summed it would read 4."""
    client, hdr, period, _ = env
    _plant(("7", 0, 2.0))
    _csv(client, hdr, H + f"{T.format(0)},2,GB,007\n{T.format(1)},3,GB,007\n")
    body = _report(client, hdr, period)
    assert _hours(body) == [("01", 3.0)]
    assert [a["metering_point"] for a in body["hour_coverage"]["ambiguous_load"]] == [
        "007", "7"]


def test_a_legacy_default_beside_meter_na_is_withheld(env):
    """The old upload stored meter "NA" as "default". Meter NA re-sent now is "NA"."""
    client, hdr, period, _ = env
    _plant(("default", 0, 5.0))
    _csv(client, hdr, H + f"{T.format(0)},5,GB,NA\n")
    body = _report(client, hdr, period)
    assert body["available"] is False
    assert [a["metering_point"] for a in body["ambiguous_load"]] == ["NA", "default"]


@pytest.mark.parametrize("first,second", [
    ("", "N/A"), ("", "None"), ("", "null"),         # an unnamed meter, then a placeholder
    ("007", "7"), ("7", "007"),                      # a spreadsheet re-save, either order
    ("1001", "1001.0"), ("7.5", "7.50"), ("7.50", "7.5"),
    ("true", "True"), ("FALSE", "False"),
    ("Infinity", "inf"), ("-INFINITY", "-inf"),
    ("000776460178323854", "776460178323850.0"),     # 17 digits kept, leading zeros too
])
def test_two_ids_one_may_be_a_rewrite_of_are_withheld_whoever_wrote_them(
        env, first, second):
    """Both uploaded now, both stored as given: 2 + 3 kWh at 00:00 would read 5 kWh for
    what may be one meter's 2 or 3. Withheld, and both listed."""
    client, hdr, period, rows = env
    assert _csv(client, hdr, H + f"{T.format(0)},2,GB,{first}\n")["accepted"] == 1
    assert _csv(client, hdr, H + f"{T.format(0)},3,GB,{second}\n")["accepted"] == 1
    assert len(rows()) == 2
    body = _report(client, hdr, period)
    assert body["available"] is False and body["ambiguous_hours"] == 1
    assert len(body["ambiguous_load"]) == 2


@pytest.mark.parametrize("first,second", [
    ("MTR", "7"), ("7", "8"), ("1001", "1001.5"), ("007", "0007"),
    ("871687120000000001", "871687120000000002"), ("true", "yes"), ("inf", "infinite"),
])
def test_ids_neither_could_be_rewritten_into_are_two_meters(env, first, second):
    """Positive control: 2 + 3 = 5 kWh at 00:00. "007" and "0007" are both "7" to
    pandas, but neither is a rewrite of the other."""
    client, hdr, period, _ = env
    _csv(client, hdr, H + f"{T.format(0)},2,GB,{first}\n{T.format(0)},3,GB,{second}\n")
    body = _report(client, hdr, period)
    assert _hours(body) == [("00", 5.0)]
    assert body["hour_coverage"]["ambiguous_hours"] == 0


def test_two_real_meters_so_named_are_counted_once_one_is_renamed(env):
    """Legacy "7" (2 kWh) beside "007" (3 kWh) is withheld. If "7" is a real meter of
    its own, its hour uploaded under a new name and the old id deleted: 2 + 3 = 5 kWh."""
    client, hdr, period, _ = env
    _plant(("7", 0, 2.0))
    _csv(client, hdr, H + f"{T.format(0)},3,GB,007\n")
    assert _report(client, hdr, period)["available"] is False
    _csv(client, hdr, H + f"{T.format(0)},2,GB,M7\n")
    assert _drop(client, hdr, metering_point="7").json()["deleted"] == 1
    assert _hours(_report(client, hdr, period)) == [("00", 5.0)]


def test_two_entities_ids_are_not_compared(env):
    """Legacy "7" of entity Sub (2 kWh) and "007" of the organisation (3 kWh) are held
    under different entities: each is that entity's meter, 2 + 3 = 5 kWh at 00:00."""
    from app import main as main_mod
    from app.models import ReportingEntity
    client, hdr, period, _ = env
    s = next(main_mod.app.dependency_overrides[main_mod.get_db]())
    org = s.query(Organisation).first().id
    sub = ReportingEntity(organisation_id=org, name="Sub", accounting_category="subsidiary")
    s.add(sub); s.flush()
    s.add_all([HourlyLoad(organisation_id=org, entity_id=sub.id, metering_point="7",
                          hour_start=T.format(0), kwh=2.0, grid_region="GB"),
               HourlyLoad(organisation_id=org, metering_point="007", hour_start=T.format(0),
                          kwh=3.0, grid_region="GB")])
    s.commit(); s.close()
    body = _report(client, hdr, period)
    assert _hours(body) == [("00", 5.0)]
    assert body["hour_coverage"]["ambiguous_hours"] == 0


def test_two_legacy_exact_eans_are_two_meters(env):
    """Clean integer columns stored 18-digit ids exactly; 1 + 2 kWh at 00:00."""
    client, hdr, period, _ = env
    _plant(("871687120000000001", 0, 1.0), ("871687120000000002", 0, 2.0))
    assert _hours(_report(client, hdr, period)) == [("00", 3.0)]


# --- the per-meter correction ---------------------------------------------------------

def test_a_meter_delete_without_a_metering_point_deletes_nothing(env):
    """It can never mean "every meter": absent, empty and blank are all 400."""
    client, hdr, _, rows = env
    _plant(("A", 0, 1.0), ("B", 0, 1.0))
    for params in ({}, {"metering_point": ""}, {"metering_point": "  "}):
        r = _drop(client, hdr, **params)
        assert r.status_code == 400 and "metering_point is required" in r.json()["detail"]
    assert len(rows()) == 2


def test_a_meter_delete_is_tenant_scoped_write_gated_and_checks_its_reason(env):
    """Another organisation's key: 404. A read-only token: 403. An unknown reason or an
    unreadable bound: 400. The rows survive all of them."""
    client, hdr, _, rows = env
    _plant(("A", 0, 1.0))
    other = {"X-API-Key": client.post("/organisations", params={"name": "x"}).json()["api_key"]}
    assert _drop(client, other, metering_point="A").status_code == 404
    ro = client.post("/tokens", headers=hdr, params={"scopes": "read"}, json={"label": "ro"})
    assert _drop(client, {"X-API-Key": ro.json()["api_key"]},
                 metering_point="A").status_code == 403
    assert _drop(client, hdr, metering_point="A", reason="tidy").status_code == 400
    assert _drop(client, hdr, metering_point="A", from_hour="soon").status_code == 400
    assert _drop(client, hdr, metering_point="A", from_hour=T.format(5),
                 before_hour=T.format(5)).status_code == 400
    assert _drop(client, hdr, metering_point="Z").status_code == 404
    assert len(rows()) == 1


def test_a_meter_delete_takes_one_meter_and_an_hour_range(env):
    """Meter A holds 00, 01, 02 and an unreadable row; meter B holds 01. Deleting A from
    01 before 02 removes only A's 01; the unreadable row is kept and named. Deleting A
    with no range removes the rest of A, unreadable row included. B is untouched."""
    client, hdr, _, rows = env
    a0, a1, a2, bad = _plant(("A", 0, 1.0), ("A", 1, 1.0), ("A", 2, 1.0),
                             ("A", "2027-01-01T05:00:00+garbage", 1.0))
    [b1] = _plant(("B", 1, 1.0))
    r = _drop(client, hdr, metering_point="A", from_hour=T.format(1),
              before_hour=T.format(2))
    assert r.status_code == 200
    assert (r.json()["deleted"], r.json()["ids"], r.json()["kept_unreadable"]) == (
        1, [a1], [bad])
    r = _drop(client, hdr, metering_point="A")
    assert (r.json()["deleted"], r.json()["ids"]) == (3, [a0, a2, bad])
    assert [r_.id for r_ in rows().values()] == [b1]


def _actors(caplog):
    return [(r.message, r.fields.get("actor")) for r in caplog.records
            if r.name == "app.lifecycle" and "hourly load" in r.message]


def test_both_hourly_deletes_log_who_did_them(env, caplog):
    """A named person's write token acts as "user:<email>", an unnamed one as
    "token:<id>", the organisation key as "org_key". Each delete's log line says which."""
    client, hdr, _, _ = env
    [one, _b, _c] = _plant(("A", 0, 1.0), ("B", 0, 1.0), ("C", 0, 1.0))
    user = client.post("/users", json={"email": "ops@acme.test", "role": "member"},
                       headers=hdr).json()
    named = client.post("/tokens", headers=hdr, params={
        "scopes": "write", "user_id": user["id"]}, json={"label": "w"}).json()["api_key"]
    bare = client.post("/tokens", headers=hdr, params={"scopes": "write"},
                       json={"label": "m"})
    with caplog.at_level(logging.INFO, logger="app.lifecycle"):
        assert client.delete(f"/hourly/loads/{one}",
                             headers={"X-API-Key": named}).status_code == 200
        assert _drop(client, {"X-API-Key": bare.json()["api_key"]},
                     metering_point="B").status_code == 200
        assert _drop(client, hdr, metering_point="C").status_code == 200
    rows_ = "hourly load rows of one metering point hard deleted"
    assert _actors(caplog) == [
        ("hourly load hard deleted", "user:ops@acme.test"),
        (rows_, f"token:{bare.json()['id']}"), (rows_, "org_key")]
