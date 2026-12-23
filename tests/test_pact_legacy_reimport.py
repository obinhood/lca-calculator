"""Re-importing a published footprint held from before the JSON-number refusal is still
the retry the import documents.

A NEW published import carrying a JSON-number quantity is refused (pact-numbers-09): the
footprint would be served to partners as it is stored. But validate() ran before the
import looked for the document among those already held, so a footprint published BEFORE
that refusal, re-imported byte-identical, was refused 422 too. That re-import is the
documented remedy for a 503 ("Re-importing the identical document retries it": the
post-commit pass, supersession both ways and the look for partners to notify), and it was
idempotent before. It is again: nothing new is published (the held row is what /3 serves,
each number written as its decimal string), so the refusal of publishing does not apply.
Every other refusal still does, and a new document, or one held as RECEIVED and now sent
to be published, is still refused. Each control varies one cause: the id, or the
direction the row is held in.
"""
import json
import sqlite3
from contextlib import closing

from tests.test_demo_seed import _org, _sql, migrated_db, shared  # noqa: F401  (fixtures)
from tests.test_pact_host import _doc

FIELD = "pcf.pcfExcludingBiogenicUptake"


def _numbers(**over) -> bytes:
    """A document whose pcfExcludingBiogenicUptake is the JSON number 42.0, not "42.0"."""
    d = _doc(**over)
    d["pcf"]["pcfExcludingBiogenicUptake"] = 42.0
    raw = json.dumps(d).encode()
    assert b'"pcfExcludingBiogenicUptake": 42.0' in raw
    return raw


def _write(path, query, *args):
    with closing(sqlite3.connect(path)) as c:
        c.execute(query, args)
        c.commit()


def _held_published(client, path, hdr, raw) -> int:
    """A footprint published before the refusal: imported (received, which accepts the
    number with a warning), then held as published, as such an import stored it."""
    first = _import(client, hdr, raw)
    assert first.status_code == 200 and first.json()["stored"], first.text
    _write(path, "UPDATE product_footprints SET direction = 'published' WHERE id = ?",
           first.json()["id"])
    return first.json()["id"]


def _rows(path, pf_id) -> list:
    return _sql(path, "SELECT id, direction, status FROM product_footprints WHERE pf_id = ?",
                pf_id)


def _import(client, hdr, raw, **params):
    return client.post("/pact/footprints/import", params=params, content=raw,
                       headers={**hdr, "Content-Type": "application/json"})


def _publish(client, hdr, raw):
    return _import(client, hdr, raw, direction="published")


def test_an_identical_reimport_of_a_legacy_published_footprint_is_idempotent(shared):
    client, path = shared
    _, hdr = _org(client, "Publisher")
    raw = _numbers()
    row_id = _held_published(client, path, hdr, raw)
    pf_id = json.loads(raw)["id"]
    again = _publish(client, hdr, raw)
    assert again.status_code == 200, again.text
    body = again.json()
    assert body["idempotent"] is True and body["stored"] is False, body
    assert body["id"] == row_id and body["errors"] == []
    # The refusal is not hidden: the field is named, and the answer says why it stands.
    named = [w for w in body["warnings"] if w["field"] == FIELD]
    assert len(named) == 1 and "already held" in named[0]["message"], body["warnings"]
    assert _rows(path, pf_id) == [(row_id, "published", "Active")]


def test_the_reimport_retries_the_supersession_a_failed_pass_left_undone(shared):
    """The remedy itself. P2, published before the refusal, names P1 in precedingPfIds,
    and P1 is still Active: the state a post-commit pass that never completed leaves.
    The identical re-import of P2 runs the pass again, and P1 is deprecated."""
    client, path = shared
    _, hdr = _org(client, "Publisher")
    p1 = _doc()
    made = client.post("/pact/footprints/import", headers=hdr,
                       params={"direction": "published"}, json=p1)
    assert made.status_code == 200, made.text
    raw = _numbers(precedingPfIds=[p1["id"]])
    _held_published(client, path, hdr, raw)
    assert _rows(path, p1["id"])[0][2] == "Active"
    again = _publish(client, hdr, raw)
    assert again.status_code == 200 and again.json()["idempotent"] is True, again.text
    assert again.json()["deprecated_superseded"] == [p1["id"]], again.json()
    assert _rows(path, p1["id"])[0][2] == "Deprecated"


def test_a_new_published_footprint_with_a_json_number_is_still_refused(shared):
    """Control: the same content under a NEW id publishes something new."""
    client, path = shared
    _, hdr = _org(client, "Publisher")
    _held_published(client, path, hdr, _numbers())
    raw = _numbers()                                    # _doc mints a fresh id
    refused = _publish(client, hdr, raw)
    assert refused.status_code == 422, refused.text
    assert FIELD in [e["field"] for e in refused.json()["errors"]]
    assert _rows(path, json.loads(raw)["id"]) == []


def test_a_footprint_held_as_received_is_not_published_by_an_identical_reimport(shared):
    """Control: held as RECEIVED, nothing was ever published; sending it to be published
    is a new act, and the refusal applies. The held row is unchanged."""
    client, path = shared
    _, hdr = _org(client, "Publisher")
    raw = _numbers()
    first = _import(client, hdr, raw)
    assert first.status_code == 200, first.text
    refused = _publish(client, hdr, raw)
    assert refused.status_code == 422, refused.text
    assert FIELD in [e["field"] for e in refused.json()["errors"]]
    assert _rows(path, json.loads(raw)["id"]) == [(first.json()["id"], "received",
                                                  "Active")]


def test_the_same_id_with_other_content_is_refused_as_a_new_publication(shared):
    """Control: the id held, the content not. Not the held document, so the refusal of
    publishing applies, as the validator's (422), naming the field."""
    client, path = shared
    _, hdr = _org(client, "Publisher")
    raw = _numbers()
    row_id = _held_published(client, path, hdr, raw)
    other = raw.replace(b'"pcfExcludingBiogenicUptake": 42.0',
                        b'"pcfExcludingBiogenicUptake": 43.0')
    assert other != raw
    refused = _publish(client, hdr, other)
    assert refused.status_code == 422, refused.text
    assert FIELD in [e["field"] for e in refused.json()["errors"]]
    assert _rows(path, json.loads(raw)["id"]) == [(row_id, "published", "Active")]


def test_a_held_published_footprint_failing_another_rule_is_still_refused(shared):
    """Only the refusal a new publication earns is lifted. A legacy row whose document
    also breaks a rule of its own (companyName a number, stored before types were
    checked) re-imported byte-identical is refused for that rule, naming it."""
    client, path = shared
    _, hdr = _org(client, "Publisher")
    raw = _numbers()
    row_id = _held_published(client, path, hdr, raw)
    doc = json.loads(raw)
    doc["companyName"] = 42
    _write(path, "UPDATE product_footprints SET document = ? WHERE id = ?",
           json.dumps(doc, sort_keys=True, separators=(",", ":")), row_id)
    refused = _publish(client, hdr, json.dumps(doc).encode())
    assert refused.status_code == 422, refused.text
    assert "companyName" in [e["field"] for e in refused.json()["errors"]]
