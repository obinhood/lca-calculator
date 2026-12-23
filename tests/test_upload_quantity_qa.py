"""A non-finite quantity in an uploaded CSV is a data error the upload names, and is never
stored as a figure (UNC-14, and the CSV half of BND-01).

pandas reads 'inf', 'Infinity', '+inf' and 'INF' (and '-inf') as float infinity. The
upload's QA flagged negative, zero and missing quantities but not +infinity, so the
response said issues=[]; and the row was stored with quantity=inf, after which GET
/activities and GET /organisations/export answered 500 ('Out of range float values are
not JSON compliant') for the whole tenant.

Priced against the demo catalogue's GB electricity factor, read from GET /factors.
"""
import shutil

import pytest

from tests.test_demo_seed import _api_over, _sql, migrated_db  # noqa: F401  (fixture)

NON_FINITE = "Non-finite quantities in rows: [0] (kept; excluded from totals as data errors"


@pytest.fixture
def api(migrated_db, tmp_path):  # noqa: F811
    path = tmp_path / "app.db"
    shutil.copy(migrated_db, path)
    with _api_over(path) as client:
        made = client.post("/organisations", params={"name": "Quantities"})
        assert made.status_code == 200, made.text
        yield client, {"X-API-Key": made.json()["api_key"]}, path


def _upload(client, hdr, quantity):
    body = ("date,category,subcategory,description,quantity,unit,geo\n"
            f"2025-03-01,electricity,,meter A,{quantity},kWh,GB\n"
            "2025-03-02,electricity,,meter B,5,kWh,GB\n")
    r = client.post("/activities/upload_csv", headers=hdr,
                    files={"file": ("q.csv", body.encode(), "text/csv")})
    assert r.status_code == 200, r.text
    return r.json()


def _electricity(client, hdr):
    """The demo catalogue's GB electricity figure, kg CO2e per kWh, as GET /factors lists
    it. Read, not copied: re-keying the catalogue (its combustion CH4 at the non-fossil
    GWP, say) moves it, and a copy then fails every test here that prices a line, for a
    reason none of them tests."""
    found = [f["value"] for f in client.get("/factors", headers=hdr).json()["factors"]
             if (f["cat"], f["geo"], f["unit"]) == ("electricity", "GB", "kWh")]
    assert len(found) == 1, found
    return found[0]


SPELLINGS = ["inf", "Infinity", "+inf", "INF", "-inf", "-Infinity"]


@pytest.mark.parametrize("quantity", SPELLINGS)
def test_a_non_finite_quantity_is_a_named_data_error(api, quantity):
    client, hdr, path = api
    upload = _upload(client, hdr, quantity)
    assert upload["records_ingested"] == 2, upload
    assert [i for i in upload["issues"] if i.startswith(NON_FINITE)], upload["issues"]
    # One issue per row: -inf is not ALSO reported as a negative quantity it no longer
    # holds, and the stored NULL is not reported as a quantity the file left blank.
    assert not [i for i in upload["issues"]
                if i.startswith(("Negative quantities", "Missing quantities"))], upload["issues"]


@pytest.mark.parametrize("quantity", SPELLINGS)
def test_a_non_finite_quantity_is_stored_with_no_quantity_and_every_read_answers(api,
                                                                                quantity):
    client, hdr, path = api
    _upload(client, hdr, quantity)
    for read in ("/activities", "/organisations/export"):
        r = client.get(read, headers=hdr)
        assert r.status_code == 200, (read, r.status_code, r.text[:200])
    assert _sql(path, "SELECT description, quantity FROM activities ORDER BY id") == [
        ("meter A", None), ("meter B", 5.0)]
    run = client.post("/calculate/run", headers=hdr).json()
    # Only meter B is priced, 5 kWh at the electricity factor; meter A is a data error.
    assert run["total_co2e"] == pytest.approx(5 * _electricity(client, hdr), rel=1e-9), run
    assert run["coverage"]["data_errors"] == 1, run["coverage"]


@pytest.mark.parametrize("quantity,issue,stored", [
    ("-3", "Negative quantities in rows: [0] (kept; excluded from totals as data errors)",
     -3.0),
    ("nan", "Missing quantities in rows: [0] (kept; excluded from totals as data errors)",
     None),
    ("", "Missing quantities in rows: [0] (kept; excluded from totals as data errors)", None),
    ("7", None, 7.0),
])
def test_the_other_quantities_are_reported_as_they_always_were(api, quantity, issue, stored):
    """Controls: each other kind of quantity keeps its own issue, or none."""
    client, hdr, path = api
    upload = _upload(client, hdr, quantity)
    assert not [i for i in upload["issues"] if i.startswith("Non-finite")], upload["issues"]
    assert (issue in upload["issues"]) if issue else upload["issues"] == [], upload["issues"]
    assert _sql(path, "SELECT quantity FROM activities ORDER BY id") == [(stored,), (5.0,)]


def test_a_quantity_whose_conversion_overflows_is_a_data_error_not_a_failed_run(api):
    """1e308 MWh is a finite quantity, but 1e311 kWh is not a double: convert() returned
    infinity, the engine wrote a NaN into a NOT NULL column, and POST /calculate/run
    answered 500 for the whole tenant."""
    from app.services.units import QuantityError, convert
    client, hdr, path = api
    body = ("date,category,subcategory,description,quantity,unit,geo\n"
            "2025-03-01,electricity,,meter A,1e308,MWh,GB\n"
            "2025-03-02,electricity,,meter B,5,kWh,GB\n")
    r = client.post("/activities/upload_csv", headers=hdr,
                    files={"file": ("big.csv", body.encode(), "text/csv")})
    assert r.status_code == 200, r.text
    run = client.post("/calculate/run", headers=hdr)
    assert run.status_code == 200, run.text[:300]
    # Only meter B is priced, 5 kWh at the electricity factor; meter A is a data error.
    assert run.json()["total_co2e"] == pytest.approx(5 * _electricity(client, hdr),
                                                     rel=1e-9), run.json()
    assert run.json()["coverage"]["data_errors"] == 1, run.json()["coverage"]
    error = run.json()["exclusions"][0]["error"]
    assert "not a finite number" in error, error
    # Directly: refused by type, and the control just below the limit still converts.
    try:
        convert(1e308, "MWh", "kWh")
        raise AssertionError("an overflowing conversion was returned")
    except QuantityError:
        pass
    assert convert(1e300, "MWh", "kWh") == pytest.approx(1e303, rel=1e-12)
