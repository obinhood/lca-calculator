"""Every quantity /3 serves is a decimal string (pact-numbers-09).

PACT v3.0.3 section 4.3.1: "Non-integer numbers in the data model MUST be represented as
decimal strings", and pact.py's first rule says so of this product. Yet a published
footprint imported with JSON-number quantities was accepted with a warning and served to
partners as numbers, 1e-07 among them. Now a NEW published import carrying one is refused,
naming each field, while a received one is still accepted with the warning (the cause the
controls vary is the direction, nothing else). A footprint ALREADY stored with numbers is
served with each one written out as the exact decimal string of the stored number, with
no float noise and no exponent: on GET /3/footprints, GET /3/footprints/{id} and in the
RequestFulfilledEvent that answers a partner's request.
"""
import base64
import json
import re
import sqlite3
from contextlib import closing

import pytest
from cryptography.fernet import Fernet

from app.services.secret_box import KEY_ENV_VAR
from tests.test_demo_seed import _org, _sql, migrated_db, shared  # noqa: F401  (fixtures)
from tests.test_pact_host import _doc

DECIMAL = re.compile(r"-?[0-9]+(\.[0-9]+)?([eE][-+]?[0-9]+)?")

# What a footprint stored before the refusal holds (the import's canonical JSON of the
# parsed numbers), and the exact decimal string each must be served as.
STORED_NUMBERS = {
    "declaredUnitAmount": (10, "10"),
    "pcfExcludingBiogenicUptake": (1.1, "1.1"),
    "pcfIncludingBiogenicUptake": (1e-07, "0.0000001"),
    "primaryDataShare": (12.5, "12.5"),
    "fossilGhgEmissions": (4.75, "4.75"),
    "exemptedEmissionsPercent": (0.5, "0.5"),
    "productMassPerDeclaredUnit": (1.2345678901234567, "1.2345678901234567"),
    "landAreaOccupation": (1e22, "10000000000000000000000"),
    "biogenicCarbonContent": (-0.25, "-0.25"),
}
STORED_DQI = {"technologicalDQR": (2, "2"), "temporalDQR": (2.5, "2.5")}

NUMBER_FIELDS = ["declaredUnitAmount", "pcfExcludingBiogenicUptake",
                 "pcfIncludingBiogenicUptake", "primaryDataShare"]


def _numbers_doc():
    """A document whose quantities are JSON numbers: 10, 1.1, 1e-07, 12.5, and dqi 2."""
    d = _doc(pcf={"declaredUnitAmount": 10, "pcfExcludingBiogenicUptake": 1.1,
                  "pcfIncludingBiogenicUptake": 1e-07, "primaryDataShare": 12.5})
    d["pcf"]["dqi"]["technologicalDQR"] = 2
    return d


def _publisher(client, monkeypatch):
    """A tenant with one published footprint and a partner whose events endpoint is set."""
    monkeypatch.setenv(KEY_ENV_VAR, Fernet.generate_key().decode())
    _, hdr = _org(client, "Publisher")
    doc = _doc()
    r = client.post("/pact/footprints/import", headers=hdr,
                    params={"direction": "published"}, json=doc)
    assert r.status_code == 200, r.text
    creds = client.post("/pact/clients", headers=hdr, json={"partner_name": "P"}).json()
    put = client.put(f"/pact/clients/{creds['client_id']}/recipient", headers=hdr, json={
        "events_url": "https://partner.example/3/events",
        "token_url": "https://partner.example/auth/token",
        "recipient_client_id": "us", "recipient_client_secret": "s3cret"})
    assert put.status_code == 200, put.text
    basic = base64.b64encode(f"{creds['client_id']}:{creds['client_secret']}".encode())
    tok = client.post("/auth/token", headers={"Authorization": f"Basic {basic.decode()}"},
                      data={"grant_type": "client_credentials"})
    assert tok.status_code == 200, tok.text
    return doc, r.json()["id"], {"Authorization": f"Bearer {tok.json()['access_token']}"}


def _store_numbers(path, row_id, doc):
    """Rewrite the stored document as an import before the refusal stored one."""
    held = json.loads(_sql(path, "SELECT document FROM product_footprints WHERE id = ?",
                           row_id)[0][0])
    for name, (number, _) in STORED_NUMBERS.items():
        held["pcf"][name] = number
    for name, (number, _) in STORED_DQI.items():
        held["pcf"]["dqi"][name] = number
    text = json.dumps(held, sort_keys=True, separators=(",", ":"))
    assert '"pcfIncludingBiogenicUptake":1e-07' in text          # what was stored
    with closing(sqlite3.connect(path)) as c:
        c.execute("UPDATE product_footprints SET document = ? WHERE id = ?", (text, row_id))
        c.commit()


def _assert_strings(pf):
    for name, (_, text) in STORED_NUMBERS.items():
        assert pf["pcf"][name] == text, (name, pf["pcf"][name])
    for name, (_, text) in STORED_DQI.items():
        assert pf["pcf"]["dqi"][name] == text, (name, pf["pcf"]["dqi"][name])
    assert pf["pcf"]["dqi"]["geographicalDQR"] == "1.5"            # a string, untouched
    for value in list(pf["pcf"].values()) + list(pf["pcf"]["dqi"].values()):
        assert not isinstance(value, (int, float)) or isinstance(value, bool), value
        if isinstance(value, str) and DECIMAL.fullmatch(value):
            assert "e" not in value.lower(), value                   # never an exponent


def test_a_footprint_stored_with_json_numbers_is_served_as_decimal_strings(shared,
                                                                         monkeypatch):
    client, path = shared
    doc, row_id, bearer = _publisher(client, monkeypatch)
    _store_numbers(path, row_id, doc)
    one = client.get(f"/3/footprints/{doc['id']}", headers=bearer)
    assert one.status_code == 200, one.text
    assert b"e-07" not in one.content and b"1e+22" not in one.content
    _assert_strings(one.json()["data"])
    listed = client.get("/3/footprints", headers=bearer)
    assert listed.status_code == 200, listed.text
    (pf,) = [p for p in listed.json()["data"] if p["id"] == doc["id"]]
    _assert_strings(pf)


def test_the_answer_to_a_partner_request_carries_decimal_strings(shared, monkeypatch):
    client, path = shared
    doc, row_id, bearer = _publisher(client, monkeypatch)
    _store_numbers(path, row_id, doc)
    ev = {"type": "org.wbcsd.pact.ProductFootprint.RequestCreatedEvent.3",
          "specversion": "1.0", "id": "req-1", "source": "//partner.example/3/events",
          "time": "2027-02-01T10:00:00Z", "data": {"productId": doc["productIds"]}}
    r = client.post("/3/events", content=json.dumps(ev), headers={
        **bearer, "Content-Type": "application/cloudevents+json; charset=UTF-8"})
    assert r.status_code == 200, r.text
    (payload,) = _sql(path, "SELECT payload FROM pact_outbound_events")[0]
    assert "e-07" not in payload
    (pf,) = json.loads(payload)["data"]["pfs"]
    _assert_strings(pf)


def test_a_published_import_carrying_json_numbers_is_refused_naming_each(shared):
    client, path = shared
    _, hdr = _org(client, "Publisher")
    doc = _numbers_doc()
    r = client.post("/pact/footprints/import", headers=hdr,
                    params={"direction": "published"}, json=doc)
    assert r.status_code == 422, r.text
    named = {e["field"] for e in r.json()["errors"]}
    assert {f"pcf.{f}" for f in NUMBER_FIELDS} | {"pcf.dqi.technologicalDQR"} <= named
    assert all("decimal STRING" in e["message"] for e in r.json()["errors"]), r.json()
    assert _sql(path, "SELECT COUNT(*) FROM product_footprints")[0][0] == 0


def test_the_same_document_received_is_accepted_with_a_warning_for_each(shared):
    client, path = shared
    _, hdr = _org(client, "Buyer")
    r = client.post("/pact/footprints/import", headers=hdr,
                    params={"direction": "received"}, json=_numbers_doc())
    assert r.status_code == 200 and r.json()["stored"] is True, r.text
    warned = {w["field"] for w in r.json()["warnings"]}
    assert {f"pcf.{f}" for f in NUMBER_FIELDS} | {"pcf.dqi.technologicalDQR"} <= warned
    assert _sql(path, "SELECT COUNT(*) FROM product_footprints")[0][0] == 1


@pytest.mark.parametrize("direction,valid", [("published", False), ("received", True),
                                             (None, True)])
def test_the_validator_answers_as_the_import_would_in_each_direction(shared, direction,
                                                                    valid):
    """/pact/validate is the pre-flight for publishing one's own footprint: told the
    direction, it agrees with the import; told none, it answers for a received one."""
    client, _ = shared
    _, hdr = _org(client, "Publisher")
    params = {"direction": direction} if direction else {}
    r = client.post("/pact/validate", headers=hdr, params=params, json=_numbers_doc())
    assert r.status_code == 200, r.text
    assert r.json()["valid"] is valid, r.json()
    listed = r.json()["warnings" if valid else "errors"]
    assert "pcf.pcfIncludingBiogenicUptake" in {x["field"] for x in listed}


def test_the_validator_refuses_a_direction_the_import_refuses(shared):
    client, _ = shared
    _, hdr = _org(client, "Publisher")
    r = client.post("/pact/validate", headers=hdr, params={"direction": "sideways"},
                    json=_doc())
    imported = client.post("/pact/footprints/import", headers=hdr,
                           params={"direction": "sideways"}, json=_doc())
    assert (r.status_code, imported.status_code) == (422, 422), (r.text, imported.text)
