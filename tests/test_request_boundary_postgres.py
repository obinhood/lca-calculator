"""The boundary's two storage rules, on SQLite and on PostgreSQL migrated by alembic.

Measured before, on PostgreSQL 16: NUL answered 500 'A string literal cannot contain NUL
(0x00) characters' from POST /reporting_periods label, GET /factors q, POST /users name
and the selectors of POST /activities/crosswalk_chain; a year or a day count of 2**31
answered 500 'integer out of range' from the int4 column it was written to; an offset
of 2**63 answered 500 'bigint out of range'; and a PACT client id holding NUL answered
POST /auth/token with 500, from HTTP Basic or the form alike. SQLite stored the NUL and
took 2**31. Each is now the answer it is on both: a 422 naming the input, the edge of each
range still taken, and a credential that names no client the 401 any unknown one gets.
"""
import base64
import json

import pytest

from app.database import Base, _make_engine
from tests.postgres_util import BACKENDS
from tests.request_boundary_util import INT4, INT8, api, refusal

STORE = "which the database cannot store"


@pytest.fixture(params=BACKENDS)
def env(request, tmp_path, monkeypatch):
    if request.param == "postgresql":
        engine = request.getfixturevalue("postgres_engine")
    else:
        engine = _make_engine(f"sqlite:///{tmp_path / 'boundary.db'}",
                              connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
    with api(engine, monkeypatch) as e:
        yield e
    engine.dispose()


PERIOD = {"start_date": "2025-01-01", "end_date": "2025-12-31"}
HOPS = json.dumps([{"from_scheme": "CHART_OF_ACCOUNTS", "from_code": "6100",
                    "to_scheme": "UNSPSC"}]).encode()


def _nul_cases(env, text):
    """(label, request) with `text` where each route stores or matches it."""
    c, h = env.c, env.owner
    j = {**h, "Content-Type": "application/json"}
    return [
        ("label", lambda: c.post("/reporting_periods", headers=h,
                                 params={"label": text, **PERIOD})),
        ("q", lambda: c.get("/factors", headers=h, params={"q": text})),
        ("name", lambda: c.post("/users", headers=j, content=json.dumps(
            {"email": f"u{len(text)}@acme.test", "role": "member", "name": text}).encode())),
        ("category", lambda: c.post("/activities/crosswalk_chain", headers=j,
                                    params={"category": text}, content=HOPS)),
    ]


def test_nul_is_refused_before_the_database_reads_it(env):
    failures = []
    for name, ask in _nul_cases(env, "A\x00B"):
        r = ask()
        status, message, fields = refusal(r)
        if not (status == 422 and fields == [name] and STORE in message):
            failures.append(f"{name}: {status} {message[:150]}")
    assert failures == [], "\n".join(failures)
    # The control: the same requests without the NUL are taken.
    for name, ask in _nul_cases(env, "AB"):
        r = ask()
        assert r.status_code < 300 or (name == "category" and r.status_code == 400
                                       and "no activit" in r.text), (name, r.text[:200])


@pytest.mark.parametrize("path,params,name", [
    ("/credits", {"registry": "Verra", "quantity_tco2e": 1, "credit_type": "removal",
                  "serial_number": "V-1"}, "vintage_year"),
    ("/nature/targets", {"realm": "freshwater", "name": "W", "baseline_value": 100,
                         "baseline_unit": "m3", "target_value": 50, "target_year": 2030},
     "baseline_year"),
    ("/organisations/retention", {}, "retention_days"),
])
def test_a_year_or_a_day_count_past_int4_is_refused_before_it_is_written(env, path, params,
                                                                        name):
    r = env.c.post(path, headers=env.owner, params={**params, name: INT4[1] + 1})
    status, message, fields = refusal(r)
    assert (status, fields) == (422, [name]) and str(INT4[1]) in message, r.text[:300]
    # The control: the edge of the column is written, or refused for something else.
    edge = env.c.post(path, headers=env.owner, params={**params, name: INT4[1]})
    status, _, fields = refusal(edge)
    assert status != 500 and not (status == 422 and name in fields), edge.text[:300]


def test_an_offset_past_bigint_is_refused_and_the_widest_is_a_page(env):
    r = env.c.get("/runs", headers=env.owner, params={"offset": INT8[1] + 1})
    assert (refusal(r)[0], refusal(r)[2]) == (422, ["offset"]), r.text[:300]
    page = env.c.get("/runs", headers=env.owner, params={"offset": INT8[1]})
    assert page.status_code == 200 and page.json()["runs"] == [], page.text[:300]


def test_an_id_the_route_resolves_as_missing_is_the_missing_404(env):
    """The ids services.tenant_ids resolves are not range-refused: past the column, on
    either backend, they are the id that exists nowhere, word for word."""
    said = [env.c.post("/calculate/run", headers=env.owner,
                       params={"reporting_period_id": v}) for v in (10 ** 9, INT4[1] + 1,
                                                                    INT8[1] + 1)]
    assert {(r.status_code, r.json()["detail"]) for r in said} == {
        (404, "reporting period not found for this organisation")}, [r.text for r in said]


def _basic(cid, secret):
    return {"Authorization": "Basic " + base64.b64encode(f"{cid}:{secret}".encode()).decode()}


def test_a_client_id_the_database_cannot_store_is_an_unknown_client(env):
    """A credential failure is 401, whatever the credential holds: a client id with NUL
    names no client, and is refused as one that does not exist, before the query."""
    creds = env.c.post("/pact/clients", headers=env.owner,
                       json={"partner_name": "Partner"}).json()
    grant = {"grant_type": "client_credentials"}
    unknown = env.c.post("/auth/token", headers=_basic("nobody", "s"), data=grant)
    assert unknown.status_code == 401, unknown.text
    for r in (env.c.post("/auth/token", headers=_basic("a\x00b", "s"), data=grant),
              env.c.post("/auth/token", data={**grant, "client_id": "a\x00b",
                                               "client_secret": "s"})):
        assert r.status_code == 401 and r.json() == unknown.json(), r.text[:300]
    # The control: the client's own credential is a token.
    ok = env.c.post("/auth/token", headers=_basic(creds["client_id"], creds["client_secret"]),
                    data=grant)
    assert ok.status_code == 200 and ok.json()["access_token"], ok.text[:300]


def _route_rules(env, text, meter, client):
    """(label, request) with `text` in each field whose route refuses every control
    character itself, in words that say what the field may hold."""
    c, h = env.c, env.owner
    url = {"events_url": "https://p.example/3/events", "token_url": "https://p.example/auth/token",
           "recipient_client_id": "us", "recipient_client_secret": "s"}
    return [
        ("POST /hourly/meters metering_point", lambda: c.post(
            "/hourly/meters", headers=h, params={"metering_point": f"a{text}b"})),
        ("correct metering_point", lambda: c.post(f"/hourly/meters/{meter}/correct", headers=h,
                                                  json={"reason": "r", "metering_point": f"a{text}b"})),
        ("correct reason", lambda: c.post(f"/hourly/meters/{meter}/correct", headers=h,
                                          json={"reason": f"a{text}b", "label": "y"})),
        ("withdraw reason", lambda: c.post(f"/hourly/meters/{meter}/withdraw", headers=h,
                                           json={"reason": f"a{text}b"})),
        ("events_url", lambda: c.put(f"/pact/clients/{client}/recipient", headers=h, json={
            **url, "events_url": f"https://a{text}b.example/3/events"})),
        ("token_url", lambda: c.put(f"/pact/clients/{client}/recipient", headers=h, json={
            **url, "token_url": f"https://a{text}b.example/auth/token"})),
    ]


def test_a_field_whose_route_refuses_control_characters_keeps_its_own_answer_for_nul(env):
    """Measured at c9f4f5c: the boundary answered NUL in these fields with its own 422,
    where each route had answered with its own 400 saying what the field may hold (a
    metering point or a reason with no control characters, a URL in printable ASCII), and
    still does for U+0001. NUL is one of those control characters: the route's answer,
    word for word, on both backends, so no statement is reached with it."""
    meter = env.c.post("/hourly/meters", headers=env.owner,
                       params={"metering_point": "M-1"}).json()["id"]
    client = env.c.post("/pact/clients", headers=env.owner,
                        json={"partner_name": "P"}).json()["client_id"]
    soh = [(label, ask()) for label, ask in _route_rules(env, "\x01", meter, client)]
    nul = [(label, ask()) for label, ask in _route_rules(env, "\x00", meter, client)]
    assert [(label, r.status_code) for label, r in soh] == [(label, 400) for label, _ in soh]
    differ = [f"{label}: {r.status_code} {r.text[:150]}" for (label, r), (_, ref) in zip(nul, soh)
              if (r.status_code, r.json()) != (ref.status_code, ref.json())]
    assert differ == [], "\n".join(differ)


@pytest.mark.parametrize("field,body", [
    ("metering_point", {"reason": "r", "metering_point": "a\ud800b"}),
    ("reason", {"reason": "a\ud800b", "label": "y"}),
])
def test_a_surrogate_where_the_route_refuses_only_control_characters_is_still_refused(
        env, field, body):
    """Measured before on SQLite: a lone surrogate passed the correction's rule, which
    refuses control characters only, and answered 500. The boundary still refuses it."""
    meter = env.c.post("/hourly/meters", headers=env.owner,
                       params={"metering_point": "M-1"}).json()["id"]
    r = env.c.post(f"/hourly/meters/{meter}/correct", content=json.dumps(body).encode("ascii"),
                   headers={**env.owner, "Content-Type": "application/json"})
    status, message, fields = refusal(r)
    assert (status, fields) == (422, [field]) and "U+D800" in message, r.text[:300]


def test_nul_in_a_pact_event_is_refused_with_the_hosts_400(env, monkeypatch):
    """Measured before, on PostgreSQL: POST /3/events with NUL in the event's id answered
    500 'A string literal cannot contain NUL (0x00) characters'."""
    from tests.request_boundary_util import pact_partner, request_created
    bearer, product = pact_partner(env, monkeypatch)
    h = {**bearer, "Content-Type": "application/cloudevents+json"}
    r = env.c.post("/3/events", headers=h, content=json.dumps(request_created("a\x00b", product)))
    status, message, _ = refusal(r)
    assert status == 400 and message.startswith("id: ") and STORE in message, r.text[:300]
    ok = env.c.post("/3/events", headers=h, content=json.dumps(request_created("Run/1", product)))
    assert ok.status_code == 200, ok.text[:300]


def test_nul_in_an_uploads_file_name_is_refused_before_it_is_stored(env):
    """Measured before, on PostgreSQL: 500 ValueError, the name stored as source_file."""
    from tests.test_request_boundary_inputs import _upload
    r = _upload(env, "/activities/upload_csv", b"a\x00b.csv")
    status, message, fields = refusal(r)
    assert (status, fields) == (422, ["file.filename"]) and STORE in message, r.text[:300]
    ok = _upload(env, "/activities/upload_csv", b"ok.csv")
    assert ok.status_code == 200 and ok.json()["records_ingested"] == 7, ok.text[:300]
