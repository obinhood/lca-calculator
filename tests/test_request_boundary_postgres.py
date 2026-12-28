"""The boundary's two storage rules, and the length an index allows a column's text, on
SQLite and on PostgreSQL migrated by alembic.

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
import hashlib
import json
import random

import pytest
from sqlalchemy import text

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


# --- text no wider than the index over its column ------------------------------------------
#
# One entry of a PostgreSQL index holds 2,704 bytes, every column of it together. Measured
# on PostgreSQL 16 at 6ea2eda2, each writer below answered 500 past that ('index row size
# 6024 exceeds btree version 4 maximum 2704'); SQLite stored the text.

def _drawn(n, first=0x41, last=0x5A):
    """`n` characters drawn at random: PostgreSQL compresses a repeated one, so 6,000 of
    the letter A fit the index that 6,000 of these do not."""
    draw = random.Random(n)
    return "".join(chr(draw.randint(first, last)) for _ in range(n))


def _widest(n):
    """`n` characters of 4 bytes each in UTF-8, the most one takes (CJK Extension B)."""
    return _drawn(n, 0x20000, 0x2A6DF)


# The rows of one index, by the fields of the request that fill it: (path, every parameter,
# {field: the most characters it may hold}, whose credential).
WRITERS = {
    "organisation": ("/organisations", {}, {"name": 255}, "owner"),
    "entity": ("/entities", {"accounting_category": "subsidiary"}, {"name": 255}, "owner"),
    "credit": ("/credits", {"quantity_tco2e": 1, "credit_type": "removal"},
               {"registry": 255, "serial_number": 255}, "owner"),
    "link": ("/hourly/deliverability_links", {"basis": "interconnector"},
             {"from_region": 200, "to_region": 200}, "owner"),
    "intensity": ("/reference/hourly_grid_intensity",
                  {"hour_start": "2027-01-01T00:00:00", "kg_co2e_per_kwh_average": 0.2},
                  {"grid_region": 200, "source": 200, "version": 200}, "admin"),
    "residual mix": ("/reference/residual_mix_rates",
                     {"year": 2025, "kg_co2e_per_kwh": 0.5, "publisher": "AIB"},
                     {"market": 255}, "admin"),
    "platform crosswalk": ("/crosswalks", {"from_scheme": "CPC", "to_scheme": "ISIC",
                                           "source": "UN"}, {"table_version": 200}, "admin"),
}
FIELDS = [(w, f) for w, (_, _, limits, _) in WRITERS.items() for f in limits]
STORED = {"organisation": "organisations", "entity": "reporting_entities",
          "credit": "carbon_credits", "link": "deliverability_links",
          "intensity": "hourly_grid_intensities", "residual mix": "residual_mix_rates",
          "platform crosswalk": "crosswalks"}


def _write(env, writer, **sent):
    path, rest, limits, who = WRITERS[writer]
    return env.c.post(path, headers=getattr(env, who),
                      params={**rest, **{f: f"{f} 1" for f in limits}, **sent})


def _rows(env, table, columns="COUNT(*)"):
    with env.Session() as s:
        return [tuple(r) for r in s.execute(text(f"SELECT {columns} FROM {table}"))]


def _too_long(r, field, limit, n):
    status, message, _ = refusal(r)
    return (status == 400 and message.startswith(f"{field} must be at most {limit} characters")
            and message.endswith(f", and this one is {n:,}"))


@pytest.mark.parametrize("writer,field", FIELDS, ids=[f"{w}-{f}" for w, f in FIELDS])
def test_text_too_long_for_its_index_is_a_400_and_nothing_is_stored(env, writer, field):
    limit, before = WRITERS[writer][2][field], _rows(env, STORED[writer])
    for n in (limit + 1, 6000):
        r = _write(env, writer, **{field: _drawn(n)})
        assert _too_long(r, field, limit, n), (n, r.status_code, r.text[:300])
    assert _rows(env, STORED[writer]) == before


@pytest.mark.parametrize("writer", WRITERS)
def test_every_column_of_an_index_is_stored_at_its_longest_and_widest_together(env, writer):
    limits = WRITERS[writer][2]
    # Each field its own text: a link's two regions may not be one.
    sent = {f: _widest(n)[i:] + _widest(n)[:i] for i, (f, n) in enumerate(limits.items())}
    r = _write(env, writer, **sent)
    assert r.status_code == 200, r.text[:300]
    assert tuple(sent.values()) in _rows(env, STORED[writer], ", ".join(limits))


@pytest.mark.parametrize("writer,field,typed,limit,stored", [
    ("link", "from_region", "\u0390" * 67, 200, 201),       # 3 characters in upper case
    ("intensity", "grid_region", "\u0390" * 67, 200, 201),
    ("residual mix", "market", "\u0390" * 86, 255, 258),
    ("credit", "registry", "\ufdfa" * 15, 255, 270),         # 18 characters in NFKC
    ("credit", "serial_number", "\ufdfa" * 15, 255, 270),
])
def test_the_length_that_counts_is_the_stored_one(env, writer, field, typed, limit, stored):
    """The index holds the region in upper case and the credit's key folded, and either can
    be longer than what was typed. 255 typed characters of U+FDFA, an Arabic ligature, are
    a key of 4,590: counting the typed ones would let it through to the 500."""
    r = _write(env, writer, **{field: typed})
    assert _too_long(r, field, limit, stored), r.text[:300]
    assert _write(env, writer, **{field: typed[:-2]}).status_code == 200      # one that fits


def test_characters_a_credit_is_compared_without_are_not_counted(env):
    """A zero-width space is no part of the key the index holds."""
    r = _write(env, "credit", registry="Verra" + "\u200b" * 6000)
    assert r.status_code == 200, r.text[:300]


def test_a_series_key_too_long_for_its_index_is_a_400(env):
    from tests.test_request_boundary_inputs import _upload
    assert _upload(env, "/activities/upload_csv", b"a.csv").status_code == 200
    ids = [i for (i,) in _rows(env, "activities", "id")]

    def declare(key):
        return env.c.post("/activities/series_key", headers=env.owner,
                          params={"series_key": key, "activity_ids": str(ids[0])})
    for n in (256, 6000):
        assert _too_long(declare(_drawn(n)), "series_key", 255, n)
    assert set(_rows(env, "activities", "series_key")) == {(None,)}
    assert declare(f"  {_widest(255)}  ").status_code == 200
    assert (_widest(255),) in _rows(env, "activities", "series_key")


def test_a_pact_event_id_too_long_for_its_index_is_the_hosts_400(env, monkeypatch):
    """The id is half of the key that lets a request be answered once. Nothing is accepted,
    and a resend of the longest that is accepted is still answered by the first's row."""
    from tests.request_boundary_util import pact_partner, request_created
    bearer, product = pact_partner(env, monkeypatch)

    def send(event_id):
        return env.c.post("/3/events", content=json.dumps(request_created(event_id, product)),
                          headers={**bearer, "Content-Type": "application/cloudevents+json"})
    for n in (256, 6000):
        r = send(_drawn(n))
        assert _too_long(r, "the CloudEvents id", 255, n), r.text[:300]
        assert r.json()["code"] == "BadRequest"
    assert _rows(env, "pact_outbound_events") == [(0,)]
    assert [send(_widest(255)).status_code for _ in range(2)] == [200, 200]
    assert _rows(env, "pact_outbound_events", "request_event_id") == [(_widest(255),)]


# A metering point keeps its 1,024 characters, and may take 2,660 bytes: all that is left
# of the entry of uq_hourly_load_point_hour beside its other columns, measured.
POINT_BYTES = ("metering_point must be at most 2,660 bytes in UTF-8, where a character "
               "outside ASCII takes 2 to 4")


def _point_writers(env):
    """{path: send a metering point there}, one meter, M-1, registered for the correction."""
    from tests.green_button_util import T0, URL, feed, hourly, reading, usage_point
    c, h = env.c, env.owner
    meter = c.post("/hourly/meters", headers=h, params={"metering_point": "M-1"}).json()["id"]

    def csv(p):
        body = f"hour_start,kwh,grid_region,metering_point\n2027-01-01T00:00:00,1,GB,{p}\n"
        return c.post("/hourly/loads", headers=h,
                      files={"file": ("l.csv", body.encode(), "text/csv")})

    def green_button(p):
        raw = feed(usage_point(f"UP{ord(p[0])}", [reading("01", hourly([1000] * 24, start=T0))]))
        return c.post(URL, headers=h, params={"grid_region": "GB", "metering_point": p[::-1]},
                      files={"file": ("gb.xml", raw, "application/atom+xml")})
    return {
        "register": lambda p: c.post("/hourly/meters", headers=h, params={"metering_point": p}),
        "correct": lambda p: c.post(f"/hourly/meters/{meter}/correct", headers=h,
                                    json={"metering_point": p[1:] + p[0], "reason": "typo"}),
        "csv": csv, "green button": green_button}


@pytest.mark.parametrize("path", ["register", "correct", "csv", "green button"])
def test_a_metering_point_too_wide_for_its_index_is_refused_wherever_it_is_written(env, path):
    send = _point_writers(env)[path]
    for point in (_widest(665) + "x", _widest(1024), _drawn(1024, 0x4E00, 0x9FFF)):
        r = send(point)
        assert POINT_BYTES in r.text, (r.status_code, r.text[:300])
        assert r.status_code == (200 if path == "csv" else 400)
        if path == "csv":                             # refused by the row, like any bad row
            assert (r.json()["accepted"], r.json()["rejected"]) == (0, 1)
    assert _rows(env, "hourly_loads") == [(0,)]
    assert _rows(env, "hourly_meters", "metering_point") == [("M-1",)]
    # The widest there is, and 1,024 characters of 1 byte and of 2, taken before and still.
    for point in (_widest(665), _drawn(1024), _drawn(1024, 0x400, 0x4FF)):
        r = send(point)
        assert r.status_code == 200 and r.json().get("rejected", 0) == 0, r.text[:300]


def test_a_run_over_an_activity_with_a_geo_too_long_for_its_index_completes(env):
    """An activity's geo has no index and no limit, but a run copies it into its residual
    mix statement, which has one: with a geo of 6,000 characters stored, every run of the
    organisation answered 500. The statement now holds the start of the market and the
    SHA-256 of the whole, so two markets that start alike are two statements."""
    alike = _drawn(6000)
    geos = [alike, alike[:-1] + "a", _widest(700), _widest(255), "DE"]
    rows = "".join(f"2025-06-01,electricity,,site,{i + 1}000,kWh,{g}\n"
                   for i, g in enumerate(geos))
    r = env.c.post("/activities/upload_csv", headers=env.owner, files={"file": (
        "a.csv", f"date,category,subcategory,description,quantity,unit,geo\n{rows}".encode(),
        "text/csv")})
    assert r.status_code == 200, r.text[:300]
    from app.models import ActivityRecord, EmissionFactor
    with env.Session() as s:
        f = EmissionFactor(source="T", version="1", geography="GB", year=2025, value=0.4,
                           category="electricity", subcategory="", unit="kWh", gwp_set="AR6")
        s.add(f)
        s.flush()
        s.query(ActivityRecord).update({"factor_id": f.id})
        s.commit()
    r = env.c.post("/calculate/run", headers=env.owner)
    assert r.status_code == 200, r.text[:300]
    kept = dict(_rows(env, "run_residual_mix_statements", "kwh_priced_at_grid, market_key"))
    assert set(kept) == {1000, 2000, 3000, 4000, 5000}
    assert (kept[4000], kept[5000]) == (_widest(255), "DE")          # as they are
    for kwh, geo in zip((1000, 2000, 3000), geos):
        full = geo.upper()
        digest = hashlib.sha256(full.encode()).hexdigest()
        assert kept[kwh] == f"{full[:120]}... (SHA-256 {digest})"


# Every text column an index of the migrated schema covers, and why its text fits one.
CHECKED_ABOVE = {
    "organisations.name", "reporting_entities.name", "carbon_credits.registry_key",
    "carbon_credits.serial_key", "deliverability_links.from_region",
    "deliverability_links.to_region", "hourly_grid_intensities.grid_region",
    "hourly_grid_intensities.source", "hourly_grid_intensities.version",
    "residual_mix_rates.market", "run_residual_mix_statements.market_key",
    "crosswalks.table_version", "activities.series_key", "hourly_loads.metering_point",
    "hourly_meters.metering_point", "pact_outbound_events.request_event_id"}
CHECKED_ELSEWHERE = {
    # test_hourly_certificate_races.py; lower() is the expression lower(issuer)
    "granular_certificates.issuer", "granular_certificates.lower",
    "granular_certificates.certificate_ref",
    # at most 64 characters, then upper-cased (crosswalk_tenant.MAX_CODE_LENGTH)
    "crosswalk_mappings.from_code", "crosswalk_mappings.to_code",
    "users.email"}                                      # at most 320 (POST /users)
NOT_A_CALLERS_TEXT = {
    # digests, and ids and codes this app makes or takes from a fixed list
    "activities.upload_hash", "activity_findings.finding_key", "alembic_version.version_num",
    "api_tokens.token_hash", "carbon_credits.submission_hash", "crosswalks.from_scheme",
    "crosswalks.to_scheme", "emission_factors.source", "emission_line_items.method",
    "factor_gas_masses.gas", "hourly_grid_intensities.hour_start", "hourly_loads.hour_start",
    "market_instruments.submission_hash", "organisations.api_key_hash",
    "pact_clients.client_id", "pact_outbound_events.event_id",
    "pact_outbound_events.next_attempt_at", "pact_outbound_events.status",
    "pact_tokens.token_hash", "removal_records.submission_hash",
    "run_entity_boundary.entity_key",
    # UUIDs: a footprint with any other id is a 422 (pact_host._UUID_RE)
    "emission_factors.lower", "pact_footprint_holdings.pf_id",
    "pact_outbound_events.published_pf_id", "product_footprints.lower",
    "product_footprints.pf_id"}


def test_every_indexed_text_column_is_one_whose_text_fits(postgres_engine):
    """A column indexed tomorrow answers 500 to long text until its writer is given a
    limit. This names it: give it one, and a case above, or say why its text is short."""
    with postgres_engine.connect() as c:
        indexed = {r for (r,) in c.execute(text(
            "SELECT DISTINCT t.relname || '.' || a.attname FROM pg_index x "
            "JOIN pg_class t ON t.oid = x.indrelid "
            "JOIN pg_attribute a ON a.attrelid = x.indexrelid "
            "JOIN pg_type y ON y.oid = a.atttypid "
            "WHERE t.relnamespace = 'public'::regnamespace AND y.typcategory = 'S'"))}
    assert indexed == CHECKED_ABOVE | CHECKED_ELSEWHERE | NOT_A_CALLERS_TEXT


def test_a_crosswalks_codes_and_an_email_fit_at_their_longest_and_widest(env):
    """The three that had a limit already, at it. 64 of U+0390 are 192 in upper case."""
    r = env.c.post("/crosswalks/own", headers=env.owner, json={"source": "me"}, params={
        "from_scheme": "CHART_OF_ACCOUNTS", "to_scheme": "UNSPSC",
        "table_version": _widest(200)})
    assert r.status_code == 200, r.text[:300]
    for code in (_widest(64), "\u0390" * 64):
        m = env.c.post(f"/crosswalks/own/{r.json()['id']}/mappings", headers=env.owner,
                       json=[{"from_code": code, "to_code": code}])
        assert m.status_code == 200 and m.json()["added"] == 1, m.text[:300]
    for n, status in ((316, 200), (317, 400)):
        u = env.c.post("/users", headers=env.owner,
                       json={"email": _widest(n) + "@a.b", "role": "member"})
        assert u.status_code == status, u.text[:300]
