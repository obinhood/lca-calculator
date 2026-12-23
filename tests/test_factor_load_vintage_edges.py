"""Where vintage cannot decide what a factor load supersedes, and what the refusal says.

The edges of the CC-04 rule, each found by running an operator CLI:
  * a live tag with no defined order ('2024-final') refused every later load of its
    year, with a remedy no tag could meet;
  * the remedy printed for a same-year back-fill told the operator to re-tag it, and
    re-tagged it would put the older figures back in place of the newer;
  * a row with no year ranked oldest, so a correction loaded without one changed nothing,
    with exit 0 and "superseded 0";
  * a dry run passed what the real run then refused;
  * two loads in flight at once could each supersede the same row, leaving two live.

Every case drives an operator CLI (or load_factors as both call it) against one SQLite file
built by the application's engine factory (the fixture of tests/test_factor_load_vintage.py),
then the real API. The race also runs on PostgreSQL when TEST_POSTGRES_URL names a server
whose user may create databases. Figures are worked by hand beside each assertion.
"""
import os
import sys
import threading
import time
import uuid

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

import scripts.load_factors as LF
import scripts.refresh_factors as RF
from app.database import Base, _make_engine
from app.ef_catalog.loaders import base as loader_base
from app.ef_catalog.loaders.base import FactorRow, load_factors
from app.models import EmissionFactor
from tests.test_factor_load_vintage import (  # noqa: F401  (env is the shared fixture)
    GRID_2024, HEADER, _load_cli, _org, _refresh_cli, _rows, _run_total, _upload, env)

GRID_2024_1 = "electricity,,kWh,0.180,GB,2024,AR6,average_data\n"


def _versions(env):
    return [v for (_i, v, *_rest) in _rows(env)]


def _live(env):
    rows = _rows(env)
    retired = {sup for (*_r, sup) in rows if sup is not None}
    return [(v, value) for (i, v, _y, value, _o, _s) in rows if i not in retired]


# --- a live tag with no order ------------------------------------------------------------

@pytest.mark.parametrize("cli", ["load_factors", "refresh_factors"])
def test_a_live_tag_loaded_before_tags_needed_an_order_can_still_be_corrected(env, cli):
    """'2024-final' went live before a load tag needed an order. It keeps the place load
    order gave it, older than any ordered tag of its year, so the correction supersedes it
    instead of every later 2024 load being refused for good."""
    source = "DEFRA_DESNZ" if cli == "load_factors" else "GENERIC"
    s = env[1]()
    try:
        s.add(EmissionFactor(source=source, version="2024-final", geography="GB", year=2024,
                             category="electricity", subcategory="", unit="kWh",
                             gwp_set="AR6", value=0.170, method_type="average_data"))
        s.commit()
        legacy = s.query(EmissionFactor).one().id
    finally:
        s.close()
    rc = (_load_cli(env, "2024.1", GRID_2024_1) if cli == "load_factors"
          else _refresh_cli(env, "2024.1", GRID_2024_1))
    assert rc in (None, 0)
    assert [(v, sup) for (_i, v, _y, _val, _o, sup) in _rows(env)] == [
        ("2024-final", None), ("2024.1", legacy)]
    hdr = _org(env, "TenantA")
    assert _upload(env, hdr, "office", category="electricity", qty=1000,
                   unit="kWh") == ("2024.1", 2024, 0.180)
    # 1,000 kWh x 0.180 kg/kWh (the correction) = 180.0 kg; the legacy 0.170 gives 170.0.
    assert _run_total(env, hdr) == pytest.approx(1000 * 0.180)


def test_a_version_with_no_order_is_refused_before_anything_is_written(env, capsys):
    rc = _load_cli(env, "2024-final", GRID_2024)
    err = capsys.readouterr().err
    assert rc == 2 and "'2024-final' has no defined order" in err and "'2024.1'" in err
    # Superseding nothing does not make it placeable against the next load of its year.
    path = env[2] / "no_supersede.csv"
    path.write_text(HEADER + GRID_2024)
    env[3].setattr(sys, "argv", ["load_factors", "--source", "generic", "--file", str(path),
                                 "--version", "final", "--no-supersede"])
    assert LF.main() == 2 and "'final' has no defined order" in capsys.readouterr().err
    # refresh_factors refuses it before reading the file: this one was never written.
    try:
        rc = RF.main(["--source", "generic", "--version", "2024-final", "--dry-run",
                      "--file", str(env[2] / "never-written.csv")])
    except OSError as exc:
        pytest.fail(f"refresh_factors read the file before refusing the version: {exc}")
    assert rc == 2 and "has no defined order" in capsys.readouterr().err
    assert _rows(env) == []


# --- what the refusal says, case by case ---------------------------------------------------

def test_a_same_year_back_fill_is_told_it_is_older_and_never_to_re_tag(env, capsys):
    assert _load_cli(env, "2024.1", GRID_2024_1) in (None, 0)
    rc = _load_cli(env, "2024", GRID_2024)
    err = capsys.readouterr().err
    assert rc == 2
    assert "OLDER than the version of the same year already live" in err
    assert "'2024.1' is live" in err and "nothing to load" in err
    # Re-tagged to sort after 2024.1, the older 0.170 would supersede the correction 0.180:
    # the refusal must not advise it.
    assert "sorts after the live one" not in err and "e.g." not in err
    assert _versions(env) == ["2024.1"]


@pytest.mark.parametrize("again", ["v2024", "2024.0", "2024_0", "V2024.0.0"])
def test_a_version_that_sorts_the_same_as_the_live_one_is_named_as_such(env, capsys, again):
    assert _load_cli(env, "2024", GRID_2024) in (None, 0)
    rc = _load_cli(env, again, GRID_2024_1)
    err = capsys.readouterr().err
    assert rc == 2
    assert "sorts the same as the live one" in err and "(e.g. '2024.1')" in err
    assert "no defined order" not in err
    assert _versions(env) == ["2024"]


def test_a_correction_with_no_year_is_refused_rather_than_changing_nothing(env, capsys):
    assert _load_cli(env, "2024", GRID_2024) in (None, 0)
    rc = _load_cli(env, "2024.1", "electricity,,kWh,0.180,GB,,AR6,average_data\n")
    err = capsys.readouterr().err
    assert rc == 2 and "have no year while the live factor of their key has one" in err
    assert "year column" in err
    assert _versions(env) == ["2024"]
    hdr = _org(env, "TenantA")
    # Still the 2024 figure: 1,000 kWh x 0.170 = 170.0 kg.
    assert _upload(env, hdr, "office", category="electricity", qty=1000,
                   unit="kWh") == ("2024", 2024, 0.170)


def test_a_desnz_file_whose_header_states_no_year_is_refused_over_a_dated_one(env, capsys):
    flat = ("Scope,Level 1,Level 2,Level 3,Level 4,Column Text,UOM,GHG/Unit,"
            "GHG Conversion Factor{year}\n"
            "Scope 1,Fuels,Gaseous fuels,Natural gas,,,kWh (Gross CV),kg CO2e,{value}\n")
    for version, year, value in (("2024", " 2024", "0.18293"), ("2024.1", "", "0.18300")):
        path = env[2] / f"desnz_{version}.csv"
        path.write_text(flat.format(year=year, value=value))
        env[3].setattr(sys, "argv", ["load_factors", "--source", "defra", "--file",
                                     str(path), "--version", version])
        rc = LF.main()
    err = capsys.readouterr().err
    assert rc == 2 and "have no year" in err and "'GHG Conversion Factor <year>'" in err
    assert _versions(env) == ["2024"]


def test_a_catalogue_with_no_years_at_all_is_still_ordered_by_version(env, capsys):
    """The control: an undated row is refused only beside a DATED live one."""
    assert _load_cli(env, "1", "electricity,,kWh,0.170,GB,,AR6,average_data\n") in (None, 0)
    assert _load_cli(env, "2", "electricity,,kWh,0.180,GB,,AR6,average_data\n") in (None, 0)
    assert "superseded 1 prior" in capsys.readouterr().out.splitlines()[-1]
    assert _live(env) == [("2", 0.180)]


def test_a_dry_run_refuses_what_the_real_run_refuses(env, capsys):
    assert _refresh_cli(env, "2024.1", GRID_2024_1) == 0
    path = env[2] / "dry.csv"
    path.write_text(HEADER + GRID_2024)
    rc = RF.main(["--source", "generic", "--version", "2024", "--file", str(path),
                  "--dry-run"])
    assert rc == 2 and "OLDER than the version" in capsys.readouterr().err
    # One the real run accepts: the dry run says what it would do, and writes nothing.
    path.write_text(HEADER + "electricity,,kWh,0.175,GB,2024,AR6,average_data\n"
                    "natural_gas,,kWh,-1,GB,2024,AR6,average_data\n")
    rc = RF.main(["--source", "generic", "--version", "2024.2", "--file", str(path),
                  "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0 and "would_add: 1" in out and "would_supersede: 1" in out
    assert "would_skip: 1" in out
    assert ("  skipped: natural_gas/- GB kWh: value -1.0 is not a finite, non-negative "
            "number") in out.splitlines()
    assert _versions(env) == ["2024.1"]


def test_refresh_factors_turns_a_refusal_into_exit_2(env, capsys):
    assert _refresh_cli(env, "2024.1", GRID_2024_1) == 0
    try:
        rc = _refresh_cli(env, "2024", GRID_2024)
    except ValueError as exc:
        pytest.fail(f"refresh_factors raised instead of refusing with exit 2: {exc}")
    err = capsys.readouterr().err
    assert rc == 2 and "Refusing to load" in err and "OLDER than the version" in err
    assert _versions(env) == ["2024.1"]


def test_the_load_names_each_row_it_skips_and_counts_the_rest(env, capsys):
    bad = "".join(f"fuel_{i},,kWh,-{i},GB,2024,AR6,average_data\n" for i in range(1, 8))
    assert _load_cli(env, "2024", GRID_2024 + bad) in (None, 0)
    out = capsys.readouterr().out.splitlines()
    assert out[-1] == ("Loaded 1 factors from DEFRA_DESNZ v2024 (skipped 7, superseded 0 "
                       "prior).")
    assert out[:-1] == [f"skipped: fuel_{i}/- GB kWh: value -{i}.0 is not a finite, "
                        f"non-negative number" for i in range(1, 6)] + [
        "skipped: and 2 more"]


def test_a_refused_load_leaves_the_catalogue_free_for_the_next(env):
    """A refusal ends the transaction the write lock opened; otherwise every other writer
    waits on it until the refused session is closed."""
    s = env[1]()
    try:
        load_factors(s, _grid(0.180), source="DESNZ", version="2024.1")
        with pytest.raises(ValueError, match="OLDER than the version"):
            load_factors(s, _grid(0.170), source="DESNZ", version="2024")
        other = env[1]()
        try:
            try:
                load_factors(other, _grid(0.190), source="DESNZ", version="2024.2")
            except OperationalError as exc:
                pytest.fail(f"the refused load still holds the catalogue: {exc}")
        finally:
            other.close()
    finally:
        s.close()
    assert _live(env) == [("2024.2", 0.190)]


def test_a_generic_file_without_a_required_column_is_refused(env, capsys):
    path = env[2] / "no_value.csv"
    path.write_text("category,subcategory,unit,geography,year,gwp_set\n"
                    "electricity,,kWh,GB,2024,AR6\n")
    env[3].setattr(sys, "argv", ["load_factors", "--source", "generic", "--file", str(path),
                                 "--version", "2024"])
    try:
        rc = LF.main()
    except Exception as exc:  # noqa: BLE001 - the CLI must refuse the file, not crash on it
        pytest.fail(f"load_factors crashed instead of refusing the file: {exc!r}")
    assert rc == 2
    assert "missing required column(s) ['value']" in capsys.readouterr().err
    assert _rows(env) == []


# --- two loads in flight at once -----------------------------------------------------------

_PG = os.environ.get("TEST_POSTGRES_URL")


def _pg_admin(sql):
    engine = _make_engine(_PG, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as c:
            c.execute(text(sql))
    finally:
        engine.dispose()


@pytest.fixture(params=["sqlite", "postgresql"])
def catalogue(request, tmp_path):
    """A Session factory over an empty catalogue of its own."""
    dropped = None
    if request.param == "sqlite":
        url, kwargs = (f"sqlite:///{tmp_path / 'race.db'}",
                       {"connect_args": {"check_same_thread": False}})
    else:
        if not _PG:
            pytest.skip("TEST_POSTGRES_URL names no PostgreSQL server")
        dropped = f"factor_race_{uuid.uuid4().hex[:8]}"
        _pg_admin(f'CREATE DATABASE "{dropped}"')
        url = make_url(_PG).set(database=dropped).render_as_string(hide_password=False)
        kwargs = {"pool_pre_ping": True}
    engine = _make_engine(url, **kwargs)
    try:
        Base.metadata.create_all(bind=engine)
        yield engine, sessionmaker(autocommit=False, autoflush=False, bind=engine)
    finally:
        engine.dispose()
        if dropped:
            _pg_admin(f'DROP DATABASE IF EXISTS "{dropped}" WITH (FORCE)')


class _HeldAfterItsLook:
    """Load A held just after it decided what its row supersedes, before it wrote; and
    what load B did meanwhile."""

    def __init__(self, engine, monkeypatch):
        self.looked, self.release = threading.Event(), threading.Event()
        self.mutex, self.in_flight = threading.Lock(), {}
        real = loader_base._supersede_target

        def decide(*a, **kw):
            out = real(*a, **kw)
            if threading.current_thread().name == "A":
                self.looked.set()
                if not self.release.wait(60):
                    raise RuntimeError("the test never released load A")
            return out
        monkeypatch.setattr(loader_base, "_supersede_target", decide)
        self.listeners = [(engine, "before_cursor_execute", self._started),
                          (engine, "after_cursor_execute", self._returned),
                          (engine, "handle_error", self._failed)]
        for target, name, fn in self.listeners:
            event.listen(target, name, fn)

    def _started(self, conn, *_):
        if threading.current_thread().name == "B":
            with self.mutex:
                self.in_flight[conn] = time.monotonic()

    def _returned(self, conn, *_):
        with self.mutex:
            self.in_flight.pop(conn, None)

    def _failed(self, ctx):
        with self.mutex:
            self.in_flight.pop(ctx.connection, None)

    def b_meanwhile(self, b, blocked=0.5, timeout=30.0):
        """'waited' (a statement of B's has not returned for `blocked` seconds while A,
        held in Python, runs none) or 'finished'."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if not b.is_alive():
                return "finished"
            with self.mutex:
                started = list(self.in_flight.values())
            if any(time.monotonic() - t > blocked for t in started):
                return "waited"
            time.sleep(0.01)
        raise AssertionError("load B neither waited nor finished")

    def close(self):
        for target, name, fn in self.listeners:
            event.remove(target, name, fn)


def _grid(value):
    return [FactorRow(category="electricity", subcategory="", unit="kWh", value=value,
                      geography="GB", year=2024)]


def test_two_loads_in_flight_at_once_leave_one_live_row(catalogue, monkeypatch):
    """A (2024.1) has looked and holds; B (2024.2) starts. Unserialised, both supersede the
    2024 row and both stay live, and the resolver prices whichever was inserted last. B
    must wait for A, then supersede what A committed."""
    engine, Session = catalogue
    s = Session()
    try:
        load_factors(s, _grid(0.170), source="DESNZ", version="2024")
    finally:
        s.close()
    held = _HeldAfterItsLook(engine, monkeypatch)
    results = {}

    def load(version, value):
        s = Session()
        try:
            results[threading.current_thread().name] = load_factors(
                s, _grid(value), source="DESNZ", version=version)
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
    assert {k: (v if isinstance(v, Exception) else v["superseded"])
            for k, v in results.items()} == {"A": 1, "B": 1}
    s = Session()
    try:
        rows = {f.version: f for f in s.query(EmissionFactor)}
        retired = [f.supersedes_id for f in rows.values() if f.supersedes_id]
        live = sorted(v for v, f in rows.items() if f.id not in retired)
    finally:
        s.close()
    # Each row retired exactly once: 2024 by 2024.1 (A), and 2024.1 by 2024.2 (B).
    assert sorted(retired) == sorted([rows["2024"].id, rows["2024.1"].id])
    assert rows["2024.2"].supersedes_id == rows["2024.1"].id
    assert live == ["2024.2"]
    assert meanwhile == "waited"
