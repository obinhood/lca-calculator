"""PACT v3 PublishedEvent: who holds which footprint, and telling them when it changes.

The gap these pin: `GET /3/footprints` served every footprint to every client and recorded
no per-partner read, so nothing could say which partner had to be notified when a
footprint was superseded, and the host sent no PublishedEvent at all. Notifying from the
outbox alone would have missed every partner that pulled synchronously.

Spec (Tech Specs v3.0.3): section 5.8.4 sends a PublishedEvent "to relevant data
recipients" with `data.pfIds` naming footprints "published or updated"; section 6.2.2 sends
it to a recipient the data owner has already "sent a PCF to"; section 7.2.1 makes an update
a NEW footprint naming the old in `precedingPfIds`, the old one Deprecated.
"""
import json
import threading
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import Organisation, PactClient, PactFootprintHolding, PactOutboundEvent
from app.services.pact_host import CLOUDEVENTS_MEDIA_TYPE, EVENT_TYPES, validate_event
from tests.pact_outbound_util import (  # noqa: F401  (env is a fixture)
    EVENTS_URL, TOKEN_URL, NOW, FakeTransport, env, _bearer,
    _configure, _deliver, _member_token, _request, _restore_org, _revoke_org, _rows,
    _second_tenant,
)
from tests.test_pact_host import _doc

PUBLISHED = EVENT_TYPES["published"]


def _partner(env, name):
    return env["client"].post("/pact/clients", headers=env["hdr"],
                              json={"partner_name": name}).json()


def _auth(env, creds):
    return {"Authorization": f"Bearer {_bearer(env, creds)}"}


def _list(env, creds, **params):
    r = env["client"].get("/3/footprints", headers=_auth(env, creds), params=params)
    assert r.status_code == 200, r.text
    return r


def _get(env, creds, pf_id):
    return env["client"].get(f"/3/footprints/{pf_id}", headers=_auth(env, creds))


def _held(env):
    env["db"].expire_all()
    out = {}
    for h, cid in env["db"].query(PactFootprintHolding, PactClient.client_id).join(
            PactClient, PactClient.id == PactFootprintHolding.pact_client_id):
        out.setdefault(cid, {})[h.pf_id] = h.first_served_via
    return out


def _supersede(env, *old_ids, hdr=None, **over):
    """Publish a NEW footprint naming `old_ids` in precedingPfIds (section 7.2.1)."""
    doc = _doc(precedingPfIds=list(old_ids), **over)
    r = env["client"].post("/pact/footprints/import", headers=hdr or env["hdr"],
                           params={"direction": "published"}, json=doc)
    assert r.status_code == 200 and r.json()["stored"], r.text
    return doc


def _published(env):
    return [r for r in _rows(env) if r.event_type == PUBLISHED]


def _recipients(env, rows):
    ids = {c.id: c.client_id for c in env["db"].query(PactClient)}
    return sorted(ids[r.pact_client_id] for r in rows)


# --- the record ------------------------------------------------------------------------------

def test_every_path_that_hands_over_a_footprint_records_who_holds_it(env):
    d0, d1 = (d["id"] for d in env["docs"])
    lister, getter, asker = env["creds"], _partner(env, "B"), _partner(env, "C")
    _list(env, lister)
    assert _get(env, getter, d0).status_code == 200
    assert _configure(env, creds=asker).status_code == 200
    assert _request(env, [env["docs"][1]["productIds"][0]], creds=asker).status_code == 200
    assert _held(env) == {lister["client_id"]: {d0: "list", d1: "list"},
                          getter["client_id"]: {d0: "get"},
                          asker["client_id"]: {d1: "request"}}


def test_nothing_is_recorded_when_nothing_is_handed_over(env):
    p = env["creds"]
    assert _get(env, p, "00000000-0000-4000-8000-000000000000").status_code == 404
    _list(env, p, productId="urn:pact:product:customcode:x:none")      # matches nothing
    # A request that is refused (no events endpoint) queues no answer and hands nothing.
    assert _request(env, [env["docs"][0]["productIds"][0]]).status_code == 400
    assert _held(env) == {}


def test_a_page_is_recorded_by_one_statement_and_a_reread_adds_nothing(env):
    p = env["creds"]
    _bearer(env, p)                                       # warm up outside the count
    inserts = []
    engine = env["db"].get_bind()

    def count(conn, cursor, statement, *a):
        if statement.lstrip().upper().startswith("INSERT INTO PACT_FOOTPRINT_HOLDINGS"):
            inserts.append(statement)
    event.listen(engine, "before_cursor_execute", count)
    try:
        _list(env, p)
        assert len(inserts) == 1, "one statement per page, not one per footprint"
        _list(env, p)
        _get(env, p, env["docs"][0]["id"])
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert env["db"].query(PactFootprintHolding).count() == 2
    assert set(_held(env)[p["client_id"]].values()) == {"list"}    # first serve is kept


def test_a_second_holding_of_the_same_footprint_by_the_same_partner_is_refused(env):
    _list(env, env["creds"])
    h = env["db"].query(PactFootprintHolding).first()
    env["db"].add(PactFootprintHolding(
        organisation_id=h.organisation_id, pact_client_id=h.pact_client_id, pf_id=h.pf_id,
        first_served_at="2027-03-01T12:00:00Z", first_served_via="get"))
    with pytest.raises(IntegrityError):
        env["db"].commit()
    env["db"].rollback()


def test_concurrent_reads_never_duplicate_a_holding(tmp_path):
    """Two sessions record the same holding at the same moment, on a real file database
    where each has its own connection. Neither may fail and one row must result."""
    from app.services.pact_holdings import record_served
    engine = create_engine(f"sqlite:///{tmp_path / 'h.db'}",
                           connect_args={"check_same_thread": False, "timeout": 30})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as s:
        org = Organisation(name="O")
        s.add(org); s.flush()
        c = PactClient(organisation_id=org.id, client_id="pact_x", client_secret_hash="h")
        s.add(c); s.commit()
        org_id, client_pk = org.id, c.id
    pf_ids = [f"{i:08d}-0000-4000-8000-000000000000" for i in range(50)]
    gate, errors = threading.Barrier(4), []

    def read():
        try:
            with Session() as s:
                gate.wait()
                record_served(s, organisation_id=org_id, pact_client_id=client_pk,
                              pf_ids=pf_ids, via="list")
                s.commit()
        except Exception as exc:                          # pragma: no cover - the failure
            errors.append(repr(exc))
    threads = [threading.Thread(target=read) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM pact_footprint_holdings")).scalar() \
            == 50


# --- the event -------------------------------------------------------------------------------

def test_superseding_a_held_footprint_queues_one_published_event_per_holder(env):
    d0 = env["docs"][0]["id"]
    a, b, c = env["creds"], _partner(env, "B"), _partner(env, "C")
    _list(env, a)                                          # holds d0 and d1
    assert _get(env, b, d0).status_code == 200             # holds d0
    assert _get(env, c, env["docs"][1]["id"]).status_code == 200    # holds d1 only
    new = _supersede(env, d0)
    rows = _published(env)
    assert _recipients(env, rows) == sorted([a["client_id"], b["client_id"]])
    evt = json.loads(rows[0].payload)
    assert evt["type"] == "org.wbcsd.pact.ProductFootprint.PublishedEvent.3"
    assert evt["specversion"] == "1.0" and evt["data"] == {"pfIds": [new["id"]]}
    assert validate_event(evt)["valid"] is True
    assert {r.payload for r in rows} == {rows[0].payload}  # one event, the same bytes
    for r in rows:
        assert r.status == "pending" and r.request_event_id is None
        assert r.event_id == evt["id"] and r.attempt_count == 0
        assert r.abandon_after == "2027-03-04T11:59:00Z"   # acceptance + 72 h


def test_the_published_event_is_delivered_through_the_outbox(env):
    _list(env, env["creds"])
    assert _configure(env).status_code == 200
    _supersede(env, env["docs"][0]["id"])
    (row,) = _published(env)
    t = FakeTransport()
    assert _deliver(env, t)["delivered"] == 1
    tok, ev = t.calls
    assert tok["url"] == TOKEN_URL and ev["url"] == EVENTS_URL
    assert ev["body"] == row.payload.encode()
    assert ev["headers"]["Content-Type"].startswith(CLOUDEVENTS_MEDIA_TYPE)
    assert _published(env)[0].status == "delivered"


def test_a_holder_of_several_superseded_footprints_is_told_once(env):
    _list(env, env["creds"])
    _supersede(env, *(d["id"] for d in env["docs"]))
    assert len(_published(env)) == 1


def test_a_brand_new_footprint_notifies_nobody(env):
    """Section 5.8.4 sends to "relevant data recipients"; a footprint with no predecessor
    is held by no one, so the record names no one. Partners find it by listing (5.2)."""
    _list(env, env["creds"])
    r = env["client"].post("/pact/footprints/import", headers=env["hdr"],
                           params={"direction": "published"}, json=_doc())
    assert r.status_code == 200
    assert _published(env) == []


def test_a_received_footprint_superseded_notifies_nobody(env):
    _list(env, env["creds"])
    doc = _doc(precedingPfIds=[env["docs"][0]["id"]])
    assert env["client"].post("/pact/footprints/import", headers=env["hdr"],
                              params={"direction": "received"}, json=doc).status_code == 200
    assert _published(env) == []


def test_an_out_of_order_supersession_names_the_current_footprint_only(env):
    """W, naming N, arrives before N. N is then Deprecated on arrival, so the holders of
    what N replaces are pointed at W, the current one — never at a superseded footprint.
    (A longer chain, and a cycle: test_pact_published_chain.py.)"""
    d0 = env["docs"][0]["id"]
    _list(env, env["creds"])
    n = _doc(precedingPfIds=[d0])
    w = _supersede(env, n["id"])                           # nobody holds N yet: no event
    assert _published(env) == []
    r = env["client"].post("/pact/footprints/import", headers=env["hdr"],
                           params={"direction": "published"}, json=n)
    assert r.json()["deprecated_on_arrival_by"] == [w["id"]]
    (row,) = _published(env)
    assert json.loads(row.payload)["data"]["pfIds"] == [w["id"]]
    assert row.published_pf_id == w["id"] and r.json()["published_events_queued"] == 1


def test_a_received_footprint_is_never_named_and_never_supersedes_a_published_one(env):
    """W was RECEIVED from a supplier, naming the tenant's own N: supersession does not
    cross sources (pact_store._same_source), so N stays current and is what is named."""
    d0 = env["docs"][0]["id"]
    _list(env, env["creds"])
    n = _doc(precedingPfIds=[d0])
    w = _doc(precedingPfIds=[n["id"]])
    assert env["client"].post("/pact/footprints/import", headers=env["hdr"],
                              params={"direction": "received"}, json=w).status_code == 200
    r = env["client"].post("/pact/footprints/import", headers=env["hdr"],
                           params={"direction": "published"}, json=n)
    assert r.json()["deprecated_on_arrival_by"] == []
    (row,) = _published(env)
    assert json.loads(row.payload)["data"]["pfIds"] == [n["id"]]
    assert r.json()["published_events_queued"] == 1


def test_each_later_change_to_a_fetched_footprint_is_its_own_event(env):
    """A holder fetches the footprint it was told about (as 5.8.4 expects) and is told
    again when that one is superseded: two events, two CloudEvent ids, one recipient.
    Neither answers a request, so both carry a NULL request_event_id, which the
    one-answer-per-request constraint must not treat as a collision."""
    a = env["creds"]
    _list(env, a)
    n1 = _supersede(env, env["docs"][0]["id"])
    assert _get(env, a, n1["id"]).status_code == 200
    n2 = _supersede(env, n1["id"])
    rows = _published(env)
    assert [json.loads(r.payload)["data"]["pfIds"] for r in rows] == [[n1["id"]], [n2["id"]]]
    assert len({r.event_id for r in rows}) == 2
    assert _recipients(env, rows) == [a["client_id"]] * 2
    assert all(r.request_event_id is None for r in rows)


# --- who gets nothing -------------------------------------------------------------------------

def test_a_revoked_partner_gets_nothing_though_it_held_the_footprint(env):
    d0 = env["docs"][0]["id"]
    a, b = env["creds"], _partner(env, "B")
    _list(env, a)
    _list(env, b)
    assert env["client"].post(f"/pact/clients/{a['client_id']}/revoke",
                              headers=env["hdr"]).status_code == 200
    _supersede(env, d0)
    assert _recipients(env, _published(env)) == [b["client_id"]]    # the live holder still is


def test_a_partner_revoked_after_the_event_was_queued_is_sent_nothing(env):
    _list(env, env["creds"])
    assert _configure(env).status_code == 200
    _supersede(env, env["docs"][0]["id"])
    assert env["client"].post(f"/pact/clients/{env['creds']['client_id']}/revoke",
                              headers=env["hdr"]).status_code == 200
    t = FakeTransport()
    _deliver(env, t)
    assert t.calls == [] and _published(env)[0].status == "failed"


def test_a_revoked_organisation_s_published_event_is_held_until_restored(env):
    _list(env, env["creds"])
    assert _configure(env).status_code == 200
    _supersede(env, env["docs"][0]["id"])
    _revoke_org(env)
    t = FakeTransport()
    assert _deliver(env, t)["held"] == 1 and t.calls == []
    _restore_org(env)
    assert _deliver(env, FakeTransport(),
                    now=NOW + timedelta(minutes=15))["delivered"] == 1


def test_another_tenants_supersession_never_reaches_this_tenants_holders(env):
    d0 = env["docs"][0]["id"]
    _list(env, env["creds"])
    other = _second_tenant(env)
    # The other tenant publishes a footprint under the SAME pfId (pfIds are unique per
    # tenant here, not globally), then supersedes it.
    twin = _doc(id=d0)
    assert env["client"].post("/pact/footprints/import", headers=other["hdr"],
                              params={"direction": "published"}, json=twin).status_code == 200
    _supersede(env, d0, hdr=other["hdr"])
    assert _published(env) == []


def test_a_holder_with_no_events_endpoint_is_named_in_the_outbox_not_skipped(env):
    """A partner that only ever pulled may have no events endpoint. Skipping it would be a
    silent miss; it is queued, and the worker files it `undeliverable` with the reason,
    which an admin can fix and requeue."""
    _list(env, env["creds"])
    _supersede(env, env["docs"][0]["id"])
    t = FakeTransport()
    _deliver(env, t)
    (row,) = _published(env)
    assert t.calls == []
    assert row.status == "undeliverable" and row.last_error_class == "no_recipient_endpoint"


# --- lifecycle --------------------------------------------------------------------------------

def test_the_holdings_are_access_state_exported_only_to_an_administrator(env):
    _list(env, env["creds"])
    full = env["client"].get("/organisations/export", headers=env["hdr"]).json()
    assert len(full["data"]["pact_footprint_holdings"]) == 2
    partial = env["client"].get("/organisations/export",
                                headers=_member_token(env, "auditor", "read")).json()
    assert not partial["data"].get("pact_footprint_holdings")
    assert "pact_footprint_holdings" in partial["excluded"]


def test_tenant_deletion_removes_the_holdings(env):
    _list(env, env["creds"])
    r = env["client"].request(
        "DELETE", "/organisations/self", headers=env["hdr"],
        params={"confirm_org_name": "Owner", "confirm_irreversible": True})
    assert r.status_code == 200, r.text
    assert r.json()["verified_no_orphans"] is True
    env["db"].expire_all()
    assert env["db"].query(PactFootprintHolding).count() == 0
