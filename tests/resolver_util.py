"""The real app on a FILE database `alembic upgrade head` built, for the resolver's tests.

One migration per test module (`migrated`), a copy of it per test (`live`), the engine the
app's own factory builds, and the upload route as the way rows arrive: what these tests see
bound is what a customer's upload binds. Reference rows (factors, FX, price indices,
residual mixes) are written directly, as an operator's load or an admin route leaves them.
"""
import io
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import main as main_mod
from app.database import SessionLocal, _make_engine
from app.models import ActivityRecord, EmissionFactor
from tests.postgres_util import BACKENDS

ROOT = Path(__file__).resolve().parents[1]
DESNZ_SAMPLE = ROOT / "app" / "ef_catalog" / "samples" / "defra_flat_sample.csv"
HEADER = "date,category,subcategory,description,quantity,unit,geo"
WINDOWED = HEADER + ",coverage_start,coverage_end"


@pytest.fixture(scope="module")
def migrated(tmp_path_factory):
    """The schema `alembic upgrade head` builds, once per module; each test runs on a copy."""
    path = tmp_path_factory.mktemp("resolver") / "head.db"
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{path}", "PYTHONPATH": str(ROOT)}
    done = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], env=env,
                          cwd=ROOT, capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]
    return path


class Live:
    def __init__(self, client, Session):
        self.client, self.Session = client, Session

    def org(self, name):
        r = self.client.post("/organisations", params={"name": name})
        assert r.status_code == 200, r.text
        return {"X-API-Key": r.json()["api_key"]}, r.json()["id"]

    def add(self, *rows):
        """Write reference rows; returns their ids, in order."""
        with self.Session() as db:
            db.add_all(rows)
            db.commit()
            return [r.id for r in rows]

    def factor(self, category, value, *, subcategory="", geography="GB", year=2025,
               unit="kWh", method="average_data", source="REF", version=None,
               gwp_set="AR6", **kw):
        return self.add(EmissionFactor(
            source=source, version=version or str(year), geography=geography, year=year,
            category=category, subcategory=subcategory, unit=unit, gwp_set=gwp_set,
            value=value, method_type=method, **kw))[0]

    def desnz(self):
        """The repo's DESNZ sample, loaded the way an operator loads the real file:
        through the registered parser and load_factors. {(category, subcategory): id}."""
        from app.ef_catalog.loaders.base import load_factors
        from app.ef_catalog.sources import SOURCES
        src = SOURCES["defra"]
        with self.Session() as db:
            load_factors(db, src.parse(DESNZ_SAMPLE.read_bytes()),
                         source=src.default_source, version="2024")
            return {(f.category, f.subcategory): f.id for f in db.query(EmissionFactor)
                    .filter(EmissionFactor.source == src.default_source)}

    def upload(self, hdr, *lines, header=HEADER):
        body = (header + "\n" + "".join(f"{line}\n" for line in lines)).encode()
        r = self.client.post("/activities/upload_csv", headers=hdr,
                             files={"file": (f"u{abs(hash(body))}.csv", io.BytesIO(body),
                                             "text/csv")})
        assert r.status_code == 200, r.text
        return r.json()

    def row(self, description):
        with self.Session() as db:
            a = db.query(ActivityRecord).filter(
                ActivityRecord.description == description).one()
            return {"id": a.id, "factor_id": a.factor_id, "status": a.mapping_status,
                    "basis": a.mapping_basis, "suggested": a.suggested_factor_id,
                    "confidence": a.mapping_confidence}

    def post(self, hdr, path, expect=200, **params):
        r = self.client.post(path, headers=hdr, params=params or None)
        assert r.status_code == expect, (path, r.status_code, r.text)
        return r.json()

    def run(self, hdr, **params):
        return self.post(hdr, "/calculate/run", **params)


@pytest.fixture
def live(tmp_path, migrated):
    path = tmp_path / "live.db"
    shutil.copyfile(migrated, path)
    engine = _make_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    try:
        yield from _serve(engine)
    finally:
        engine.dispose()


@pytest.fixture(params=BACKENDS)
def live_both(request):
    """`live`, and the same app on a PostgreSQL database of the test's own."""
    if request.param == "sqlite":
        yield request.getfixturevalue("live")
    else:
        yield from _serve(request.getfixturevalue("postgres_engine"))


def _serve(engine):
    Session = sessionmaker(**{**SessionLocal.kw, "bind": engine})

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        yield Live(TestClient(main_mod.app), Session)
    finally:
        main_mod.app.dependency_overrides.clear()
