"""The consumption window in an activity CSV is stored as uploaded, or the file is refused.

POST /activities/upload_csv read `coverage_start` and `coverage_end` from each row, but
`parse_csv` returned only its canonical columns, so both were always NULL. A gas bill
dated 2026-01-05 that covered December 2025 was attributed wholly by its date: the
FY2025 run showed 0 kg and the FY2026 run 1000 kg, and the upload reported no issue.
The window decides period membership and proration (calc.activities_in_scope,
calc.coverage_overlap), overlap screening, and is part of the activity fingerprint.

Expected figures are worked by hand beside each test; stored values and run totals are
read back from the database, never from the request.
"""
import io
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_mod
from app.database import Base
from app.models import ActivityRecord, CalculationRun, EmissionFactor
from app.services.calc import activities_fingerprint

HEADER = "date,category,subcategory,description,quantity,unit,geo"
WINDOWED = HEADER + ",coverage_start,coverage_end\n"


class _Env:
    """A fresh SQLite database behind the real API, with one factor: gas, GB, 1.0 kg
    CO2e per kWh. Creating a second _Env re-points the app at the new database."""

    def __init__(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                               poolclass=StaticPool)
        Base.metadata.create_all(engine)
        self.Session = sessionmaker(bind=engine)

        def override_get_db():
            s = self.Session()
            try:
                yield s
            finally:
                s.close()

        main_mod.app.dependency_overrides[main_mod.get_db] = override_get_db
        self.client = TestClient(main_mod.app)
        with self.Session() as s:
            s.add(EmissionFactor(source="T", version="1", geography="GB", year=2025,
                                 category="gas", subcategory="", unit="kWh",
                                 gwp_set="AR6", value=1.0))
            s.commit()
        key = self.client.post("/organisations", params={"name": "A"}).json()["api_key"]
        self.hdr = {"X-API-Key": key}

    def upload(self, body, name="bills.csv"):
        return self.client.post("/activities/upload_csv", headers=self.hdr, files={
            "file": (name, io.BytesIO(body.encode()), "text/csv")})

    def stored(self):
        with self.Session() as s:
            return [(a.date, a.category, a.subcategory, a.description, a.quantity, a.unit,
                     a.geo, a.source_file, a.coverage_start, a.coverage_end, a.factor_id,
                     a.mapping_status)
                    for a in s.query(ActivityRecord).order_by(ActivityRecord.id)]

    def windows(self):
        return [w[8:10] for w in self.stored()]

    def run(self, start=None, end=None):
        """(total_co2e, total_activities, activities_fingerprint) of a new run, scoped to
        [start, end] when given."""
        params = {}
        if start:
            params["reporting_period_id"] = self.client.post(
                "/reporting_periods", headers=self.hdr,
                params={"label": start, "start_date": start, "end_date": end}).json()["id"]
        r = self.client.post("/calculate/run", headers=self.hdr, params=params)
        assert r.status_code == 200, r.text
        with self.Session() as s:
            run = s.query(CalculationRun).order_by(CalculationRun.id.desc()).first()
            return run.total_co2e, run.total_activities, run.activities_fingerprint


@pytest.fixture
def fresh():
    """fresh() -> a new _Env. Use one at a time: each re-points the app."""
    yield _Env
    main_mod.app.dependency_overrides.clear()


def _act(id, qty, date, cs=None, ce=None):
    """An activity as the fingerprint reads it, every field written out by hand."""
    return SimpleNamespace(id=id, factor_id=1, quantity=qty, unit="kWh", date=date,
                           category="gas", ghgp_category=None, entity_id=None,
                           coverage_start=cs, coverage_end=ce, scope=None)


# --- the window is stored, and moves the emissions ------------------------------------

def test_a_window_is_stored_as_uploaded(fresh):
    env = fresh()
    r = env.upload(WINDOWED + "2026-01-05,gas,,December gas,1000,kWh,GB,2025-12-01,2025-12-31\n"
                              "2026-01-05,gas,,One day,10,kWh,GB,2025-12-24,2025-12-24\n")
    assert r.status_code == 200, r.text
    assert r.json()["issues"] == []
    assert env.windows() == [("2025-12-01", "2025-12-31"), ("2025-12-24", "2025-12-24")]


def test_the_emissions_land_in_the_period_the_window_covers(fresh):
    """1.0 kg/kWh. Bill A: 1000 kWh, dated 5 Jan 2026, covering 1-31 Dec 2025 — wholly
    FY2025. Bill B: 3200 kWh, dated 20 Jan 2026, covering 15 Dec 2025 - 15 Jan 2026:
    32 inclusive days, 17 in December, so 3200 x 17/32 = 1700 kg in FY2025 and
    3200 x 15/32 = 1500 kg in FY2026.
    FY2025 = 1000 + 1700 = 2700 kg; FY2026 = 1500 kg; together 4200, the whole of both.
    With the windows dropped, FY2025 was 0 kg and FY2026 4200 kg."""
    env = fresh()
    env.upload(WINDOWED + "2026-01-05,gas,,Bill A,1000,kWh,GB,2025-12-01,2025-12-31\n"
                          "2026-01-20,gas,,Bill B,3200,kWh,GB,2025-12-15,2026-01-15\n")
    fy25, n25, _ = env.run("2025-01-01", "2025-12-31")
    fy26, n26, _ = env.run("2026-01-01", "2026-12-31")
    assert (fy25, n25) == (pytest.approx(2700.0), 2)
    assert (fy26, n26) == (pytest.approx(1500.0), 1)


def test_day_first_dates_in_the_window_read_as_the_date_column_does(fresh):
    """The same fixed per-row policy as `date`: ISO first, then day-first, never inferred
    from sibling rows. "01/12/2025" is 1 December, beside "13/12/2025" or not; "2025-12-1"
    is zero-padded."""
    env = fresh()
    r = env.upload(WINDOWED +
                   "05/01/2026,gas,,UK bill,1000,kWh,GB,01/12/2025,31/12/2025\n"
                   "05/01/2026,gas,,Sibling,10,kWh,GB,13/12/2025,02/01/2026\n"
                   "2026-01-05,gas,,Mixed,10,kWh,GB,2025-12-1,05.01.2026\n")
    assert r.status_code == 200, r.text
    assert env.windows() == [("2025-12-01", "2025-12-31"), ("2025-12-13", "2026-01-02"),
                             ("2025-12-01", "2026-01-05")]
    assert [s[0] for s in env.stored()] == ["2026-01-05"] * 3


def test_a_window_changes_the_run_fingerprint(fresh):
    """The window is part of the activity fingerprint (v5+), so the same bill uploaded
    with and without one must not produce the same fingerprint."""
    plain = fresh()
    plain.upload(HEADER + "\n2026-01-05,gas,,December gas,1000,kWh,GB\n")
    _, _, without = plain.run()
    windowed = fresh()
    windowed.upload(WINDOWED + "2026-01-05,gas,,December gas,1000,kWh,GB,2025-12-01,2025-12-31\n")
    _, _, with_window = windowed.run()
    assert without == activities_fingerprint([_act(1, 1000.0, "2026-01-05")])
    assert with_window == activities_fingerprint(
        [_act(1, 1000.0, "2026-01-05", "2025-12-01", "2025-12-31")])
    assert with_window != without


# --- a window that cannot be stored as written refuses the file -----------------------

ROW = "2026-01-05,gas,,Bill,1000,kWh,GB,{},{}\n"


@pytest.mark.parametrize("start,end,reason", [
    ("2025-12-01", "", "only coverage_start is given"),
    ("", "2025-12-31", "only coverage_end is given"),
    ("2025-13-01", "2025-12-31", "coverage_start '2025-13-01' is not a date"),
    ("2025-12-01", "31/02/2026", "coverage_end '31/02/2026' is not a date"),
    ("December", "2025-12-31", "coverage_start 'December' is not a date"),
    ("2025-12-31", "2025-12-01", "coverage_end 2025-12-01 precedes coverage_start 2025-12-31"),
    ("31/12/2025", "01/12/2025", "coverage_end 2025-12-01 precedes coverage_start 2025-12-31"),
], ids=["start_only", "end_only", "bad_start", "bad_end", "words", "reversed",
        "reversed_day_first"])
def test_a_window_that_cannot_be_stored_refuses_the_file(fresh, start, end, reason):
    """The rules POST /activities/coverage_window applies: both dates or neither, each a
    date, end on or after start. A row that breaks one is never stored without its
    window; the upload is one transaction, so the file is refused and nothing stored."""
    env = fresh()
    r = env.upload(WINDOWED + ROW.format("2025-11-01", "2025-11-30")
                   + ROW.format(start, end))
    assert r.status_code == 400, r.text
    body = r.json()
    assert reason in body["detail"] and "nothing in this file was stored" in body["detail"]
    ctx = body["error"]["context"]
    assert ctx["refused"] == 1
    assert ctx["refusals"] == [{"row": 1, "coverage_start": start, "coverage_end": end,
                                "reason": ctx["refusals"][0]["reason"]}]
    assert reason in ctx["refusals"][0]["reason"]
    assert env.stored() == []


def test_every_refused_row_is_named_and_the_corrected_file_then_uploads(fresh):
    """Two bad rows of three: both are named with their reasons. Nothing was stored, so
    the corrected file is not caught by the already-uploaded check, and stores all
    three rows once."""
    env = fresh()
    bad = (WINDOWED + ROW.format("2025-12-01", "") + ROW.format("2025-11-01", "2025-11-30")
           + ROW.format("2025-12-31", "2025-12-01"))
    r = env.upload(bad)
    assert r.status_code == 400
    ctx = r.json()["error"]["context"]
    assert ctx["refused"] == 2 and [x["row"] for x in ctx["refusals"]] == [0, 2]
    assert env.stored() == []
    good = bad.replace("2025-12-01,\n", "2025-12-01,2025-12-31\n").replace(
        "2025-12-31,2025-12-01", "2025-12-01,2025-12-31")
    assert env.upload(good).status_code == 200
    assert env.windows() == [("2025-12-01", "2025-12-31"), ("2025-11-01", "2025-11-30"),
                             ("2025-12-01", "2025-12-31")]


def test_a_file_with_only_one_window_column_refuses_the_rows_that_use_it(fresh):
    env = fresh()
    r = env.upload(HEADER + ",coverage_start\n"
                   "2026-01-05,gas,,Bill,1000,kWh,GB,2025-12-01\n"
                   "2026-01-05,gas,,No window,10,kWh,GB,\n")
    assert r.status_code == 400
    assert [x["row"] for x in r.json()["error"]["context"]["refusals"]] == [0]
    assert env.stored() == []


# --- positive controls: a file without a window behaves exactly as before -------------

PLAIN = ("2026-01-05,gas,,December gas,1000,kWh,GB\n"
         "05/01/2026,gas,,Day-first date,10,kWh,GB\n"
         ",gas,,No date,5,kWh,GB\n")
PLAIN_STORED = [
    ("2026-01-05", "gas", "", "December gas", 1000.0, "kWh", "GB", "bills.csv", None, None,
     1, "auto"),
    ("2026-01-05", "gas", "", "Day-first date", 10.0, "kWh", "GB", "bills.csv", None, None,
     1, "auto"),
    ("", "gas", "", "No date", 5.0, "kWh", "GB", "bills.csv", None, None, 1, "auto"),
]
PLAIN_RESPONSE = {"records_ingested": 3, "organisation_id": 1,
                  "mapping": {"auto": 3, "needs_review": 0, "unmapped": 0},
                  "issues": ["Missing/unparseable dates in rows: [2] (kept; excluded "
                             "from period-scoped runs as data errors)"]}
PLAIN_FINGERPRINT = [_act(1, 1000.0, "2026-01-05"), _act(2, 10.0, "2026-01-05"),
                     _act(3, 5.0, "")]


@pytest.mark.parametrize("header,rows", [
    (HEADER + "\n", PLAIN),
    (WINDOWED, PLAIN.replace("\n", ",,\n")),
    (WINDOWED, PLAIN.replace("\n", ",N/A, \n")),
], ids=["no_window_columns", "blank_window_columns", "placeholder_window_cells"])
def test_a_file_without_a_window_is_stored_and_fingerprinted_as_before(fresh, header, rows):
    """Pinned from the upload as it was before windows were read: the same response,
    the same stored rows (both window columns NULL, never ""), the same fingerprint.
    Blank window cells, or pandas' placeholders for a missing value, are no window."""
    env = fresh()
    r = env.upload(header + rows)
    assert (r.status_code, r.json()) == (200, PLAIN_RESPONSE)
    assert env.stored() == PLAIN_STORED
    _, n, fingerprint = env.run()
    assert n == 3
    assert fingerprint == activities_fingerprint(PLAIN_FINGERPRINT)


def test_without_a_window_the_bill_is_still_attributed_by_its_date(fresh):
    """The other half of the control: no window, no proration, membership by `date`."""
    env = fresh()
    env.upload(HEADER + "\n2026-01-05,gas,,December gas,1000,kWh,GB\n")
    assert env.run("2025-01-01", "2025-12-31")[:2] == (0.0, 0)
    assert env.run("2026-01-01", "2026-12-31")[:2] == (pytest.approx(1000.0), 1)


# --- the parser on its own -------------------------------------------------------------

def test_parse_csv_carries_the_window_and_refuses_with_every_reason():
    from app.services.ingestion import CoverageWindowRefused, parse_csv
    ok = parse_csv((WINDOWED + ROW.format("01/12/2025", "2025-12-31")
                    + ROW.format("", "")).encode(), "a.csv")
    assert ok[["coverage_start", "coverage_end"]].values.tolist() == [
        ["2025-12-01", "2025-12-31"], ["", ""]]
    with pytest.raises(CoverageWindowRefused) as exc:
        parse_csv((WINDOWED + ROW.format("2025-02-30", "")).encode(), "b.csv")
    (refusal,) = exc.value.refusals
    assert refusal["row"] == 0
    assert "coverage_start '2025-02-30' is not a date" in refusal["reason"]
    assert "only coverage_start is given" in refusal["reason"]
