"""Two FIRST PUTs of one partner's recipient endpoint: the one that loses the INSERT replaces
the row the winner inserted, as any later PUT does. Never a 500.

`configure_recipient` looked for the endpoint and, finding none, INSERTed one. Two first PUTs
that both looked before either inserted both INSERTed, and `uq_pact_recipient_client` refused
the second, which escaped as a 500. It failed closed (no mixed row was stored), but an admin
was told the server broke. Now that INSERT runs under a savepoint; refused because the
winner's row is there, it is rolled back and the PUT replaces that row: every field written,
`config_version` bumped in SQL, so the two PUTs are versions 1 and 2 and never share one, and
the configuration stored is the last one written, whole.

Both run on a SQLite FILE behind the engine the app builds (`database._make_engine`), where
each session has its own connection, through the API.
"""
import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app import main as main_mod
from app.database import Base, _make_engine
from app.services.secret_box import KEY_ENV_VAR, decrypt
from tests.pact_outbound_util import EVENTS_URL, KEY, TOKEN_URL

B_EVENTS = "https://other.example/3/events"
B_TOKEN = "https://other.example/auth/token"
A_BODY = {"events_url": EVENTS_URL, "token_url": TOKEN_URL,
          "recipient_client_id": "a-at-partner", "recipient_client_secret": "a-secret"}
B_BODY = {"events_url": B_EVENTS, "token_url": B_TOKEN,
          "recipient_client_id": "b-at-other", "recipient_client_secret": "b-secret"}
INSERT = "INSERT INTO PACT_RECIPIENT_ENDPOINTS"
LOOK = "FROM PACT_RECIPIENT_ENDPOINTS"
# Where a PUT that has looked starts to write: `database.savepoint` opens the transaction
# with BEGIN IMMEDIATE on SQLite, taking the write lock before the INSERT, so a PUT can
# only be overtaken before that. A connection already in a transaction goes straight on.
STARTS_WRITING = ("BEGIN IMMEDIATE", "SAVEPOINT", INSERT)


def _past_its_look():
    """A `before_cursor_execute` test: True once per connection, at the statement where a
    PUT that has looked for the endpoint starts to write."""
    looked, fired = set(), set()

    def test(conn, statement):
        sql, key = statement.lstrip().upper(), id(conn.connection.dbapi_connection)
        if sql.startswith("SELECT") and LOOK in sql:
            looked.add(key)
        elif key in looked and key not in fired and sql.startswith(STARTS_WRITING):
            fired.add(key)
            return True
        return False
    return test


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_ENV_VAR, KEY)
    engine = _make_engine(f"sqlite:///{tmp_path / 'app.db'}",
                          connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()
    main_mod.app.dependency_overrides[main_mod.get_db] = override
    client = TestClient(main_mod.app, raise_server_exceptions=False)
    hdr = {"X-API-Key": client.post("/organisations",
                                    params={"name": "Owner"}).json()["api_key"]}
    cid = client.post("/pact/clients", headers=hdr,
                      json={"partner_name": "Partner"}).json()["client_id"]
    try:
        yield {"client": client, "hdr": hdr, "cid": cid, "engine": engine}
    finally:
        main_mod.app.dependency_overrides.clear()
        engine.dispose()


def _put(api, body, client=None):
    return (client or api["client"]).put(f"/pact/clients/{api['cid']}/recipient",
                                          headers=api["hdr"], json=body)


def _stored(api):
    """Every endpoint row, with its secret decrypted."""
    with api["engine"].connect() as c:
        rows = c.execute(text(
            "SELECT config_version, events_url, token_url, recipient_client_id, "
            "client_secret_ciphertext FROM pact_recipient_endpoints")).all()
    return [(v, e, t, r, decrypt(s)) for v, e, t, r, s in rows]


def _shown(response):
    j = response.json()
    return j.get("config_version"), j.get("events_url"), j.get("recipient_client_id")


def test_the_put_that_loses_the_insert_replaces_the_winners_row(api):
    """PUT B runs whole between PUT A's look (no endpoint yet) and A's INSERT."""
    inner, at_write = [], _past_its_look()

    def b_inserts_first(conn, cursor, statement, params, context, many):
        if at_write(conn, statement) and not inner:
            inner.append("B is running")                 # B's own INSERT must not recurse
            inner[0] = _put(api, B_BODY)
    event.listen(api["engine"], "before_cursor_execute", b_inserts_first)
    try:
        a = _put(api, A_BODY)
    finally:
        event.remove(api["engine"], "before_cursor_execute", b_inserts_first)
    (b,) = inner
    assert b.status_code == 200, b.text
    assert a.status_code == 200, f"HTTP {a.status_code} {a.text[:120]}"
    assert _shown(b) == (1, B_EVENTS, "b-at-other")
    assert _shown(a) == (2, EVENTS_URL, "a-at-partner")
    assert a.json()["created_at"] == b.json()["created_at"]      # B's row, replaced
    assert _stored(api) == [(2, EVENTS_URL, TOKEN_URL, "a-at-partner", "a-secret")]
    got = api["client"].get(f"/pact/clients/{api['cid']}/recipient", headers=api["hdr"])
    assert _shown(got) == (2, EVENTS_URL, "a-at-partner")


def test_two_first_puts_in_flight_at_once_are_versions_1_and_2(api):
    """Two threads, each past its look and about to write before either writes. The loser
    waits on the winner's write lock, its INSERT is refused once the winner commits, and it
    becomes the replacement: no 500, no shared version, and what is stored is the later one
    whole."""
    at_insert = threading.Barrier(2, timeout=30)
    seen, lock, at_write = [], threading.Lock(), _past_its_look()

    def both_looked(conn, cursor, statement, params, context, many):
        with lock:
            starts = at_write(conn, statement)
            if starts:
                seen.append(1)
            first_two = starts and len(seen) <= 2
        if first_two:
            at_insert.wait()
    out = {}

    def put(name, body):
        out[name] = _put(api, body, client=TestClient(main_mod.app,
                                                      raise_server_exceptions=False))
    event.listen(api["engine"], "before_cursor_execute", both_looked)
    try:
        threads = [threading.Thread(target=put, args=(n, b))
                   for n, b in (("A", A_BODY), ("B", B_BODY))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
    finally:
        event.remove(api["engine"], "before_cursor_execute", both_looked)
    assert len(seen) == 2, "both PUTs looked, and reached their write"
    assert [out[n].status_code for n in "AB"] == [200, 200], \
        [(out[n].status_code, out[n].text[:120]) for n in "AB"]
    shown = sorted(_shown(out[n]) for n in "AB")
    assert [v for v, _, _ in shown] == [1, 2], shown
    later = shown[1]
    body = A_BODY if later[1] == EVENTS_URL else B_BODY
    assert _stored(api) == [(2, body["events_url"], body["token_url"],
                             body["recipient_client_id"], body["recipient_client_secret"])]


def test_an_insert_refused_for_another_reason_is_raised_not_taken_for_the_race(api):
    """Only the other PUT's row makes a refused INSERT this race. Refused for anything else
    (here a foreign key: no such client), the refusal is raised as it is."""
    from app.services.pact_outbound import _insert_first
    s = sessionmaker(bind=api["engine"])()
    try:
        org = s.execute(text("SELECT id FROM organisations")).scalar_one()
        values = {"events_url": EVENTS_URL, "token_url": TOKEN_URL,
                  "recipient_client_id": "a-at-partner", "client_secret_ciphertext": "x",
                  "updated_at": "2027-01-01T00:00:00Z"}
        with pytest.raises(IntegrityError, match="FOREIGN KEY"):
            _insert_first(s, org, 10_000, values)
    finally:
        s.close()
    assert _stored(api) == []
