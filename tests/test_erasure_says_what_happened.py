"""An erasure is stated only where it happened (services/erasure_record.py).

A redaction overwrites only the free text a row held, so a row that held none has nothing
erased, and a request that finds a row redacted already erases nothing. Two answers said
otherwise. `DELETE /activities/{id}` with mode=auto, on a row a filed run froze, said "its
free text was erased" whatever the redaction did. `GET /organisations/export` said that
`redacted_activities` counts the rows whose free text was erased, while it counts every
row with `redacted_at`, those that held no free text too.

On a database the migration chain built, behind the engine the app builds, through HTTP.
The one state no request produces, an activity holding no free text at all, is stored
through the ORM: an upload always records its file's name.
"""
import io
import os
import re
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

ROOT = Path(__file__).resolve().parents[1]
CSV = (b"date,category,subcategory,description,quantity,unit,geo\n"
       b"2024-03-01,electricity,,HQ meter - contact Dana Whitfield,1000,kWh,GB\n")


@pytest.fixture(scope="module")
def migrated(tmp_path_factory):
    path = tmp_path_factory.mktemp("erasure_record") / "head.db"
    done = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT,
                          env={**os.environ, "DATABASE_URL": f"sqlite:///{path}",
                               "PYTHONPATH": str(ROOT)},
                          capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]
    return path


@pytest.fixture
def env(migrated, tmp_path):
    """One tenant with an activity that holds free text (uploaded), one that holds none,
    and a filed run that froze both."""
    path = tmp_path / "erasure.db"
    shutil.copy(migrated, path)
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
        c = TestClient(main_mod.app)
        made = c.post("/organisations", params={"name": "Erasing"}).json()
        hdr = {"X-API-Key": made["api_key"]}
        with Session() as s:
            f = EmissionFactor(source="TEST", version="1", geography="GB", year=2024,
                               category="electricity", subcategory="", unit="kWh",
                               gwp_set="AR6", value=0.17)
            s.add(f)
            s.flush()
            s.add(ActivityRecord(organisation_id=made["id"], date="2024-05-01",
                                 category="electricity", subcategory="", description=None,
                                 source_file=None, quantity=7.0, unit="kWh", geo="GB",
                                 factor_id=f.id, mapping_status="auto"))
            s.commit()
        up = c.post("/activities/upload_csv", headers=hdr,
                    files={"file": ("hq-jan-dana.csv", io.BytesIO(CSV), "text/csv")})
        assert up.status_code == 200, up.text
        acts = c.get("/activities", headers=hdr).json()["items"]
        held = next(a["id"] for a in acts if a["description"])
        bare = next(a["id"] for a in acts if not a["description"])
        assert c.post("/calculate/run", headers=hdr).status_code == 200   # freezes both
        yield SimpleNamespace(c=c, hdr=hdr, held=held, bare=bare, Session=Session,
                              org_id=made["id"])
    finally:
        main_mod.app.dependency_overrides.pop(main_mod.get_db, None)
        engine.dispose()


def _erase(env, activity_id):
    r = env.c.delete(f"/activities/{activity_id}", headers=env.hdr)          # mode=auto
    assert r.status_code == 200, r.text
    assert r.json()["blocking_runs"], r.json()                      # kept, not deleted
    return r.json()


def test_auto_erasure_of_a_frozen_row_states_only_the_erasure_that_happened(env):
    """mode=auto keeps a row a filed run froze, and its note says why. It also said "its
    free text was erased" whatever the redaction did: over a row that held no free text
    (fields_cleared [], nothing_to_redact true, whose own note it overwrote) and over a row
    an earlier request had redacted, where this one changed nothing. The control is the
    same request on a row that held text: that note must still say it was erased."""
    empty = _erase(env, env.bare)
    held = _erase(env, env.held)                    # the control: it held text
    again = [_erase(env, env.bare), _erase(env, env.held)]     # both redacted already
    assert (empty["action"], empty["fields_cleared"], empty["nothing_to_redact"]) == (
        "redacted", [], True)
    assert set(held["fields_cleared"]) == {"description", "source_file"}
    assert "free text was erased" in held["note"] and "reproducible" in held["note"]
    assert "nothing was erased" in empty["note"] and "reproducible" in empty["note"]
    for body in [empty] + again:
        assert "free text was erased" not in body["note"], body
    for body in again:
        assert body["action"] == "already_redacted"
        assert "changed nothing" in body["note"], body


def test_the_export_counts_as_erased_only_the_rows_a_redaction_erased(env):
    """The figure a note of the export gives for the rows whose free text was erased must
    be the number of exported rows carrying a tombstone. The control is the same export
    before the row that held no free text is redacted: there the two counts agree, and
    the old note was true; redacting that row is the cause of every difference."""
    def export():
        body = env.c.get("/organisations/export", headers=env.hdr).json()
        rows = {a["id"]: a for a in body["data"]["activities"]}
        tombstoned = sorted(i for i, a in rows.items() if a["redacted_at"] and any(
            str(a[f] or "").startswith("[redacted ") for f in ("description", "source_file")))
        named = [k for n in body["notes"] for k in re.findall(r"(\w+) counts them", n)]
        return body, rows, tombstoned, named

    _erase(env, env.held)
    body, rows, tombstoned, named = export()                     # the control
    assert (tombstoned, body["redacted_activities"]) == ([env.held], 1)
    assert named and all(body.get(k) == 1 for k in named), (named, body["notes"])

    _erase(env, env.bare)                                        # it held no free text
    body, rows, tombstoned, named = export()
    assert (tombstoned, body["redacted_activities"]) == ([env.held], 2)
    bare = rows[env.bare]
    assert bare["redacted_at"] and not bare["description"] and not bare["source_file"]
    assert named and all(body.get(k) == len(tombstoned) for k in named), (
        named, {k: body.get(k) for k in named}, body["notes"])
    assert body.get("erased_activities") == 1


def _counts(env):
    body = env.c.get("/organisations/export", headers=env.hdr).json()
    return body, (body["redacted_activities"], body["erased_activities"],
                  body.get("erased_activities_unknown_reason", "the key is missing"))


def test_a_row_that_held_only_its_file_name_counts_as_erased(env):
    """A row uploaded with no description holds one piece of free text, its file's name,
    and a redaction erases it: the tombstone is in source_file alone, and the row is
    counted as erased like one whose description was erased."""
    up = env.c.post("/activities/upload_csv", headers=env.hdr, files={"file": (
        "only-its-name.csv", io.BytesIO(CSV.replace(b"HQ meter - contact Dana Whitfield",
                                                    b"")), "text/csv")})
    assert up.status_code == 200, up.text
    named = next(a for a in env.c.get("/activities", headers=env.hdr).json()["items"]
                 if a["source_file"] == "only-its-name.csv")
    assert not named["description"]
    r = env.c.delete(f"/activities/{named['id']}", headers=env.hdr,
                     params={"mode": "redact"})
    assert (r.status_code, r.json()["fields_cleared"]) == (200, ["source_file"]), r.text
    body, counts = _counts(env)
    row = next(a for a in body["data"]["activities"] if a["id"] == named["id"])
    assert row["source_file"].startswith("[redacted ") and not row["description"]
    assert counts == (1, 1, None)


def test_a_row_redacted_before_tombstones_named_their_activity_is_not_counted(env):
    """Before tombstones named their activity a redaction wrote [redacted <time> -
    <reason>] over both fields, whether or not they held text, so a row it redacted cannot
    say whether free text was erased from it. Counted as erased, the export asserts an
    erasure that may never have happened; as not erased, that there was nothing to erase.
    erased_activities is null with the reason, which the note names. The control is the
    same export before that row exists."""
    _erase(env, env.held)
    assert _counts(env)[1] == (1, 1, None)                       # the control
    mark = "[redacted 2026-11-10T12:00:00+00:00 - erasure_request]"
    with env.Session() as s:                    # as redact_activity wrote it at 591fa94
        s.add(ActivityRecord(organisation_id=env.org_id, date="2024-06-01",
                             category="electricity", subcategory="", description=mark,
                             source_file=mark, quantity=3.0, unit="kWh", geo="GB",
                             mapping_status="auto", redacted_at="2026-11-10T12:00:00+00:00",
                             redaction_reason="erasure_request"))
        s.commit()
    body, (redacted, erased, why) = _counts(env)
    assert (redacted, erased) == (2, None), body
    assert why and "1 redacted row(s)" in why and "1 other row(s)" in why, why
    note = next(n for n in body["notes"] if "erased_activities counts them" in n)
    assert "[redacted <time> - <reason>]" in note and "erased_activities_unknown_reason" in note
