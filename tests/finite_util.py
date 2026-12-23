"""The real app over a database the real migration chain built, for the tests that pin
every number a write stores as finite and in range, and every figure a run persists or a
report renders as finite.

`finite_migrated` runs `alembic upgrade head` once per session; each test copies the
file and opens it with the app's own engine factory (`database._make_engine`) and the
session settings production uses (`autoflush=False`). The client does not raise server
exceptions, so a 500 comes back as a status a test asserts on.

Import the fixtures into a test module: `from tests.finite_util import fenv,
finite_migrated  # noqa: F401`. `fenv_both` runs a test on SQLite and on PostgreSQL.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import main as main_mod
from app.database import _make_engine
from app.models import ActivityRecord, EmissionFactor
from tests.postgres_util import BACKENDS

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def finite_migrated(tmp_path_factory):
    path = tmp_path_factory.mktemp("finite") / "head.db"
    done = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT,
                          env={**os.environ, "DATABASE_URL": f"sqlite:///{path}",
                               "PYTHONPATH": str(ROOT)},
                          capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]
    return path


@pytest.fixture
def fenv(finite_migrated, tmp_path):
    path = tmp_path / "finite.db"
    shutil.copy(finite_migrated, path)
    yield from _serve(_make_engine(f"sqlite:///{path}",
                                   connect_args={"check_same_thread": False}), path)


@pytest.fixture(params=BACKENDS)
def fenv_both(request, tmp_path):
    """`fenv` on SQLite and on a PostgreSQL database alembic migrated: PostgreSQL stores a
    NaN that SQLite stores as NULL. The test module imports `postgres_engine` and
    `postgres_templates` from tests.postgres_util; the PostgreSQL case skips without
    TEST_POSTGRES_URL, and fails under CI, which provides one."""
    if request.param == "postgresql":
        yield from _serve(request.getfixturevalue("postgres_engine"), None, dispose=False)
        return
    path = tmp_path / "finite.db"
    shutil.copy(request.getfixturevalue("finite_migrated"), path)
    yield from _serve(_make_engine(f"sqlite:///{path}",
                                   connect_args={"check_same_thread": False}), path)


def _serve(engine, path, dispose=True):
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        c = TestClient(main_mod.app, raise_server_exceptions=False)
        made = c.post("/organisations", params={"name": "Finite"})
        assert made.status_code == 200, made.text
        yield SimpleNamespace(c=c, hdr={"X-API-Key": made.json()["api_key"]},
                              org_id=made.json()["id"], Session=Session, path=path)
    finally:
        main_mod.app.dependency_overrides.pop(main_mod.get_db, None)
        if dispose:
            engine.dispose()


def period(e, start="2025-01-01", end="2025-12-31", label="FY2025") -> int:
    r = e.c.post("/reporting_periods", headers=e.hdr,
                 params={"label": label, "start_date": start, "end_date": end})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def factor(e, *, category="diesel", unit="L", value=2.5) -> int:
    """A platform factor of a known value (kg CO2e per unit), so a test derives its
    expected figure by hand."""
    with e.Session() as s:
        f = EmissionFactor(source="TEST", version="1", geography="GB", year=2025,
                           category=category, subcategory="", unit=unit, gwp_set="AR6",
                           value=value)
        s.add(f)
        s.commit()
        return f.id


def activity(e, factor_id, quantity, *, category="diesel", unit="L",
             date="2025-05-01") -> int:
    """An approved activity mapped to `factor_id`: setup for the run under test, which is
    driven over HTTP."""
    with e.Session() as s:
        a = ActivityRecord(organisation_id=e.org_id, date=date, category=category,
                           subcategory="", description="row", quantity=quantity,
                           unit=unit, geo="GB", factor_id=factor_id,
                           mapping_status="approved")
        s.add(a)
        s.commit()
        return a.id


def stored(e, sql: str, **params):
    """Rows straight from the database file, past every serialiser."""
    from sqlalchemy import text
    with e.Session() as s:
        return s.execute(text(sql), params).fetchall()


def detail(r) -> str:
    """A response's refusal message, or its raw text: a 500 is not JSON, and a test that
    parsed it would error where it must fail by assertion."""
    try:
        body = r.json()
    except ValueError:
        return r.text
    return str(body.get("detail", "")) if isinstance(body, dict) else r.text


def body(r):
    """A response's JSON, or None when it is not JSON (a 500's plain text)."""
    try:
        return r.json()
    except ValueError:
        return None


def legacy_position(e, outstanding, denominator, scope1=100.0, as_of="2025-06-30") -> int:
    """A financed position stored before the write refused one whose financed emissions
    are not a finite number of kg (POST /finance/positions now answers 400 for it)."""
    from app.models import FinancedPosition
    with e.Session() as s:
        p = FinancedPosition(organisation_id=e.org_id, investee_name="Huge",
                             asset_class="listed_equity", currency="EUR",
                             outstanding_amount=outstanding,
                             attribution_denominator=denominator,
                             investee_scope1_tco2e=scope1, investee_scope2_tco2e=0.0,
                             data_quality_score=5, as_of_date=as_of)
        s.add(p)
        s.commit()
        return p.id
