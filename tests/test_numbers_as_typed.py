"""A number sent as text is stored as the number it shows, or refused.

Python and Pydantic read an underscore between digits as a separator. Measured on 59c95f48:
- POST /removals?quantity_tco2e=1_0 answered 200 and stored 10.0 t;
- POST /reporting_periods/1_0/freeze froze period 10, and every id in a path was read so;
- POST /market_instruments?kg_co2e_per_kwh=0_1&coverage_kwh=1_000 stored 1.0 and 1000.0,
  and an FX rate of 1_2 for the year 2_024 was stored as 12.0 for 2024;
- GET /reports/series_screen_history?period_ids=1_0,1_1,1_2 compared periods 10, 11, 12;
- POST /hourly/loads stored the cell 1_000 as 1000.0 kWh, and a column of True as 1.0,
  where the activity upload refused the first and stored the second as 1.0 too;
- a factor file's 0_1 loaded a factor of 1, and the DEFRA and USEEIO adapters, which drop
  every comma, loaded "1,5" as 15 and "0,048" as 48.

The walk asks every numeric parameter of every operation, so a route added tomorrow is
asked the same day. Every expected figure is the one written in the request or the file.
"""
import enum
import re
from decimal import Decimal
from typing import Annotated, List, Optional, Union, get_args

import pytest
from fastapi import FastAPI, Query
from fastapi.testclient import TestClient
from pydantic import BaseModel, TypeAdapter, ValidationError

from app import main as main_mod
from app.database import Base, _make_engine
from app.ef_catalog.loaders.base import load_factors
from app.ef_catalog.loaders.defra import parse_defra_flat_csv
from app.ef_catalog.loaders.generic import parse_generic_csv
from app.ef_catalog.loaders.useeio import parse_useeio_csv
from app.models import (
    ActivityRecord, EmissionFactor, HourlyLoad, MarketInstrument, RemovalRecord,
    ReportingPeriod)
from app.services.request_boundary import column_int
from tests.report_gates_util import HEADER, seeded  # noqa: F401  (fixture)
from tests.report_gates_util import api as gates  # noqa: F401  (fixture)
from tests.request_boundary_util import api, names_input, operations, refusal

UNDERSCORE = "written without an underscore"


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = _make_engine(f"sqlite:///{tmp_path / 'numbers.db'}",
                          connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with api(engine, monkeypatch) as e:
        yield e
    engine.dispose()


def _all(env, model):
    with env.Session() as s:
        return s.query(model).order_by(model.id).all()


# --- the path and the query string, on every route ----------------------------------------

def _holds_a_number(schema, doc) -> bool:
    """An integer or a number at any depth of a parameter's schema, its $ref followed."""
    if isinstance(schema, list):
        return any(_holds_a_number(s, doc) for s in schema)
    if not isinstance(schema, dict):
        return False
    if "$ref" in schema:
        schema = doc["components"]["schemas"][schema["$ref"].rsplit("/", 1)[-1]]
    return schema.get("type") in ("integer", "number") or any(
        _holds_a_number(s, doc) for s in schema.values())


def test_every_numeric_parameter_refuses_an_underscore_naming_it(env):
    failures, asked, doc = [], 0, main_mod.app.openapi()
    for op in operations():
        hdr = env.every(op)
        for where in ("path", "query"):
            for name in [p["name"] for p in op.doc.get("parameters", [])
                         if p["in"] == where and _holds_a_number(p["schema"], doc)]:
                url = op.url(**{name: "1_0"}) if where == "path" else op.url()
                r = env.c.request(op.method, url, headers=hdr,
                                  params={name: "1_0"} if where == "query" else None)
                asked += 1
                if not (names_input(r, op, name) and UNDERSCORE in refusal(r)[1]):
                    failures.append(f"{op.method} {op.path} [{where} {name}]: "
                                    f"{r.status_code} {r.text[:120]}")
    assert asked > 250, asked
    assert failures == [], f"{len(failures)} of {asked}:\n" + "\n".join(failures[:40])


class Ten(enum.IntEnum):
    ten = 10


@pytest.mark.parametrize("declared,read", [(List[int], [10]), (Union[int, float], 10),
                                           (Decimal, 10), (Ten, 10),
                                           (Optional[List[float]], [10.0])])
def test_a_number_the_rule_does_not_reach_would_be_asked_by_the_walk(declared, read):
    """`number_text.number_field` knows an int and a float, Optional or Annotated. These read
    1_0 as 10, and no route declares one. The walk above asks every parameter whose schema
    holds a number at any depth, so the first route to declare one of them fails it."""
    app = FastAPI()
    app.router.route_class = main_mod.app.router.route_class

    @app.get("/q")
    def q(n: declared = Query(...)):
        return n

    [parameter] = app.openapi()["paths"]["/q"]["get"]["parameters"]
    assert TestClient(app).get("/q", params={"n": "1_0"}).json() == read
    assert _holds_a_number(parameter["schema"], app.openapi())


REMOVAL = {"removal_category": "technological", "method": "dac", "scope": "1",
           "quantification_method": "metered", "monitoring_method": "well_7_logging"}


def test_a_removal_of_1_0_tonnes_is_not_ten(env):
    """1_0 is refused and nothing is stored; 10 stores 10.0. The names beside it hold
    underscores and are stored as sent."""
    r = env.c.post("/removals", headers=env.owner, params={**REMOVAL, "quantity_tco2e": "1_0"})
    assert r.status_code == 422, r.text
    assert r.json()["error"]["fields"][0]["name"] == "quantity_tco2e"
    assert "'1_0'" in r.json()["detail"]
    assert _all(env, RemovalRecord) == []
    r = env.c.post("/removals", headers=env.owner, params={
        **REMOVAL, "quantity_tco2e": "10", "storage_medium": "1_0"})
    assert r.status_code == 200, r.text
    (kept,) = _all(env, RemovalRecord)
    assert (kept.quantity_tco2e, kept.storage_medium, kept.monitoring_method) == (
        10.0, "1_0", "well_7_logging")


def test_the_path_id_1_0_is_not_period_ten(env):
    """Ten periods. Freezing 1_0 froze the tenth."""
    for n in range(10):
        r = env.c.post("/reporting_periods", headers=env.owner, params={
            "label": f"FY{n}", "start_date": f"20{10 + n}-01-01", "end_date": f"20{10 + n}-12-31"})
        assert r.status_code == 200, r.text
    r = env.c.post("/reporting_periods/1_0/freeze", headers=env.owner)
    assert r.status_code == 422, r.text
    assert [bool(p.frozen) for p in _all(env, ReportingPeriod)] == [False] * 10


def test_an_id_the_boundary_leaves_to_the_tenant_rule_is_held_to_it_too(env):
    """RESOLVED_AS_MISSING ids have no range at the boundary. Voiding credit 1_0 would have
    voided credit 10."""
    for path, body in (("/credits/1_0/void", {"reason": "typed twice"}),
                       ("/removals/1_0/void", {"reason": "typed twice"}),
                       ("/activities/1_0/void", {"reason": "typed twice"}),
                       ("/credits/1_0/retire", None)):
        r = env.c.post(path, headers=env.owner, json=body)
        assert r.status_code == 422 and UNDERSCORE in r.text, (path, r.text)
    r = env.c.post("/calculate/run", headers=env.owner, params={"reporting_period_id": "1_0"})
    assert r.status_code == 422 and UNDERSCORE in r.text, r.text
    r = env.c.post(f"/credits/{2 ** 40}/void", headers=env.owner, json={"reason": "typed twice"})
    assert r.status_code == 404, r.text                   # as before: it exists nowhere


def test_the_check_of_an_engagements_reader_reads_the_id_as_the_route_does():
    """It runs before validation, and read engagement 1_0 as 10, whose reader it admitted."""
    assert (column_int("1_0"), column_int("10")) == (None, 10)


def test_a_history_of_periods_listed_in_one_parameter_is_held_to_it(env):
    r = env.c.get("/reports/series_screen_history", headers=env.owner,
                  params={"period_ids": "1_0,1_1,1_2"})
    assert (r.status_code, r.json()["detail"]) == (400, "period_ids must be integers"), r.text


def test_an_export_and_a_compliance_check_read_the_input_as_the_report_does(gates):
    """SECR's intensity denominator, read by /export and /compliance through the report's
    own fields. 10 FTE is taken by all three."""
    o = gates.org("Exports")
    o.upload([("2025-02-01", "electricity", "", "office", 1000, "kWh", "GB")])
    run = o.run()
    for path in ("/reports/secr", "/export/secr", "/compliance/secr"):
        given = {"run_id": run, "intensity_denominator_unit": "FTE"}
        r = o.get(path, **given, intensity_denominator="1_0")
        assert r.status_code == 422 and UNDERSCORE in r.text, (path, r.text[:300])
        assert r.json()["error"]["fields"][0]["name"] == "intensity_denominator", path
        assert o.get(path, **given, intensity_denominator="10").status_code == 200, path


def test_spellings_that_read_as_the_number_they_show_are_kept(env):
    """A space around it, a plus, an exponent, a leading zero: each shows the number stored."""
    for text, value in ((" 10 ", 10.0), ("+5", 5.0), ("1e3", 1000.0), ("007", 7.0)):
        r = env.c.post("/market_instruments", headers=env.owner, params={
            "instrument_type": "supplier_specific", "kg_co2e_per_kwh": "0.1",
            "coverage_kwh": text, "market": "GB",
            "start_date": "2025-01-01", "end_date": "2025-12-31"})
        assert r.status_code == 200, (text, r.text)
        assert _all(env, MarketInstrument)[-1].coverage_kwh == value


def _numbers_of(model, seen):
    """(model, field name, field) for every int or float `model` declares, at any depth."""
    if model in seen:
        return
    seen.add(model)
    for name, f in model.model_fields.items():
        stack, kinds = [f.annotation], set()
        while stack:
            a = stack.pop()
            stack.extend(get_args(a))
            if isinstance(a, type):
                kinds.add(a)
        for k in kinds:
            if issubclass(k, BaseModel):
                yield from _numbers_of(k, seen)
        if kinds & {int, float}:
            yield model, name, f


def test_no_number_in_a_body_is_read_from_text():
    """JSON's grammar has no 1_0, and a body declares its numbers strict, so the text "1_0"
    is refused as text. A lax field added tomorrow would read it as 10."""
    found, seen = [], set()
    for op in operations():
        body = op.route.body_field
        for a in ([] if body is None else [body.field_info.annotation,
                                           *get_args(body.field_info.annotation)]):
            if isinstance(a, type) and issubclass(a, BaseModel):
                found += list(_numbers_of(a, seen))
    assert {n for _, n, _ in found} >= {"equity_share_pct", "entity_id"}, found
    for model, name, f in found:
        with pytest.raises(ValidationError):
            TypeAdapter(Annotated[f.annotation, f]).validate_python("1_0")
            pytest.fail(f"{model.__name__}.{name} reads the text 1_0 as a number")


# --- the CSV uploads ----------------------------------------------------------------------

def _loads(env, *cells):
    body = "hour_start,kwh,grid_region\n" + "".join(
        f"2025-01-01T{h:02d}:00:00Z,{c},GB\n" for h, c in enumerate(cells))
    r = env.c.post("/hourly/loads", headers=env.owner,
                   files={"file": ("loads.csv", body.encode(), "text/csv")})
    assert r.status_code == 200, r.text
    return r.json(), [x.kwh for x in _all(env, HourlyLoad)]


def test_an_hourly_load_of_1_000_is_refused_as_the_activity_upload_refuses_it(env):
    said, stored = _loads(env, "1_000", "5", "1e3", "+7")
    assert said["rejections"] == [{"row": 0, "reason": "non-numeric kwh"}]
    assert stored == [5.0, 1000.0, 7.0]


@pytest.mark.parametrize("cells", [("True", "False"), ("True", "")])
def test_a_load_of_true_is_not_one_kwh(env, cells):
    said, stored = _loads(env, *cells)
    assert said["accepted"] == 0 and stored == [], (said, stored)


@pytest.mark.parametrize("cells", [("True", "False"), ("True", ""), ("1_000", "")])
def test_an_activity_of_true_has_no_quantity(env, cells):
    body = HEADER + "".join(f"2025-02-0{i + 1},electricity,,row {i},{c},kWh,GB\n"
                            for i, c in enumerate(cells))
    r = env.c.post("/activities/upload_csv", headers=env.owner,
                   files={"file": ("a.csv", body.encode(), "text/csv")})
    assert r.status_code == 200, r.text
    assert "Missing quantities in rows: [0, 1] (kept; excluded from totals as data errors)" \
        in r.json()["issues"]
    assert [a.quantity for a in _all(env, ActivityRecord)] == [None, None]


# --- the factor files ---------------------------------------------------------------------

GENERIC = "category,unit,value,year,kg_co2,gas:SF6\n"


@pytest.mark.parametrize("row", ["gas,kWh,0_1,2024,,", "gas,kWh,0.1,2_024,,",
                                 "gas,kWh,0.1,2024,0_1,"])
def test_a_generic_factor_file_refuses_an_underscore(row):
    with pytest.raises(ValueError, match="with no underscore"):
        parse_generic_csv((GENERIC + row + "\n").encode())


def test_a_gas_mass_with_an_underscore_skips_its_row(env):
    """As any gas mass that is no number does. 1_0 kg of SF6 was loaded as 10 kg."""
    rows = parse_generic_csv((GENERIC + "switchgear,kg,24300,2024,,1_0\n"
                              "gas,kWh,0.1,2024,,\n").encode())
    with env.Session() as s:
        done = load_factors(s, rows, source="T", version="2024")
        assert (done["added"], done["skipped"]) == (1, 1), done
        assert [f.value for f in s.query(EmissionFactor).all()] == [0.1]


def _defra(figure):
    return ("Scope,Level 1,Level 2,Level 3,Level 4,Column Text,UOM,GHG/Unit,"
            "GHG Conversion Factor 2024\n"
            f'Scope 1,Fuels,Liquid fuels,Diesel,,,tonnes,kg CO2e,"{figure}"\n').encode()


def _useeio(figure):
    return ("2017 NAICS Code,2017 NAICS Title,GHG,Unit,"
            "Supply Chain Emission Factors with Margins\n"
            f'541110,Lawyers,All GHGs,kg CO2e/2022 USD,"{figure}"\n').encode()


@pytest.mark.parametrize("parse,file", [(parse_defra_flat_csv, _defra),
                                        (parse_useeio_csv, _useeio)])
def test_a_published_figure_is_read_as_printed_or_the_file_is_refused(parse, file):
    """Only a comma that groups thousands is dropped. With no decimal point it must group
    threes, since "0,048" may be 0.048; before a point that is there it can be nothing else,
    whatever the first groups are, and those figures loaded until every comma was held to
    threes. A cell of words is still no figure."""
    for figure, value in (("1,234.5", 1234.5), ("1,234,567", 1234567.0), ("0.048", 0.048),
                          ("-1,234.5", -1234.5), ("+1,234", 1234.0), ("1,234.", 1234.0),
                          ("0,012.50", 12.5), ("0,000.00", 0.0), ("1,234.5E+00", 1234.5),
                          ("1,234.5e-03", 1.2345), ("12,34,567.8", 1234567.8),
                          (" 1,234.50 ", 1234.5), ("1.2E-05", 0.000012)):
        assert [r.value for r in parse(file(figure))] == [value], figure
    for words in ("n/a", "-", "\u2013", "See note 3", "#N/A", "n_a", "(a)"):
        assert parse(file(words)) == [], words
    for figure in ("1_0", "1,5", "0,048", "12,34", "0,123", "0.000,123", "1,234.567,8",
                   "1,2345.6", "1,,234.5", "0,048.", "1,234E3"):
        _refused(parse, file, figure)


@pytest.mark.parametrize("parse,file", [(parse_defra_flat_csv, _defra),
                                        (parse_useeio_csv, _useeio)])
def test_a_cell_that_starts_as_a_number_and_is_not_one_refuses_the_file(parse, file):
    """float() was asked before the commas were, and its refusal read as "no figure here", so
    each of these rows was left out of the catalogue without a word."""
    for figure in ("1.234.567,8", "0,048*", "(0,048)", "1,5 kg", "0.048*", "(1,234.5)",
                   "1 234.5", "1\u202f234.5", "1'234.5", "\u22121,234.5", "$1,234.5", "12%"):
        _refused(parse, file, figure)


@pytest.mark.parametrize("header,year", [
    ("2024", 2024), ("2024_v1", 2024), ("2024 v1.1", 2024), ("(2024)", 2024), ("v2_2024", 2024),
    ("2024/25", 2024), ("", 0), ("2_024", 0), ("20 24", 0), ("20241", 0), ("12024", 0), ("v1", 0),
    ("2024 corrected 2025", 0)])
def test_the_year_of_a_defra_file_is_the_four_digits_its_header_states(header, year):
    """Every digit of the header was joined into one number, so "2024_v1" dated the file's
    factors 20241 and "2_024" 2024. 0 is a year not stated, as in a header with none."""
    text = _defra("0.048").decode().replace("Factor 2024", f"Factor {header}")
    assert [r.year for r in parse_defra_flat_csv(text.encode())] == [year]


def _refused(parse, file, figure):
    with pytest.raises(ValueError, match=r"^line 2, .*not one number") as e:
        pytest.fail(f"{figure!r} was read as {[r.value for r in parse(file(figure))]}")
    assert repr(figure) in str(e.value), e.value
