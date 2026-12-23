"""A quantity, or the per-unit figure derived from it, that a double cannot hold is refused
before anything is stored (pact-numbers-07).

`parse_decimal` is float() of a matched string, and parse_document's guard against
non-finite numbers covered JSON numbers only. So '1e309', '-2e308', '1e308' over a
declaredUnitAmount of '0.5', and '3' over '1e-308' each passed validation and were stored
as infinity: the import answered 500 AFTER its commit, and from then on the tenant's
footprint list, the footprint, materialise and GET /factors all answered 500. A JSON
INTEGER beyond a double was the same mistake one step earlier: float() of it raised, and
/pact/validate and the import answered 500. Now each is refused with 422 naming the field,
and the tenant's lists keep working.

A footprint stored as infinity BEFORE this, which a database may already hold, is listed
with that figure null and a warning saying why, and is refused materialisation rather
than minting a factor of infinity. Materialisation reads the figure from the footprint's
document (services/pact_figures), so what is refused is the document such an import
stored, its per-unit figure infinite as a double, whatever the listed column holds.
"""
import json
import math
import sqlite3
from contextlib import closing

import pytest

from tests.test_demo_seed import _org, _sql, migrated_db, shared  # noqa: F401  (fixtures)
from tests.test_pact_host import _doc

EXCL, INCL, AMOUNT = ("pcfExcludingBiogenicUptake", "pcfIncludingBiogenicUptake",
                      "declaredUnitAmount")

# (id, pcf overrides, the fields an error must name)
REFUSED = [
    ("1e309", {EXCL: "1e309"}, {f"pcf.{EXCL}"}),
    ("-2e308", {EXCL: "-2e308"}, {f"pcf.{EXCL}"}),
    ("1.8e308", {INCL: "1.8e308"}, {f"pcf.{INCL}"}),
    # 1e308 / 0.5 = 2e308, over the largest double (about 1.797e308); 40.5 / 0.5 = 81.
    ("1e308-over-0.5", {EXCL: "1e308", AMOUNT: "0.5"}, {f"pcf.{EXCL}"}),
    # 3 / 1e-308 = 3e308 and 40.5 / 1e-308 = 4.05e309: both per-unit figures overflow.
    ("3-over-1e-308", {EXCL: "3", AMOUNT: "1e-308"}, {f"pcf.{EXCL}", f"pcf.{INCL}"}),
]

# (id, pcf overrides, the per-unit figure stored and materialised: excl / amount)
ACCEPTED = [
    ("1e300", {EXCL: "1e300", AMOUNT: "1"}, 1e300),                # 1e300 / 1
    ("9e307", {EXCL: "9e307", AMOUNT: "1"}, 9e307),                # 9e307 / 1
    ("largest-double", {EXCL: "1.7976931348623157e308", AMOUNT: "1"},
     1.7976931348623157e308),
    ("1e307-over-0.5", {EXCL: "1e307", AMOUNT: "0.5"}, 2e307),    # 1e307 / 0.5
]


def _pact_factors(path, org_id) -> list:
    return _sql(path, "SELECT value FROM emission_factors WHERE source = 'PACT' AND "
                      "organisation_id = ?", org_id)


def _lists_work(client, hdr):
    for url in ("/pact/footprints", "/factors"):
        r = client.get(url, headers=hdr)
        assert r.status_code == 200, (url, r.status_code, r.text[:300])


@pytest.mark.parametrize("pcf,fields", [c[1:] for c in REFUSED], ids=[c[0] for c in REFUSED])
def test_a_quantity_a_double_cannot_hold_is_refused_and_nothing_is_stored(shared, pcf,
                                                                          fields):
    client, path = shared
    _, hdr = _org(client, "Buyer")
    doc = _doc(pcf=pcf)
    verdict = client.post("/pact/validate", headers=hdr, json=doc)
    assert verdict.status_code == 200, verdict.text
    assert verdict.json()["valid"] is False, verdict.json()
    assert fields <= {e["field"] for e in verdict.json()["errors"]}, verdict.json()
    imported = client.post("/pact/footprints/import", headers=hdr, json=doc)
    assert imported.status_code == 422, imported.text
    assert _sql(path, "SELECT COUNT(*) FROM product_footprints")[0][0] == 0
    _lists_work(client, hdr)


def test_a_json_integer_beyond_a_double_is_refused_not_a_500(shared):
    client, path = shared
    _, hdr = _org(client, "Buyer")
    raw = json.dumps(_doc()).replace(f'"{EXCL}": "42.0"', f'"{EXCL}": 1{"0" * 400}')
    assert f'"{EXCL}": 1{"0" * 400}' in raw                 # the substitution applied
    h = {**hdr, "Content-Type": "application/json"}
    verdict = client.post("/pact/validate", headers=h, content=raw)
    assert verdict.status_code == 200, verdict.text[:300]
    assert f"pcf.{EXCL}" in {e["field"] for e in verdict.json()["errors"]}
    imported = client.post("/pact/footprints/import", headers=h, content=raw)
    assert imported.status_code == 422, imported.text[:300]
    assert _sql(path, "SELECT COUNT(*) FROM product_footprints")[0][0] == 0
    _lists_work(client, hdr)


@pytest.mark.parametrize("pcf,per_unit", [c[1:] for c in ACCEPTED],
                         ids=[c[0] for c in ACCEPTED])
def test_a_large_finite_quantity_is_stored_listed_and_materialised(shared, pcf, per_unit):
    client, path = shared
    org_id, hdr = _org(client, "Buyer")
    imported = client.post("/pact/footprints/import", headers=hdr, json=_doc(pcf=pcf))
    assert imported.status_code == 200, imported.text
    assert imported.json()["kg_co2e_per_unit"] == per_unit
    made = client.post(f"/pact/footprints/{imported.json()['id']}/materialise", headers=hdr)
    assert made.status_code == 200, made.text
    assert made.json()["factor"]["value"] == per_unit
    assert _pact_factors(path, org_id) == [(per_unit,)]
    _lists_work(client, hdr)


def _write(path, query, *args):
    with closing(sqlite3.connect(path)) as c:
        c.execute(query, args)
        c.commit()


def _held_at_infinity(client, path, hdr):
    """A footprint stored before the refusal: imported conforming, then given the figure
    such an import stored (sqlite3 binds float('inf') as SQLite's infinity)."""
    imported = client.post("/pact/footprints/import", headers=hdr, json=_doc())
    assert imported.status_code == 200, imported.text
    fid = imported.json()["id"]
    _write(path, "UPDATE product_footprints SET kg_co2e_per_unit_excl_biogenic = ? "
                 "WHERE id = ?", math.inf, fid)
    assert _sql(path, "SELECT kg_co2e_per_unit_excl_biogenic FROM product_footprints "
                      "WHERE id = ?", fid) == [(math.inf,)]
    return fid


def test_a_footprint_already_held_at_infinity_is_listed_with_the_figure_null(shared):
    client, path = shared
    _, hdr = _org(client, "Buyer")
    fid = _held_at_infinity(client, path, hdr)
    listed = client.get("/pact/footprints", headers=hdr)
    assert listed.status_code == 200, listed.text[:300]
    one = client.get(f"/pact/footprints/{fid}", headers=hdr)
    assert one.status_code == 200, one.text[:300]
    for view in (listed.json()["data"][0], one.json()):
        assert view["kg_co2e_per_unit_excl_biogenic"] is None
        assert view["kg_co2e_per_unit_incl_biogenic"] == 4.05        # 40.5 / 10, kept
        warned = [w for w in view["validation_warnings"]
                  if w["field"] == "kg_co2e_per_unit_excl_biogenic"]
        assert len(warned) == 1 and "null" in warned[0]["message"], view


def _stored_before_the_refusal(client, path, hdr, pcf):
    """A footprint as an import before the refusal stored it: the document verbatim, with
    a figure a double cannot hold, and its per-unit figure stored as infinity."""
    fid = _held_at_infinity(client, path, hdr)
    _write(path, "UPDATE product_footprints SET document = ? WHERE id = ?",
           json.dumps(_doc(pcf=pcf)), fid)
    return fid


# The factor is made from pcfExcludingBiogenicUptake over declaredUnitAmount: the cases
# whose excluding figure a double cannot hold. pcfIncludingBiogenicUptake is not read.
HELD_AT_INFINITY = [c for c in REFUSED if f"pcf.{EXCL}" in c[2]]


@pytest.mark.parametrize("pcf", [c[1] for c in HELD_AT_INFINITY],
                         ids=[c[0] for c in HELD_AT_INFINITY])
def test_a_footprint_already_held_at_infinity_is_not_materialised(shared, pcf):
    client, path = shared
    org_id, hdr = _org(client, "Buyer")
    fid = _stored_before_the_refusal(client, path, hdr, pcf)
    preview = client.get(f"/pact/footprints/{fid}/materialisation", headers=hdr)
    assert preview.status_code == 200, preview.text[:300]
    assert preview.json()["can_materialise"] is False
    assert any("finite" in p for p in preview.json()["problems"]), preview.json()
    made = client.post(f"/pact/footprints/{fid}/materialise", headers=hdr)
    assert made.status_code == 422, made.text[:300]
    assert _pact_factors(path, org_id) == []
    _lists_work(client, hdr)


def test_the_materialise_answer_is_read_before_its_commit(shared, monkeypatch):
    """Nothing after the commit can fail and leave a factor stored behind a 500. The answer
    was read back from the database AFTER the commit: when that read failed (a connection
    lost then), the factor was stored and the caller told 500."""
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import Session

    from app.models import EmissionFactor
    client, path = shared
    org_id, hdr = _org(client, "Buyer")
    imported = client.post("/pact/footprints/import", headers=hdr, json=_doc())
    assert imported.status_code == 200, imported.text
    real = Session.refresh

    def refresh(self, instance, *args, **kwargs):
        if isinstance(instance, EmissionFactor):
            raise OperationalError("SELECT emission_factors", {}, Exception("lost"))
        return real(self, instance, *args, **kwargs)
    monkeypatch.setattr(Session, "refresh", refresh)
    made = client.post(f"/pact/footprints/{imported.json()['id']}/materialise", headers=hdr)
    assert made.status_code == 200, made.text[:300]
    assert made.json()["factor"]["value"] == 4.2                     # 42.0 / 10
    assert _pact_factors(path, org_id) == [(4.2,)]
