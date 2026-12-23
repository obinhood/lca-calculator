"""A factor load leaves one live row per factor and vintage, and never holds the catalogue
after it ends.

Found by running the operator CLIs after the vintage rule (tests/test_factor_load_vintage*):
  * two rows of one key and year in ONE file were each planned against the catalogue as it
    was before the load: both superseded the same live row, both stayed live, and the
    resolver priced whichever was inserted last;
  * re-loading the live version tag itself was never a conflict (the candidates excluded
    the tag being loaded), so the same file loaded twice left two live rows of it;
  * a refused load on a session that had already read, or a load that raised anything but
    ValueError, kept the write lock it took, and the API's next write failed with
    'database is locked';
  * on PostgreSQL at REPEATABLE READ, the second of two overlapping loads looked at the
    snapshot taken before it waited for the first, and both superseded one row.

Every case drives an operator CLI or load_factors as both call it, then the real API, over
a SQLite file built by the application's engine factory. The REPEATABLE READ race runs only
when TEST_POSTGRES_URL names a PostgreSQL server whose user may create databases.
"""
import threading

import pytest
from sqlalchemy.exc import OperationalError

from app.ef_catalog.loaders.base import FactorRow, load_factors
from app.models import EmissionFactor
from tests.test_factor_load_vintage import (  # noqa: F401  (env is the shared fixture)
    GRID_2024, _load_cli, _org, _refresh_cli, _rows, _run_total, _upload, env)
from tests.test_factor_load_vintage_edges import (  # noqa: F401  (the race's tools)
    _PG, _HeldAfterItsLook, _grid, _live, _pg_admin, catalogue)


def _cli(env, cli, version, body):
    return (_load_cli(env, version, body) if cli == "load_factors"
            else _refresh_cli(env, version, body))


# --- one row per factor and vintage ---------------------------------------------------------

@pytest.mark.parametrize("cli", ["load_factors", "refresh_factors"])
def test_two_rows_of_one_factor_and_year_in_one_file_are_refused(env, capsys, cli):
    assert _cli(env, cli, "2024", GRID_2024) in (None, 0)
    rc = _cli(env, cli, "2024.1", "electricity,,kWh,0.190,GB,2024,AR6,average_data\n"
                                  "electricity,,kWh,0.180,GB,2024,AR6,average_data\n")
    err = capsys.readouterr().err
    assert rc == 2, err
    assert "repeat the factor and year of an earlier row of this file" in err
    assert "electricity/- GB kWh (2024)" in err and "one row per factor and year" in err
    assert _live(env) == [("2024", 0.170)]
    hdr = _org(env, "TenantA")
    assert _upload(env, hdr, "office", category="electricity", qty=1000,
                   unit="kWh") == ("2024", 2024, 0.170)
    # Still the one live figure: 1,000 kWh x 0.170 kg/kWh = 170.0 kg.
    assert _run_total(env, hdr) == pytest.approx(1000 * 0.170)


def test_one_factor_in_two_years_of_one_file_loads_both(env, capsys):
    """The control, varying only the year: one row per factor and year is no guess."""
    assert _load_cli(env, "2024", "electricity,,kWh,0.207,GB,2023,AR6,average_data\n"
                     + GRID_2024) in (None, 0)
    assert capsys.readouterr().out.splitlines()[-1] == (
        "Loaded 2 factors from DEFRA_DESNZ v2024 (skipped 0, superseded 0 prior).")
    assert sorted(_live(env)) == [("2024", 0.170), ("2024", 0.207)]
    hdr = _org(env, "TenantA")
    # The resolver's newest year: 1,000 kWh x 0.170 = 170.0 kg.
    assert _upload(env, hdr, "office", category="electricity", qty=1000,
                   unit="kWh") == ("2024", 2024, 0.170)


@pytest.mark.parametrize("cli", ["load_factors", "refresh_factors"])
def test_reloading_the_live_version_is_refused_as_already_loaded(env, capsys, cli):
    assert _cli(env, cli, "2024", GRID_2024) in (None, 0)
    rc = _cli(env, cli, "2024", "electricity,,kWh,0.220,GB,2024,AR6,average_data\n")
    err = capsys.readouterr().err
    assert rc == 2, err
    assert "sorts the same as the live one of the same year" in err
    assert "'2024' is live" in err and "it is already loaded" in err
    assert _live(env) == [("2024", 0.170)]
    hdr = _org(env, "TenantA")
    assert _upload(env, hdr, "office", category="electricity", qty=1000,
                   unit="kWh") == ("2024", 2024, 0.170)
    # 1,000 kWh x 0.170 = 170.0 kg, not the re-load's 220.0.
    assert _run_total(env, hdr) == pytest.approx(1000 * 0.170)


def test_the_live_version_tag_may_still_carry_another_factor(env):
    """The control, varying only the key: a second file under the same tag that names a
    factor the first did not is a load like any other."""
    assert _load_cli(env, "2024", GRID_2024) in (None, 0)
    assert _load_cli(env, "2024", "natural_gas,,kWh,0.183,GB,2024,AR6,average_data\n") in (
        None, 0)
    assert sorted(_live(env)) == [("2024", 0.170), ("2024", 0.183)]


# --- the write lock ends with the load --------------------------------------------------------

def _write_from_the_api(env):
    """An organisation created through the API: a write, on a connection of its own."""
    try:
        r = env[0].post("/organisations", params={"name": "AfterTheLoad"})
    except OperationalError as exc:
        pytest.fail(f"the ended load still holds the catalogue: {exc}")
    assert r.status_code == 200, r.text


def test_a_refused_load_on_a_session_that_has_read_releases_the_catalogue(env):
    s = env[1]()
    try:
        load_factors(s, _grid(0.180), source="DESNZ", version="2024.1")
        assert s.query(EmissionFactor).count() == 1      # the caller has read
        with pytest.raises(ValueError, match="OLDER than the version"):
            load_factors(s, _grid(0.170), source="DESNZ", version="2024")
        _write_from_the_api(env)
    finally:
        s.close()
    assert _live(env) == [("2024.1", 0.180)]


def test_a_load_that_fails_on_anything_else_releases_the_catalogue(env):
    s = env[1]()
    try:
        bad = FactorRow(category="electricity", subcategory="", unit="kWh", value="0.3",
                        geography="GB", year=2024)
        with pytest.raises(TypeError):
            load_factors(s, [bad], source="DESNZ", version="2024")
        _write_from_the_api(env)
    finally:
        s.close()
    assert _rows(env) == []


# --- overlapping loads at REPEATABLE READ -----------------------------------------------------

@pytest.fixture
def repeatable_read(catalogue, request):
    """`catalogue` on PostgreSQL, its database's default isolation REPEATABLE READ."""
    engine, Session = catalogue
    if engine.dialect.name != "postgresql":
        pytest.skip("REPEATABLE READ is the PostgreSQL case")
    _pg_admin(f'ALTER DATABASE "{engine.url.database}" '
              f"SET default_transaction_isolation = 'repeatable read'")
    engine.dispose()                    # new connections take the database's default
    with engine.connect() as c:
        assert c.exec_driver_sql("SHOW default_transaction_isolation").scalar() == (
            "repeatable read")
    return engine, Session


def _load_in_its_own_session(Session, value, version):
    """load_factors in a session of its own, as both CLIs give it one."""
    s = Session()
    try:
        return load_factors(s, _grid(value), source="DESNZ", version=version)
    except ValueError as exc:
        pytest.fail(f"a load in a session of its own was refused: {exc}")
    finally:
        s.close()


@pytest.mark.parametrize("catalogue", ["postgresql"], indirect=True)
def test_two_loads_in_flight_at_repeatable_read_leave_one_live_row(repeatable_read,
                                                                  monkeypatch):
    """A (2024.1) has looked and holds; B (2024.2) waits for A's lock. Its look must then
    see what A committed, not the snapshot it took before it waited."""
    engine, Session = repeatable_read
    _load_in_its_own_session(Session, 0.170, "2024")
    held = _HeldAfterItsLook(engine, monkeypatch)
    results = {}

    def load(version, value):
        s = Session()
        try:
            results[threading.current_thread().name] = load_factors(
                s, _grid(value), source="DESNZ", version=version)["superseded"]
        except Exception as exc:  # noqa: BLE001 - reported by the assertion below
            results[threading.current_thread().name] = exc
        finally:
            s.close()

    a = threading.Thread(target=load, args=("2024.1", 0.180), name="A", daemon=True)
    b = threading.Thread(target=load, args=("2024.2", 0.190), name="B", daemon=True)
    try:
        a.start()
        assert held.looked.wait(30), "load A never reached its decision"
        b.start()
        meanwhile = held.b_meanwhile(b)
    finally:
        held.release.set()
        a.join(30)
        b.join(30)
        held.close()
    assert results == {"A": 1, "B": 1}
    s = Session()
    try:
        rows = {f.version: f for f in s.query(EmissionFactor)}
    finally:
        s.close()
    retired = [f.supersedes_id for f in rows.values() if f.supersedes_id]
    # Each row retired once: 2024 by 2024.1 (A), then 2024.1 by 2024.2 (B).
    assert sorted(retired) == sorted([rows["2024"].id, rows["2024.1"].id])
    assert sorted(v for v, f in rows.items() if f.id not in retired) == ["2024.2"]
    assert meanwhile == "waited"


@pytest.mark.parametrize("catalogue", ["postgresql"], indirect=True)
def test_a_load_in_a_repeatable_read_transaction_already_open_is_refused(repeatable_read):
    """The lock cannot help a transaction whose snapshot was taken before it: refused, and
    nothing written, rather than locked to no effect."""
    engine, Session = repeatable_read
    s = Session()
    try:
        assert s.query(EmissionFactor).count() == 0     # the snapshot is taken here
        with pytest.raises(ValueError, match="already open at repeatable read isolation"):
            load_factors(s, _grid(0.170), source="DESNZ", version="2024")
        assert s.query(EmissionFactor).count() == 0
    finally:
        s.close()
    assert _load_in_its_own_session(Session, 0.170, "2024")["added"] == 1
