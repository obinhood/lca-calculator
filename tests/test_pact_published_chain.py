"""PACT v3 PublishedEvent, second half: what is SERVED about a superseded footprint, and
telling each holder the CURRENT footprint however the chain arrives and however a read
and a supersession interleave. The record, the queue, revocation and lifecycle are in
test_pact_published_event.py.

Spec (Tech Specs v3.0.3): section 7.2 — after creation a footprint MUST NOT change EXCEPT
its status to Deprecated; 7.2.1 — the old PCF MUST have its status set to Deprecated;
4.6.1 — Deprecated "SHOULD NOT be used by data recipients"; 4.13.1 — an error is
`{code, message}`; 4.3.1 — an id is a UUID (RFC 4122: case-insensitive on input).
"""
import json
import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import sessionmaker

from app import main as main_mod
from app.database import Base
from app.models import PactClient, PactOutboundEvent, ProductFootprint
from app.services import pact_holdings as H
from app.services import pact_outbound as O
from app.services.secret_box import KEY_ENV_VAR
from tests.pact_outbound_util import (  # noqa: F401  (env is a fixture)
    ACCEPTED_AT, KEY, env, _configure, _request, _rows, _second_tenant,
)
from tests.postgres_util import BACKENDS
from tests.test_pact_host import _doc
from tests.test_pact_published_event import (
    _auth, _get, _held, _list, _partner, _published, _supersede,
)

def _import(env, doc, direction="published"):
    return env["client"].post("/pact/footprints/import", headers=env["hdr"],
                              params={"direction": direction}, json=doc)


def _status(env, pf_id):
    env["db"].expire_all()
    return env["db"].query(ProductFootprint).filter_by(pf_id=pf_id).one().status


def _told(env):
    """{partner client_id: [data.pfIds of each PublishedEvent queued to it, in order]}"""
    ids = {c.id: c.client_id for c in env["db"].query(PactClient)}
    out = {}
    for r in _published(env):
        out.setdefault(ids[r.pact_client_id], []).append(
            json.loads(r.payload)["data"]["pfIds"])
    return out


@pytest.fixture(params=BACKENDS)
def file_env(request, tmp_path, monkeypatch):
    """`env` on a SQLite FILE, and on PostgreSQL (tests/postgres_util.py), where each
    session has its own connection, so a commit on one is a real concurrent commit to the
    other."""
    monkeypatch.setenv(KEY_ENV_VAR, KEY)
    monkeypatch.setattr(O, "utcnow", lambda: ACCEPTED_AT)
    if request.param == "postgresql":
        engine = request.getfixturevalue("postgres_engine")
    else:
        engine = create_engine(f"sqlite:///{tmp_path / 'race.db'}",
                               connect_args={"check_same_thread": False, "timeout": 30})
        Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()
    main_mod.app.dependency_overrides[main_mod.get_db] = override
    client = TestClient(main_mod.app)
    hdr = {"X-API-Key": client.post("/organisations",
                                    params={"name": "Owner"}).json()["api_key"]}
    docs = [_doc(), _doc()]
    for d in docs:
        assert client.post("/pact/footprints/import", headers=hdr,
                           params={"direction": "published"}, json=d).status_code == 200
    creds = client.post("/pact/clients", headers=hdr,
                        json={"partner_name": "Partner"}).json()
    db = Session()
    try:
        yield {"client": client, "hdr": hdr, "creds": creds, "docs": docs,
               "Session": Session, "db": db}
    finally:
        db.close()
        main_mod.app.dependency_overrides.clear()
        engine.dispose()


# --- what is served (7.2.1) -----------------------------------------------------------------

def test_a_superseded_footprint_is_served_as_deprecated_and_nothing_else_changes(env):
    d0, d1 = env["docs"]
    n = _supersede(env, d0["id"])
    p = env["creds"]
    got = _get(env, p, d0["id"]).json()["data"]
    assert got["status"] == "Deprecated"
    assert dict(got, status="Active") == d0           # 7.2: status is the only change
    listed = {d["id"]: d["status"] for d in _list(env, p).json()["data"]}
    assert listed == {d0["id"]: "Deprecated", d1["id"]: "Active", n["id"]: "Active"}
    assert [d["status"] for d in _list(env, p, status="Deprecated").json()["data"]] \
        == ["Deprecated"]
    assert {d["status"] for d in _list(env, p, status="Active").json()["data"]} \
        == {"Active"}


def test_a_request_answer_carries_the_served_status_and_tells_the_current_one(env):
    d0 = env["docs"][0]
    n = _supersede(env, d0["id"])
    assert _configure(env).status_code == 200
    assert _request(env, [d0["productIds"][0]]).status_code == 200
    (answer,) = [r for r in _rows(env) if r.request_event_id]
    assert [(f["id"], f["status"]) for f in json.loads(answer.payload)["data"]["pfs"]] \
        == [(d0["id"], "Deprecated")]
    assert _told(env) == {env["creds"]["client_id"]: [[n["id"]]]}


# --- telling a holder the current head ------------------------------------------------------

def test_a_partner_first_handed_a_superseded_footprint_is_told_the_current_one(env):
    d0 = env["docs"][0]["id"]
    n = _supersede(env, d0)
    p, q = env["creds"], _partner(env, "Q")
    assert _get(env, p, d0).json()["data"]["status"] == "Deprecated"
    assert _told(env) == {p["client_id"]: [[n["id"]]]}
    _get(env, p, d0)
    _list(env, p)
    _list(env, p, status="Deprecated")                 # again, by every path ...
    assert _told(env) == {p["client_id"]: [[n["id"]]]}  # ... and told once
    assert _get(env, q, n["id"]).status_code == 200    # handed only the current one:
    assert q["client_id"] not in _told(env)            # nothing to tell
    r = _partner(env, "R")
    _list(env, r)                                      # handed both d0 AND its head:
    assert r["client_id"] not in _told(env)            # nothing to tell either


def test_a_holder_is_told_each_new_head_of_its_chain(env):
    d0 = env["docs"][0]["id"]
    p = env["creds"]
    _get(env, p, d0)
    n1 = _supersede(env, d0)
    n2 = _supersede(env, n1["id"])                     # names N1 only; P never fetched N1
    assert _told(env) == {p["client_id"]: [[n1["id"]], [n2["id"]]]}
    assert _get(env, p, n1["id"]).json()["data"]["status"] == "Deprecated"   # late
    assert _told(env) == {p["client_id"]: [[n1["id"]], [n2["id"]]]}          # once


def test_an_out_of_order_chain_names_only_its_current_head(env):
    d0 = env["docs"][0]["id"]
    p = env["creds"]
    _get(env, p, d0)
    n1 = _doc(precedingPfIds=[d0])
    n2 = _doc(precedingPfIds=[n1["id"]])
    n3 = _doc(precedingPfIds=[n2["id"]])
    for d in (n3, n2, n1):
        assert _import(env, d).status_code == 200
    assert [_status(env, d["id"]) for d in (n1, n2, n3)] \
        == ["Deprecated", "Deprecated", "Active"]
    assert _told(env) == {p["client_id"]: [[n3["id"]]]}


def test_another_tenant_s_footprint_is_never_a_current_one_here(env):
    """The other tenant publishes W naming this tenant's N as its predecessor. N is still
    current HERE: the walk stays inside the tenant, so W is neither named nor reached."""
    d0 = env["docs"][0]["id"]
    p = env["creds"]
    _get(env, p, d0)
    other = _second_tenant(env)
    n = _doc(precedingPfIds=[d0])
    w = _doc(precedingPfIds=[n["id"]])
    assert env["client"].post("/pact/footprints/import", headers=other["hdr"],
                              params={"direction": "published"}, json=w).status_code == 200
    assert _import(env, n).json()["deprecated_on_arrival_by"] == []
    assert _status(env, n["id"]) == "Active"
    assert _told(env) == {p["client_id"]: [[n["id"]]]}


def test_a_supersession_cycle_terminates_and_names_nothing_superseded(env):
    d0 = env["docs"][0]["id"]
    p = env["creds"]
    _get(env, p, d0)
    a = _doc()
    b = _doc(precedingPfIds=[a["id"]])
    a["precedingPfIds"] = [d0, b["id"]]                # a <-> b
    assert _import(env, b).status_code == 200
    assert _import(env, a).status_code == 200
    assert _status(env, a["id"]) == _status(env, b["id"]) == "Deprecated"
    assert _told(env) == {}


# --- the race between a read and a supersession --------------------------------------------

def test_a_supersession_committed_while_a_read_is_in_flight_still_reaches_the_reader(
        file_env, monkeypatch):
    """The read has built its page from d0 (Active); the import of N, naming d0, commits
    on another connection; only then is the hand-over recorded. The import could not see
    the holding, so the read must see the supersession, after its own commit."""
    e = file_env
    d0 = e["docs"][0]["id"]
    n = _doc(precedingPfIds=[d0])
    real = H.record_served

    def interleaved(db, **kw):
        monkeypatch.setattr(H, "record_served", real)
        t = threading.Thread(target=lambda: _import(e, n))
        t.start()
        t.join()
        assert _status(e, d0) == "Deprecated"
        return real(db, **kw)
    monkeypatch.setattr(H, "record_served", interleaved)
    r = _get(e, e["creds"], d0)
    assert r.status_code == 200 and r.json()["data"]["status"] == "Active"   # read before
    assert _held(e) == {e["creds"]["client_id"]: {d0: "get"}}
    assert _told(e) == {e["creds"]["client_id"]: [[n["id"]]]}


def test_a_holder_the_import_could_not_see_is_found_after_the_import_commits(
        env, monkeypatch):
    """The other order: a holding committed after the import's own transaction looked.
    Simulated by blinding that first look; the look after the commit must find it."""
    d0 = env["docs"][0]["id"]
    p = env["creds"]
    _get(env, p, d0)
    real = getattr(H, "notify_lineage", None)
    looks = []

    def blind_first(db, **kw):
        looks.append(kw.get("pf_id"))
        return 0 if len(looks) == 1 else real(db, **kw)
    monkeypatch.setattr(H, "notify_lineage", blind_first, raising=False)
    n = _supersede(env, d0)
    assert looks == [n["id"], n["id"]]
    assert _told(env) == {p["client_id"]: [[n["id"]]]}


def test_a_failed_look_after_a_request_is_refused_and_a_resend_looks_again(
        env, monkeypatch):
    d0 = env["docs"][0]
    n = _supersede(env, d0["id"])
    assert _configure(env).status_code == 200

    def locked(db, **kw):
        raise OperationalError("SELECT", {}, Exception("database is locked"))
    monkeypatch.setattr(H, "notify_handed_over", locked)
    r = _request(env, [d0["productIds"][0]], event_id="req-1")
    assert r.status_code == 500 and r.json()["code"] == "InternalError"
    assert [x.request_event_id for x in _rows(env)] == ["req-1"]    # the answer is queued
    assert _told(env) == {}
    monkeypatch.undo()
    assert _request(env, [d0["productIds"][0]], event_id="req-1").status_code == 200
    assert _told(env) == {env["creds"]["client_id"]: [[n["id"]]]}   # the resend looked


def test_a_failed_look_after_an_import_is_reported_and_a_re_import_looks_again(
        env, monkeypatch):
    d0 = env["docs"][0]["id"]
    p = env["creds"]
    _get(env, p, d0)
    real = H.notify_lineage
    looks = []

    def first_blind_then_broken(db, **kw):
        looks.append(1)
        if len(looks) == 1:
            return 0                       # the in-transaction look misses the holder ...
        raise OperationalError("SELECT", {}, Exception("database is locked"))  # ... and
    monkeypatch.setattr(H, "notify_lineage", first_blind_then_broken)   # the second fails
    n = _doc(precedingPfIds=[d0])
    r = _import(env, n)
    # Stored, but not a 200: an automated client retries a non-2xx.
    assert r.status_code == 503 and r.json()["stored"] is True
    assert r.json()["holder_check_completed"] is False
    assert r.json()["reason"].startswith(
        "document stored; the holder check did not complete; re-importing the identical "
        "document retries it")
    assert _status(env, n["id"]) == "Active" and _status(env, d0) == "Deprecated"
    assert _told(env) == {}
    retry = _import(env, n)                            # an identical retry whose look
    assert retry.status_code == 503                    # fails again says so again
    assert retry.json()["idempotent"] is True and retry.json()["holder_check_completed"] is False
    monkeypatch.setattr(H, "notify_lineage", real)
    again = _import(env, n)
    assert again.status_code == 200
    assert again.json()["idempotent"] is True and again.json()["published_events_queued"] == 1
    assert "holder_check_completed" not in again.json()
    assert _told(env) == {p["client_id"]: [[n["id"]]]}


def test_a_second_notice_of_the_same_footprint_to_the_same_partner_is_refused(env):
    assert hasattr(PactOutboundEvent, "published_pf_id")
    d0 = env["docs"][0]["id"]
    _get(env, env["creds"], d0)
    n = _supersede(env, d0)
    assert _import(env, n).json().get("idempotent") is True
    (row,) = _published(env)
    assert row.published_pf_id == n["id"]
    env["db"].add(PactOutboundEvent(
        organisation_id=row.organisation_id, pact_client_id=row.pact_client_id,
        event_id="another", event_type=row.event_type, published_pf_id=n["id"],
        payload=row.payload, status="pending", attempt_count=0,
        created_at=row.created_at))
    with pytest.raises(IntegrityError):
        env["db"].commit()
    env["db"].rollback()


# --- reads stay reads ------------------------------------------------------------------------

def test_a_re_read_writes_nothing(env):
    """Not the hand-over, which is held, and not the notice of a superseded footprint on
    the page, which is queued: a re-read takes no write lock. P reads only the superseded
    d0, so its notice is due on every read; Q lists everything."""
    p, q = env["creds"], _partner(env, "Q")
    d0 = env["docs"][0]["id"]
    _supersede(env, d0)
    reads = [(p, "/3/footprints?status=Deprecated"), (p, f"/3/footprints/{d0}"),
             (q, "/3/footprints"), (q, f"/3/footprints/{d0}")]
    for who, path in reads:                            # the first reads write ...
        assert env["client"].get(path, headers=_auth(env, who)).status_code == 200
    assert len(_told(env)[p["client_id"]]) == 1        # ... P's one notice among them
    hdrs = [(_auth(env, who), path) for who, path in reads]
    writes = []
    engine = env["db"].get_bind()

    def spy(conn, cursor, statement, *a):
        if statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
            writes.append(statement[:50])
    event.listen(engine, "before_cursor_execute", spy)
    try:
        for h, path in hdrs:
            assert env["client"].get(path, headers=h).status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", spy)
    assert writes == []
    assert len(_told(env)[p["client_id"]]) == 1 and q["client_id"] not in _told(env)


def test_a_hand_over_that_cannot_be_recorded_is_refused_in_the_pact_shape(env, monkeypatch):
    def locked(db, **kw):
        raise OperationalError("INSERT INTO pact_footprint_holdings", {},
                               Exception("database is locked"))
    monkeypatch.setattr(H, "record_served", locked)
    c = TestClient(main_mod.app, raise_server_exceptions=False)
    h = _auth(env, env["creds"])
    for path in ("/3/footprints", f"/3/footprints/{env['docs'][0]['id']}"):
        r = c.get(path, headers=h)
        assert r.status_code == 500
        assert r.headers["content-type"].startswith("application/json"), r.text
        assert set(r.json()) == {"code", "message"} and r.json()["code"] == "InternalError"
    monkeypatch.undo()
    assert c.get("/3/footprints", headers=h).status_code == 200        # control


def test_a_document_that_cannot_be_rendered_is_neither_served_nor_recorded(env):
    """A row stored before import refused non-finite numbers: rendering it fails, and it
    must fail BEFORE the hand-over is recorded."""
    d0 = env["docs"][0]
    bad = dict(d0, extensions=[{"specVersion": "2.0.0",
                                "dataSchema": "https://x.example/s.json",
                                "data": {"v": float("nan")}}])
    env["db"].query(ProductFootprint).filter_by(pf_id=d0["id"]).update(
        {"document": json.dumps(bad)})
    env["db"].commit()
    c = TestClient(main_mod.app, raise_server_exceptions=False)
    h = _auth(env, env["creds"])
    for path in (f"/3/footprints/{d0['id']}", "/3/footprints"):
        r = c.get(path, headers=h)
        assert r.status_code == 500
        assert r.headers["content-type"].startswith("application/json"), r.text
        assert r.json()["code"] == "InternalError"
    assert _held(env) == {}


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity", "1e999", "1.5"])
def test_a_document_with_a_non_finite_number_is_refused(env, token):
    d = _doc()
    raw = json.dumps(d)[:-1] + (', "extensions": [{"specVersion": "2.0.0", '
                                '"dataSchema": "https://x.example/s.json", '
                                f'"data": {{"v": {token}}}}}]}}')
    r = env["client"].post("/pact/footprints/import", headers=env["hdr"],
                           params={"direction": "published"}, content=raw)
    stored = env["db"].query(ProductFootprint).filter_by(pf_id=d["id"]).count()
    if token == "1.5":                                   # control: a finite number
        assert r.status_code == 200 and stored == 1
    else:
        assert r.status_code == 422 and stored == 0
        assert "RFC 8259" in r.json()["reason"]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), 1.5])
def test_an_already_decoded_document_with_a_non_finite_number_is_refused(value):
    """The same refusal when a caller hands `parse_document` a decoded object, where the
    JSON parser never ran: found wherever it is nested."""
    from app.services.pact import parse_document
    doc, err = parse_document({"pcf": {"a": [1, {"v": value}]}})
    if value == 1.5:                                      # control: a finite number
        assert err is None and doc["pcf"]["a"][1]["v"] == 1.5
    else:
        assert doc is None and "$.pcf.a[1].v" in err and "RFC 8259" in err


# --- ids, and who may supersede whom ---------------------------------------------------------

def test_preceding_ids_match_whatever_their_letter_case(env):
    d0 = env["docs"][0]["id"]
    p = env["creds"]
    _get(env, p, d0)
    n = _doc(precedingPfIds=[d0.upper()])
    assert _import(env, n).status_code == 200
    assert _status(env, d0) == "Deprecated"
    assert _told(env) == {p["client_id"]: [[n["id"]]]}
    w = _doc(precedingPfIds=[n["id"].upper()])            # and out of order: W first ...
    m = _doc(precedingPfIds=[w["id"]])
    v = _doc(precedingPfIds=[m["id"].upper()])
    assert _import(env, v).status_code == 200
    r = _import(env, m).json()                            # ... M arrives superseded by V
    assert r["deprecated_on_arrival_by"] == [v["id"]]
    assert _import(env, w).status_code == 200            # W links N's chain to V
    assert [_status(env, x["id"]) for x in (n, w, m, v)] == ["Deprecated"] * 3 + ["Active"]
    assert _told(env) == {p["client_id"]: [[n["id"]], [v["id"]]]}


def test_a_footprint_id_is_one_id_whatever_its_letter_case(env):
    d0 = env["docs"][0]
    r = _get(env, env["creds"], d0["id"].upper())
    assert r.status_code == 200 and r.json()["data"]["id"] == d0["id"]
    twin = dict(d0, id=d0["id"].upper(), productDescription="changed")
    assert _import(env, twin).status_code == 409        # same id, different content
    up = _doc()
    up["id"] = up["id"].upper()                         # stored as imported: UPPERCASE
    assert _import(env, up).status_code == 200
    p = env["creds"]
    _get(env, p, up["id"].lower())
    n = _doc(precedingPfIds=[up["id"].lower()])         # its successor names it lowercase
    assert _import(env, n).json()["deprecated_superseded"] == [up["id"]]
    assert _status(env, up["id"]) == "Deprecated"
    assert _told(env) == {p["client_id"]: [[n["id"]]]}


def test_a_received_footprint_never_supersedes_a_published_one(env):
    d0 = env["docs"][0]["id"]
    p = env["creds"]
    _get(env, p, d0)
    assert _import(env, _doc(precedingPfIds=[d0]), "received").status_code == 200
    assert _status(env, d0) == "Active"
    assert _told(env) == {}
    n = _doc()                                           # nor out of order
    assert _import(env, _doc(precedingPfIds=[n["id"]]), "received").status_code == 200
    assert _import(env, n).json()["deprecated_on_arrival_by"] == []
    assert _status(env, n["id"]) == "Active"


def test_a_published_footprint_never_supersedes_a_received_one(env):
    r0 = _doc()
    assert _import(env, r0, "received").status_code == 200
    assert _import(env, _doc(precedingPfIds=[r0["id"]])).status_code == 200
    assert _status(env, r0["id"]) == "Active"
