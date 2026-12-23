"""The delivery worker records an attempt only against the row it claimed (JT-1).

`_attempt` commits before its network I/O, so nothing pins the row while the partner is
waited on. A tenant that deleted itself meanwhile took the row with it, and `_record`
re-read it by bare id: on any database `None.attempt_count` raised, the cron run stopped,
and every due row behind it, of any tenant, waited for the next run. On SQLite the next
outbox row inserted reuses the highest deleted id, so the other tenant's NEW row was the
one read, and the deleted tenant's attempt, its partner's redirect host in the detail,
was written into the other tenant's permanent delivery log and export.

Now the row is claimed by what no other row shares (id, organisation, CloudEvents id) and
re-read by it after the I/O: a row that is gone is counted `row_gone`, and no attempt is
written anywhere. The worker and the API run in TWO PROCESSES on one migrated SQLite file,
the worker through the cron entry point. Each control is the same run with the deletion
left out: what varies is the cause.
"""
import base64
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing

import pytest
from cryptography.fernet import Fernet

from app.services.secret_box import KEY_ENV_VAR
from tests.test_demo_seed import ROOT, _sql, migrated_db, shared  # noqa: F401  (fixtures)
from tests.test_pact_host import _doc

A_HOST, B_HOST = "a-host.example", "b-host.example"


def _tenant(client, name, host):
    made = client.post("/organisations", params={"name": name}).json()
    hdr = {"X-API-Key": made["api_key"]}
    doc = _doc()
    assert client.post("/pact/footprints/import", headers=hdr,
                       params={"direction": "published"}, json=doc).status_code == 200
    creds = client.post("/pact/clients", headers=hdr, json={"partner_name": name}).json()
    put = client.put(f"/pact/clients/{creds['client_id']}/recipient", headers=hdr, json={
        "events_url": f"https://{host}/3/events", "token_url": f"https://{host}/auth/token",
        "recipient_client_id": f"{name}-at-partner",
        "recipient_client_secret": f"secret-{name}"})
    assert put.status_code == 200, put.text
    return {"name": name, "org_id": made["id"], "hdr": hdr, "creds": creds, "doc": doc}


def _request(client, t, event_id):
    """The tenant's partner asks for its footprint: a RequestCreatedEvent on /3/events."""
    c = t["creds"]
    basic = base64.b64encode(f"{c['client_id']}:{c['client_secret']}".encode()).decode()
    tok = client.post("/auth/token", headers={"Authorization": f"Basic {basic}"},
                      data={"grant_type": "client_credentials"}).json()["access_token"]
    ev = {"type": "org.wbcsd.pact.ProductFootprint.RequestCreatedEvent.3",
          "specversion": "1.0", "id": event_id, "source": "//partner.example/3/events",
          "time": "2027-02-01T10:00:00Z", "data": {"productId": t["doc"]["productIds"]}}
    r = client.post("/3/events", content=json.dumps(ev), headers={
        "Authorization": f"Bearer {tok}",
        "Content-Type": "application/cloudevents+json; charset=UTF-8"})
    assert r.status_code == 200, r.text
    return _sql(t["path"], "SELECT id FROM pact_outbound_events WHERE request_event_id = ?",
                event_id)[0][0]


class _Worker:
    """The cron entry point in its own process (tests/pact_worker_process.py), over the
    same database file, blocking in `block_host`'s event POST until released."""

    def __init__(self, path, block_host="-"):
        self.started, self.go = f"{path}.started", f"{path}.go"
        for f in (self.started, self.go):
            if os.path.exists(f):
                os.remove(f)
        env = {**os.environ, "DATABASE_URL": f"sqlite:///{path}", "PYTHONPATH": str(ROOT)}
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "tests.pact_worker_process", block_host, self.started,
             self.go], cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True)

    def wait_until_blocked(self):
        deadline = time.monotonic() + 60
        while not os.path.exists(self.started):
            assert self.proc.poll() is None, self.proc.communicate()
            assert time.monotonic() < deadline, "the worker never reached the event POST"
            time.sleep(0.05)

    def finish(self):
        open(self.go, "w").close()
        out, err = self.proc.communicate(timeout=120)
        lines = out.strip().splitlines()
        summary = json.loads(lines[-1]) if lines and lines[-1].startswith("{") else None
        return self.proc.returncode, summary, err


def _attempts(path, row_id):
    return _sql(path, "SELECT attempt_no, outcome, error_class, detail FROM "
                      "pact_delivery_attempts WHERE outbound_event_id = ? ORDER BY "
                      "attempt_no", row_id)


def _anywhere(path, text):
    return _sql(path, "SELECT COUNT(*) FROM pact_delivery_attempts WHERE detail LIKE ?",
                f"%{text}%")[0][0]


def _write(path, query, *args):
    with closing(sqlite3.connect(path)) as c:
        c.execute(query, args)
        c.commit()


def _delete(client, t):
    r = client.request("DELETE", "/organisations/self", headers=t["hdr"],
                       params={"confirm_org_name": t["name"], "confirm_irreversible": True})
    assert r.status_code == 200 and r.json()["verified_no_orphans"] is True, r.text


@pytest.fixture
def two_tenants(shared, monkeypatch):
    client, path = shared
    monkeypatch.setenv(KEY_ENV_VAR, Fernet.generate_key().decode())   # the worker's too
    a, b = _tenant(client, "Alpha", A_HOST), _tenant(client, "Beta", B_HOST)
    a["path"] = b["path"] = path
    return client, path, a, b


@pytest.mark.parametrize("deleted", [True, False], ids=["deleted", "control"])
def test_an_attempt_is_not_written_into_the_row_that_reuses_a_deleted_rows_id(
        two_tenants, deleted):
    client, path, a, b = two_tenants
    b_old = _request(client, b, "beta-old")
    code, summary, err = _Worker(path).finish()
    assert (code, summary and summary["delivered"]) == (0, 1), (code, summary, err)
    a_row = _request(client, a, "alpha-req")
    worker = _Worker(path, block_host=A_HOST)
    worker.wait_until_blocked()                     # Alpha's attempt is in flight ...
    if deleted:
        _delete(client, a)                          # ... and Alpha deletes itself
    b_new = _request(client, b, "beta-new")
    assert (b_new == a_row) is deleted, (b_old, a_row, b_new)    # SQLite reused the id
    code, summary, err = worker.finish()
    assert _attempts(path, b_new) == [], _attempts(path, b_new)
    assert summary is not None, err[-3000:]
    if deleted:
        assert _anywhere(path, "redirect-only-a-host") == 0
        assert (code, summary["row_gone"], summary["lease_lost"]) == (0, 1, 0), summary
    else:
        assert [x[2] for x in _attempts(path, a_row)] == ["redirect_not_followed"]
        assert (code, summary["undeliverable"], summary.get("row_gone", 0)) == (1, 1, 0), \
            summary
    outbox = client.get("/pact/outbox", headers=b["hdr"]).json()["items"]
    assert all(not item["attempts"] for item in outbox if item["id"] == b_new), outbox
    export = client.get("/organisations/export", headers=b["hdr"]).json()["data"]
    assert not any("redirect-only-a-host" in (x.get("detail") or "")
                   for x in export["pact_delivery_attempts"])
    # The next run delivers Beta's new row as its first attempt, counted once.
    code, summary, err = _Worker(path).finish()
    assert (code, summary and summary["delivered"]) == (0, 1), (code, summary, err)
    assert [x[:2] for x in _attempts(path, b_new)] == [(1, "delivered")]
    assert _sql(path, "SELECT attempt_count FROM pact_outbound_events WHERE id = ?",
                b_new) == [(1,)]


@pytest.mark.parametrize("deleted", [True, False], ids=["deleted", "control"])
def test_a_tenant_deleted_mid_attempt_does_not_stop_the_run(two_tenants, deleted):
    """Both rows due: Alpha's first. Alpha deletes itself while its partner is waited on,
    and Beta's row is still attempted, and delivered, in the same run."""
    client, path, a, b = two_tenants
    a_row, b_row = _request(client, a, "alpha-req"), _request(client, b, "beta-req")
    assert a_row < b_row
    worker = _Worker(path, block_host=A_HOST)
    worker.wait_until_blocked()
    if deleted:
        _delete(client, a)
    code, summary, err = worker.finish()
    assert code == (0 if deleted else 1), (code, summary, err[-3000:])
    assert summary is not None, err[-3000:]
    assert [x[:2] for x in _attempts(path, b_row)] == [(1, "delivered")]
    assert (summary["delivered"], summary.get("row_gone", 0)) == (1, int(deleted)), summary
    assert summary["attempted"] == 2, summary


def _run_in_process(path, before_sql=None):
    """One cron run, in this process, over the API's database file; what it answered, or
    what it raised: the run must complete, whatever vanished. `before_sql(statement)` is
    called before each statement the run sends."""
    from datetime import datetime, timezone

    from sqlalchemy import event
    from sqlalchemy.orm import sessionmaker

    from app.database import _make_engine
    from app.services import pact_delivery as D
    from tests.pact_worker_process import Transport
    engine = _make_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    if before_sql:
        event.listen(engine, "before_cursor_execute",
                     lambda conn, cursor, statement, *rest: before_sql(statement))
    db = sessionmaker(autocommit=False, autoflush=False, bind=engine)()
    try:
        return {"summary": D.deliver_due(db, datetime.now(timezone.utc),
                                         Transport("-", "", ""),
                                         resolver=lambda host, port: ["93.184.216.34"])}
    except Exception as exc:
        return {"raised": repr(exc)}
    finally:
        db.close()
        engine.dispose()


def _gone_and_run_on(outcome, path, b_row, attempted):
    assert "raised" not in outcome, outcome
    summary = outcome["summary"]
    assert (summary.get("row_gone"), summary["delivered"], summary["attempted"],
            summary["lease_lost"], summary["skipped_claimed_elsewhere"],
            summary["dead"]) == (1, 1, attempted, 0, 0, 0), summary
    assert [x[:2] for x in _attempts(path, b_row)] == [(1, "delivered")]
    assert _sql(path, "SELECT COUNT(*) FROM pact_delivery_attempts")[0][0] == 1


# Where in the run Alpha deletes itself, before its row is attempted: (the step wrapped,
# whether the deletion comes before or after it). Nothing is sent in between, so these
# run in process, with the step wrapped.
MOMENTS = {
    "before-its-claim": ("_claim", "before"),
    "after-its-claim": ("_claim", "after"),
    "before-its-hold": ("_organisation_suspended", "before"),
    "before-its-abandonment": ("_abandon_after", "before"),
}


@pytest.mark.parametrize("moment", list(MOMENTS))
def test_a_row_gone_before_its_attempt_is_counted_and_the_run_goes_on(
        two_tenants, monkeypatch, moment):
    from app.services import pact_delivery as D
    client, path, a, b = two_tenants
    a_row, b_row = _request(client, a, "alpha-req"), _request(client, b, "beta-req")
    if moment == "before-its-abandonment":          # Alpha's is past its 72 hours
        _write(path, "UPDATE pact_outbound_events SET abandon_after = ? WHERE id = ?",
               "2000-01-01T00:00:00Z", a_row)
    name, when = MOMENTS[moment]
    real, deleted = getattr(D, name), []

    def step(*args):                                # Alpha's row is the first one due
        if when == "before" and not deleted:
            deleted.append(a_row)
            _delete(client, a)
        out = real(*args)
        if when == "after" and not deleted:
            deleted.append(a_row)
            _delete(client, a)
        return out
    monkeypatch.setattr(D, name, step)
    outcome = _run_in_process(path)
    assert deleted == [a_row], outcome
    _gone_and_run_on(outcome, path, b_row, attempted=1)


def test_a_row_gone_while_its_attempt_is_recorded_is_counted_and_nothing_written(
        two_tenants):
    """After the attempt read its row back and before it moved it: the move matches
    nothing, and the row is read again before anything is written against it. The
    deletion is made just before the statement that moves the row (the only one that sets
    attempt_count), on another connection, as the API's own."""
    client, path, a, b = two_tenants
    a_row, b_row = _request(client, a, "alpha-req"), _request(client, b, "beta-req")
    deleted = []

    def before_sql(statement):
        moves = statement.startswith("UPDATE pact_outbound_events SET") and (
            "attempt_count" in statement)
        if moves and not deleted:                   # Alpha's is the first one recorded
            deleted.append(a_row)
            _delete(client, a)
    outcome = _run_in_process(path, before_sql)
    assert deleted == [a_row], outcome
    _gone_and_run_on(outcome, path, b_row, attempted=2)
