"""Load stored under an id an earlier upload misread is never summed with the true meter.

Before the CSV upload read metering_point as text, pandas typed it: "1001" was stored as
"1001.0" in a file with one blank meter cell, "007" as "7", a meter named "NA" as
"default". Those rows cannot be re-read — the file is gone — and their ids are not
rewritten: "007" and "7" may be two real meters. Instead an hour two metering points
both hold is withheld when one may be the other misread and that one's row was written
before ids were read as text (`metering_point_verbatim` NULL). Both are listed by id;
deleting the misread rows, or re-uploading a real meter's hours, restores the hour.

Legacy rows are planted directly, as the old upload stored them. Expected figures are
worked by hand beside each test; every value is read back from the report.
"""
import importlib.util
import pathlib

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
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
    made = [HourlyLoad(organisation_id=org, metering_point=p, hour_start=T.format(h),
                       kwh=k, grid_region="GB", source_format="csv") for p, h, k in rows_]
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


def test_the_reviewers_day_already_stored_twice_is_withheld_then_corrected(env):
    """What the old upload stored for the 48.5 kWh report: meter 1001's day as "1001"
    (24 x 1 kWh), the re-sent day as "1001.0" (24 x 1 kWh), and the unnamed sub-meter's
    0.5 kWh at 00:00. Every hour holds both names, so every hour is withheld: nothing
    is scored, 24 hours are listed. Deleting the 24 "1001.0" rows leaves 24.5 kWh,
    complete."""
    client, hdr, period, _ = env
    _plant(*[("1001", h, 1.0) for h in range(24)])
    misread = _plant(*[("1001.0", h, 1.0) for h in range(24)])
    _plant(("default", 0, 0.5))
    body = _report(client, hdr, period)
    assert body["available"] is False and "withheld as ambiguous" in body["reason"]
    assert body["ambiguous_hours"] == 24
    first = [a for a in body["ambiguous_load"] if a["hour"] == T.format(0)]
    assert [(a["metering_point"], a["may_be_the_same_meter_as"], a["kwh"],
             a["id_read_as_text"]) for a in first] == [
        ("1001", ["1001.0"], [1.0], [None]), ("1001.0", ["1001"], [1.0], [None])]
    assert first[1]["ids"] == [misread[0]]
    for rid in misread:
        assert client.delete(f"/hourly/loads/{rid}", headers=hdr).status_code == 200
    body = _report(client, hdr, period)
    assert body["cfe"]["total_load_kwh"] == 24.5
    assert body["hour_coverage"]["complete"] is True
    assert body["hour_coverage"]["ambiguous_hours"] == 0


def test_only_the_hours_both_names_hold_are_withheld(env):
    """Legacy "1001" holds 00-01 at 1 kWh, legacy "1001.0" holds 01-02 at 4 kWh. Hour 01
    is withheld; 00 scores 1 kWh and 02 scores 4 — each held under one name only."""
    client, hdr, period, _ = env
    _plant(("1001", 0, 1.0), ("1001", 1, 1.0), ("1001.0", 1, 4.0), ("1001.0", 2, 4.0))
    body = _report(client, hdr, period)
    assert _hours(body) == [("00", 1.0), ("02", 4.0)]
    cov = body["hour_coverage"]
    assert cov["ambiguous_hours"] == 1 and cov["complete"] is False
    assert "two ids an earlier upload read differently" in cov["warning"]


def test_a_legacy_7_beside_meter_007_stored_as_given_is_withheld(env):
    """The old upload stored "007" as "7". Meter 007's 00:00 (2 kWh) re-sent now is
    stored as "007" beside the legacy "7" (2 kWh): summed it would read 4."""
    client, hdr, period, _ = env
    _plant(("7", 0, 2.0))
    _csv(client, hdr, H + f"{T.format(0)},2,GB,007\n{T.format(1)},3,GB,007\n")
    body = _report(client, hdr, period)
    assert _hours(body) == [("01", 3.0)]
    [a, b] = body["hour_coverage"]["ambiguous_load"]
    assert (a["metering_point"], a["id_read_as_text"]) == ("007", [True])
    assert (b["metering_point"], b["id_read_as_text"]) == ("7", [None])


def test_a_legacy_default_beside_meter_na_is_withheld(env):
    """The old upload stored meter "NA" as "default". Meter NA re-sent now is "NA"."""
    client, hdr, period, _ = env
    _plant(("default", 0, 5.0))
    _csv(client, hdr, H + f"{T.format(0)},5,GB,NA\n")
    body = _report(client, hdr, period)
    assert body["available"] is False
    assert [a["metering_point"] for a in body["ambiguous_load"]] == ["NA", "default"]


@pytest.mark.parametrize("legacy,given", [
    ("007", "7"),        # a stored "007" was never "7" misread: pandas adds no zeros
    ("7.50", "7.5"),     # "7.50" is not how a float prints
])
def test_a_legacy_id_pandas_could_not_have_written_is_another_meter(env, legacy, given):
    """2 + 3 kWh at 00:00, summed: two meters."""
    client, hdr, period, _ = env
    _plant((legacy, 0, 2.0))
    _csv(client, hdr, H + f"{T.format(0)},3,GB,{given}\n")
    body = _report(client, hdr, period)
    assert _hours(body) == [("00", 5.0)]
    assert body["hour_coverage"]["ambiguous_hours"] == 0


def test_two_ids_stored_as_given_are_two_meters(env):
    """Meters "007" and "7" both uploaded as text: 2 + 3 = 5 kWh at 00:00."""
    client, hdr, period, rows = env
    _csv(client, hdr, H + f"{T.format(0)},2,GB,007\n{T.format(0)},3,GB,7\n")
    assert {p: r.metering_point_verbatim for (p, _), r in rows().items()} == {
        "007": True, "7": True}
    body = _report(client, hdr, period)
    assert _hours(body) == [("00", 5.0)]
    assert body["hour_coverage"]["ambiguous_hours"] == 0


def test_re_uploading_the_legacy_meter_says_it_is_a_meter_of_its_own(env):
    """Legacy "7" (2 kWh) beside "007" (3 kWh) is withheld. If "7" is a real meter, its
    hour uploaded again is stored over the legacy row as given: 2 + 3 = 5 kWh."""
    client, hdr, period, _ = env
    _plant(("7", 0, 2.0))
    _csv(client, hdr, H + f"{T.format(0)},3,GB,007\n")
    assert _report(client, hdr, period)["available"] is False
    assert _csv(client, hdr, H + f"{T.format(0)},2,GB,7\n")["replaced"] == 1
    body = _report(client, hdr, period)
    assert _hours(body) == [("00", 5.0)]


def test_two_legacy_exact_eans_are_two_meters(env):
    """Clean integer columns stored 18-digit ids exactly; 1 + 2 kWh at 00:00."""
    client, hdr, period, _ = env
    _plant(("871687120000000001", 0, 1.0), ("871687120000000002", 0, 2.0))
    assert _hours(_report(client, hdr, period)) == [("00", 3.0)]


def test_a_green_button_import_stores_its_meter_as_given(env):
    from tests.green_button_util import RESIDENTIAL, post, read_fixture
    client, hdr, _, rows = env
    assert post(client, hdr, read_fixture(RESIDENTIAL)).status_code == 200
    assert {r.metering_point_verbatim for r in rows().values()} == {True}


# --- the migration ------------------------------------------------------------------------

def _migration():
    path = next(pathlib.Path("migrations/versions").glob("905ab3d65268_*.py"))
    spec = importlib.util.spec_from_file_location("m905ab3d65268", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_migration_adds_the_column_and_back_fills_nothing():
    """A row stored before keeps its id and reads NULL (unknown); the downgrade drops
    the column and keeps the row."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        o = Organisation(name="legacy")
        db.add(o); db.commit()
        org = o.id
    with engine.begin() as conn:      # the table as the previous revision left it
        conn.exec_driver_sql("ALTER TABLE hourly_loads DROP COLUMN metering_point_verbatim")
        conn.exec_driver_sql(
            "INSERT INTO hourly_loads (organisation_id, metering_point, hour_start, kwh, "
            f"grid_region) VALUES ({org}, '1001.0', '2027-01-01T00:00:00', 1.0, 'GB')")
    mod = _migration()
    assert mod.down_revision == "431092e0db2e"
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
    with Session() as db:
        [row] = db.query(HourlyLoad).all()
        assert (row.metering_point, row.metering_point_verbatim) == ("1001.0", None)
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            mod.downgrade()
    cols = {c["name"] for c in inspect(engine).get_columns("hourly_loads")}
    assert "metering_point_verbatim" not in cols and "metering_point" in cols
