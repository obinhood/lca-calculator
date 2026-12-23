"""The real app on a schema the real migrations built, and the calls the tests make.

`migrated_schema` runs `alembic upgrade head` once into a file; `api_on` copies that file
per test and serves the app over it with a TestClient, the engine built by the app's own
factory (database._make_engine). Factors are loaded the way the operator loads them: a
generic factor CSV through the ef_catalog loader that scripts/load_factors.py calls.
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEAD = "date,category,subcategory,description,quantity,unit,geo\n"
COLUMNS = "category,subcategory,unit,value,geography,year,gwp_set,method_type,lca_boundary\n"


def migrated_schema(directory: Path) -> Path:
    path = directory / "head.db"
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{path}", "PYTHONPATH": str(ROOT)}
    done = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], env=env,
                          cwd=ROOT, capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]
    return path


def api_on(schema: Path, directory: Path):
    """Generator for a fixture: an Api over a fresh copy of `schema`."""
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import sessionmaker

    from app import main as main_mod
    from app.database import _make_engine
    path = directory / "api.db"
    shutil.copyfile(schema, path)
    engine = _make_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        yield Api(TestClient(main_mod.app), Session)
    finally:
        main_mod.app.dependency_overrides.clear()
        engine.dispose()


class Api:
    def __init__(self, client, Session):
        self.c, self.Session = client, Session

    def org(self, name):
        r = self.c.post("/organisations", params={"name": name})
        assert r.status_code == 200, r.text
        return {"X-API-Key": r.json()["api_key"]}

    def load_factors(self, rows, source="OPS_TEST", version="1"):
        from app.ef_catalog.loaders.base import load_factors
        from app.ef_catalog.loaders.generic import parse_generic_csv
        body = COLUMNS + "".join(",".join(str(v) for v in r) + "\n" for r in rows)
        with self.Session() as s:
            out = load_factors(s, parse_generic_csv(body.encode()), source=source,
                               version=version, supersede=False)
        assert out.get("skipped", 0) == 0, out

    def factor_id(self, geography, category="electricity"):
        from app.models import EmissionFactor
        with self.Session() as s:
            return s.query(EmissionFactor.id).filter(
                EmissionFactor.geography == geography,
                EmissionFactor.category == category).one()[0]

    def upload(self, hdr, *rows, filename="acts.csv"):
        r = self.c.post("/activities/upload_csv", headers=hdr,
                        files={"file": (filename, (HEAD + "".join(rows)).encode(), "text/csv")})
        assert r.status_code == 200, r.text
        return r.json()

    def activity_ids(self, hdr):
        from app.main import _hash_key
        from app.models import ActivityRecord, Organisation
        with self.Session() as s:
            org = s.query(Organisation).filter(
                Organisation.api_key_hash == _hash_key(hdr["X-API-Key"])).one()
            return [a.id for a in s.query(ActivityRecord).filter(
                ActivityRecord.organisation_id == org.id).order_by(ActivityRecord.id)]

    def run(self, hdr, gwp_set="AR6"):
        r = self.c.post("/calculate/run", headers=hdr, params={"gwp_set": gwp_set})
        assert r.status_code == 200, r.text
        return r.json()["run"]["id"]

    def lines(self, hdr, run_id):
        """The frozen location lines, as the assurer's drill-down serves them."""
        r = self.c.get(f"/runs/{run_id}/lineage", headers=hdr)
        assert r.status_code == 200, r.text
        return [li for li in r.json()["line_items"] if li["method"] == "location"]

    def band(self, hdr, run_id, path=None, **params):
        r = self.c.get(path or f"/runs/{run_id}/uncertainty", headers=hdr,
                       params={"run_id": run_id, **params} if path else params)
        assert r.status_code == 200, r.text
        return r.json()

    def edit_frozen(self, run_id, edit_line=None, pedigree_method="keep"):
        """Write a state today's engine cannot produce onto a run it froze."""
        from app.models import CalculationRun, EmissionLineItem
        with self.Session() as s:
            if pedigree_method != "keep":
                s.get(CalculationRun, run_id).pedigree_method = pedigree_method
            for li in s.query(EmissionLineItem).filter(
                    EmissionLineItem.run_id == run_id).order_by(EmissionLineItem.id):
                if edit_line is not None:
                    d = json.loads(li.details)
                    edit_line(li, d)
                    li.details = json.dumps(d)
            s.commit()

    def frozen_rows(self, run_id):
        from app.models import CalculationRun, EmissionLineItem
        with self.Session() as s:
            run = s.get(CalculationRun, run_id)
            cols = {c.name: getattr(run, c.name) for c in CalculationRun.__table__.columns}
            return cols, [(li.id, li.co2e, li.details) for li in s.query(EmissionLineItem)
                          .filter(EmissionLineItem.run_id == run_id)
                          .order_by(EmissionLineItem.id)]
