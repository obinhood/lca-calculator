"""An operator's factor load supersedes only an OLDER vintage of the same PLATFORM factor.

CC-04 / JT-2: load_factors superseded the highest-id prior row of the same source whatever
its vintage, so back-filling 2023 after 2024 retired 2024, and every tenant's next binding
and run priced the 2023 figure. JT-3: the same lookup was not limited to platform rows, so
an operator load under the label the platform reserves for tenant factors (PACT) retired a
tenant's own supplier figure.

Every case drives an operator CLI (scripts.load_factors or scripts.refresh_factors) against
one SQLite file built by the application's engine factory, then the real API: an upload the
resolver auto-binds, and POST /calculate/run. The figures are worked by hand beside each
assertion.
"""
import dataclasses
import sys

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import scripts.load_factors as LF
import scripts.refresh_factors as RF
from app import main as main_mod
from app.database import Base, _make_engine
from app.ef_catalog import sources as sources_mod
from app.ef_catalog.loaders.base import FactorRow, load_factors
from app.ef_catalog.refresh import refresh_source
from app.models import ActivityRecord, EmissionFactor
from tests.test_pact_factor import _doc

HEADER = "category,subcategory,unit,value,geography,year,gwp_set,method_type\n"


@pytest.fixture
def env(tmp_path, monkeypatch):
    """The API and both operator CLIs over ONE SQLite file."""
    engine = _make_engine(f"sqlite:///{tmp_path / 'catalogue.db'}",
                          connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    monkeypatch.setattr(LF, "SessionLocal", Session)
    monkeypatch.setattr(RF, "SessionLocal", Session)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        yield TestClient(main_mod.app), Session, tmp_path, monkeypatch
    finally:
        main_mod.app.dependency_overrides.pop(main_mod.get_db, None)
        engine.dispose()


def _load_cli(env, version, body, *, source_name="DEFRA_DESNZ"):
    """scripts.load_factors, exactly as an operator runs it."""
    _client, _Session, tmp, monkeypatch = env
    path = tmp / f"load_{source_name}_{version}.csv"
    path.write_text(HEADER + body)
    monkeypatch.setattr(sys, "argv", ["load_factors", "--source", "generic", "--file",
                                      str(path), "--version", version,
                                      "--source-name", source_name])
    return LF.main()


def _refresh_cli(env, version, body):
    """scripts.refresh_factors, the other operator CLI (refresh_source -> load_factors)."""
    _client, _Session, tmp, _mp = env
    path = tmp / f"refresh_{version}.csv"
    path.write_text(HEADER + body)
    return RF.main(["--source", "generic", "--version", version, "--file", str(path)])


def _org(env, name):
    r = env[0].post("/organisations", params={"name": name})
    assert r.status_code == 200, r.text
    return {"X-API-Key": r.json()["api_key"]}


def _upload(env, hdr, tag, *, category, subcategory="", qty, unit, geo="GB"):
    """Upload one line; return what the resolver bound it to: (version, year, value)."""
    client, Session, _tmp, _mp = env
    csv = ("date,category,subcategory,description,quantity,unit,geo\n"
           f"2025-03-01,{category},{subcategory},{tag},{qty},{unit},{geo}\n")
    r = client.post("/activities/upload_csv", headers=hdr,
                    files={"file": (f"{tag}.csv", csv.encode(), "text/csv")})
    assert r.status_code == 200, r.text
    s = Session()
    try:
        a = s.query(ActivityRecord).filter(ActivityRecord.description == tag).one()
        f = s.get(EmissionFactor, a.factor_id) if a.factor_id else None
        return None if f is None else (f.version, f.year, f.value)
    finally:
        s.close()


def _run_total(env, hdr):
    r = env[0].post("/calculate/run", headers=hdr)
    assert r.status_code == 200, r.text
    return r.json()["total_co2e"]


def _rows(env, **where):
    s = env[1]()
    try:
        q = s.query(EmissionFactor)
        for k, v in where.items():
            q = q.filter(getattr(EmissionFactor, k) == v)
        return [(f.id, f.version, f.year, f.value, f.organisation_id, f.supersedes_id)
                for f in q.order_by(EmissionFactor.id)]
    finally:
        s.close()


GRID_2024 = "electricity,,kWh,0.170,GB,2024,AR6,average_data\n"
GRID_2023 = "electricity,,kWh,0.207,GB,2023,AR6,average_data\n"


# --- CC-04 / JT-2: vintage, not load order, decides what is superseded -------------------

def test_back_filling_an_older_vintage_leaves_the_newer_one_live(env, capsys):
    assert _load_cli(env, "2024", GRID_2024) in (None, 0)
    assert _load_cli(env, "2023", GRID_2023) in (None, 0)
    # The 2023 back-fill is OLDER than the live 2024 row, so it supersedes nothing.
    assert "superseded 0 prior" in capsys.readouterr().out.splitlines()[-1]
    (id24, *_r24, sup24), (_id23, *_r23, sup23) = _rows(env)
    assert (sup24, sup23) == (None, None)

    hdr = _org(env, "TenantA")
    assert _upload(env, hdr, "office", category="electricity", qty=1000,
                   unit="kWh") == ("2024", 2024, 0.170)
    # 1,000 kWh x 0.170 kg/kWh (the 2024 vintage) = 170.0 kg; the 2023 figure, 0.207,
    # would give 207.0.
    assert _run_total(env, hdr) == pytest.approx(1000 * 0.170)


def test_loading_in_order_still_supersedes_the_older_vintage(env, capsys):
    """The control: the same two files in the other order. Only the order differs."""
    assert _load_cli(env, "2023", GRID_2023) in (None, 0)
    assert _load_cli(env, "2024", GRID_2024) in (None, 0)
    assert "superseded 1 prior" in capsys.readouterr().out.splitlines()[-1]
    (id23, *_a), (_id24, *_b, sup24) = _rows(env)
    assert sup24 == id23

    hdr = _org(env, "TenantA")
    assert _upload(env, hdr, "office", category="electricity", qty=1000,
                   unit="kWh") == ("2024", 2024, 0.170)
    assert _run_total(env, hdr) == pytest.approx(1000 * 0.170)


def test_refresh_cli_back_fill_keeps_the_newest_vintage_for_every_tenant(env):
    """The other operator CLI. 2022, then 2024 (supersedes 2022), then a 2023 back-fill."""
    for version, value in (("2022", 0.25), ("2024", 0.170), ("2023", 0.207)):
        assert _refresh_cli(env, version,
                            f"natural_gas,,kWh,{value},GB,{version},AR6,average_data\n") == 0
    by_version = {v: (i, sup) for (i, v, _y, _val, _o, sup) in _rows(env)}
    assert by_version["2024"][1] == by_version["2022"][0]      # 2024 retired 2022
    assert by_version["2023"][1] is None                       # the back-fill retired nothing
    live = {i for i, _ in by_version.values()} - {sup for _, sup in by_version.values()}
    assert by_version["2024"][0] in live

    for name in ("TenantA", "TenantB"):
        hdr = _org(env, name)
        assert _upload(env, hdr, f"boiler-{name}", category="natural_gas", qty=10000,
                       unit="kWh") == ("2024", 2024, 0.170)
        # 10,000 kWh x 0.170 = 1,700 kg; the 2023 back-fill (0.207) would give 2,070.
        assert _run_total(env, hdr) == pytest.approx(10000 * 0.170)


def test_a_same_year_correction_in_order_supersedes(env, capsys):
    assert _load_cli(env, "2024", GRID_2024) in (None, 0)
    assert _load_cli(env, "2024.1",
                     "electricity,,kWh,0.168,GB,2024,AR6,average_data\n") in (None, 0)
    assert "superseded 1 prior" in capsys.readouterr().out.splitlines()[-1]
    hdr = _org(env, "TenantA")
    assert _upload(env, hdr, "office", category="electricity", qty=1000,
                   unit="kWh") == ("2024.1", 2024, 0.168)
    assert _run_total(env, hdr) == pytest.approx(1000 * 0.168)


def test_a_same_year_back_fill_behind_a_live_newer_version_is_refused(env, capsys):
    """2024.1 is live; loading the original 2024 afterwards cannot supersede it (it is
    older) and cannot be left live beside it (same year: the resolver would take the row
    loaded last). The load is refused and nothing is written."""
    assert _load_cli(env, "2024.1",
                     "electricity,,kWh,0.168,GB,2024,AR6,average_data\n") in (None, 0)
    rc = _load_cli(env, "2024", GRID_2024)
    err = capsys.readouterr().err
    assert rc == 2
    assert "2024.1" in err and "Refusing to load" in err
    assert [(v, sup) for (_i, v, _y, _val, _o, sup) in _rows(env)] == [("2024.1", None)]
    hdr = _org(env, "TenantA")
    assert _upload(env, hdr, "office", category="electricity", qty=1000,
                   unit="kWh") == ("2024.1", 2024, 0.168)


def test_a_same_year_version_with_no_order_is_refused(env, capsys):
    assert _load_cli(env, "2024", GRID_2024) in (None, 0)
    rc = _load_cli(env, "2024-final", "electricity,,kWh,0.168,GB,2024,AR6,average_data\n")
    assert rc == 2
    assert "2024-final" in capsys.readouterr().err
    assert [v for (_i, v, *_rest) in _rows(env)] == ["2024"]


# --- JT-3: a platform load never reaches a tenant's row ----------------------------------

def _materialise_supplier_factor(env, hdr):
    """Tenant materialises a received footprint as waste/landfill_msw, GB, kg: 0.9 kg/kg,
    all of it fossil (a figure below its fossilGhgEmissions is refused, pact_figures)."""
    client = env[0]
    doc = _doc(pcf={"geographyCountry": "GB", "declaredUnitAmount": "1",
                    "productMassPerDeclaredUnit": "1",
                    "pcfExcludingBiogenicUptake": "0.90",
                    "pcfIncludingBiogenicUptake": "0.90",
                    "fossilGhgEmissions": "0.90"})
    r = client.post("/pact/footprints/import", headers=hdr,
                    params={"direction": "received"}, json=doc)
    assert r.status_code == 200, r.text
    r = client.post(f"/pact/footprints/{r.json()['id']}/materialise", headers=hdr,
                    params={"category": "waste", "subcategory": "landfill_msw"})
    assert r.status_code == 200, r.text
    return r.json()["factor_id"]


LANDFILL_2025 = "waste,landfill_msw,kg,0.50,GB,2025,AR6,average_data\n"


def test_a_load_under_the_reserved_pact_label_is_refused(env, capsys):
    hdr_a, hdr_b = _org(env, "TenantA"), _org(env, "TenantB")
    own = _materialise_supplier_factor(env, hdr_a)
    assert _load_cli(env, "2025.1", LANDFILL_2025, source_name="GENERIC") in (None, 0)

    rc = _load_cli(env, "operator-1", LANDFILL_2025, source_name="PACT")
    err = capsys.readouterr().err
    assert rc == 2 and "reserved" in err
    assert _rows(env, source="PACT", organisation_id=None) == []
    assert _rows(env, supersedes_id=own) == []

    # A's supplier figure is still its own, at 0.9, and nothing supersedes it. An upload
    # binds the reference factor published under its key, for A as for B, which holds no
    # footprint: a footprint's factor is bound only by request, and holding one never takes
    # an exact reference factor off a line (services/resolver_rules.pact_only). 100 kg x
    # 0.50 = 50.0 kg each.
    assert [r[3] for r in _rows(env, id=own)] == [pytest.approx(0.9)]          # its value
    for hdr, tag in ((hdr_a, "a-skip"), (hdr_b, "b-skip")):
        assert _upload(env, hdr, tag, category="waste", subcategory="landfill_msw",
                       qty=100, unit="kg") == ("2025.1", 2025, 0.50)
        assert _run_total(env, hdr) == pytest.approx(100 * 0.50)


@pytest.mark.parametrize("label", ["PACT", " pact "])
def test_load_factors_refuses_the_reserved_label_before_writing(env, label):
    s = env[1]()
    try:
        load_factors(s, [FactorRow(category="waste", subcategory="landfill_msw",
                                   unit="kg", value=0.5, geography="GB", year=2025)],
                     source=label, version="1")
        refused = None
    except ValueError as exc:
        refused = str(exc)
    finally:
        s.close()
    assert refused is not None and "reserved" in refused
    assert _rows(env) == []


def test_refresh_source_refuses_the_reserved_label_before_fetching(env, monkeypatch):
    """No registered source is labelled PACT today; a future one must not slip through,
    and the refusal comes before the fetch (a dry run included)."""
    real = sources_mod.SOURCES["generic"]
    fake = dataclasses.replace(real, key="fake", default_source="PACT")
    monkeypatch.setitem(sources_mod.SOURCES, "fake", fake)
    fetched = []

    def fetch(url):
        fetched.append(url)
        return HEADER.encode()

    s = env[1]()
    try:
        try:
            refresh_source(s, "fake", "1", fetcher=fetch, dry_run=True)
            refused = None
        except ValueError as exc:
            refused = str(exc)
    finally:
        s.close()
    assert refused is not None and "reserved" in refused
    assert fetched == []


def test_a_platform_load_never_supersedes_a_tenant_row(env, capsys):
    """A tenant-owned row under an ordinary source label (a set the tenant licensed). The
    platform load of the same source and key is NEWER, so only the tenancy filter keeps it
    from being superseded."""
    hdr_a, hdr_b = _org(env, "TenantA"), _org(env, "TenantB")
    s = env[1]()
    try:
        from app.models import Organisation
        org_a = s.query(Organisation).filter(Organisation.name == "TenantA").one()
        own = EmissionFactor(organisation_id=org_a.id, source="GENERIC", version="licensed-1",
                             geography="GB", year=2024, category="waste",
                             subcategory="landfill_msw", unit="kg", gwp_set="AR6",
                             value=0.9, method_type="supplier_specific")
        s.add(own)
        s.commit()
        own_id = own.id
    finally:
        s.close()

    assert _load_cli(env, "2025.1", LANDFILL_2025, source_name="GENERIC") in (None, 0)
    assert "superseded 0 prior" in capsys.readouterr().out.splitlines()[-1]
    assert _rows(env, supersedes_id=own_id) == []
    # A binds its own row (100 kg x 0.9 = 90.0); B never sees it and binds 0.50.
    assert _upload(env, hdr_a, "a-own", category="waste", subcategory="landfill_msw",
                   qty=100, unit="kg") == ("licensed-1", 2024, 0.9)
    assert _run_total(env, hdr_a) == pytest.approx(100 * 0.9)
    assert _upload(env, hdr_b, "b-platform", category="waste", subcategory="landfill_msw",
                   qty=100, unit="kg") == ("2025.1", 2025, 0.50)
