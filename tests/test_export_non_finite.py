"""A tenant export carries a stored figure that is no finite number as null, and says so.

A PACT footprint or factor imported before such figures were refused can hold infinity
(pact-numbers-07): a double column holds it, and JSON has no number for it (RFC 8259).
The footprint routes now show it as null with a warning, but GET /organisations/export
encoded every row of the tenant at once and answered 500: the tenant's whole portability
answer was lost to one figure. Each such figure is now exported as null, a note names the
table, the row and the column with what it held, and every other value is exported as
stored. The control is the same tenant before the figures are set to infinity.
"""
import math
import sqlite3
from contextlib import closing

from tests.test_demo_seed import _org, _sql, migrated_db, shared  # noqa: F401  (fixtures)
from tests.test_pact_host import _doc


def _write(path, query, *args):
    with closing(sqlite3.connect(path)) as c:
        c.execute(query, args)
        c.commit()


def _held_footprint_and_factor(client, hdr):
    """A received footprint (42.0 and 40.5 kgCO2e per 10 kg) and the factor minted from
    it, 42.0 / 10 = 4.2 per kg."""
    imported = client.post("/pact/footprints/import", headers=hdr, json=_doc())
    assert imported.status_code == 200, imported.text
    fid = imported.json()["id"]
    made = client.post(f"/pact/footprints/{fid}/materialise", headers=hdr)
    assert made.status_code == 200, made.text
    assert made.json()["factor"]["value"] == 4.2
    return fid, made.json()["factor"]["id"]


def _notes_naming_non_finite(body) -> list:
    return [n for n in body["notes"] if "no finite number" in n]


def test_an_export_holding_infinity_answers_with_it_null_and_named(shared):
    client, path = shared
    _, hdr = _org(client, "Buyer")
    fid, factor_id = _held_footprint_and_factor(client, hdr)
    before = client.get("/organisations/export", headers=hdr)
    assert before.status_code == 200, before.text[:300]
    assert _notes_naming_non_finite(before.json()) == []            # the control
    # What an import before the refusal stored (sqlite3 binds float('inf') as infinity).
    _write(path, "UPDATE product_footprints SET kg_co2e_per_unit_excl_biogenic = ?, "
                 "primary_data_share = ? WHERE id = ?", math.inf, -math.inf, fid)
    _write(path, "UPDATE emission_factors SET value = ? WHERE id = ?", math.inf, factor_id)
    assert _sql(path, "SELECT value FROM emission_factors WHERE id = ?",
                factor_id) == [(math.inf,)]

    after = client.get("/organisations/export", headers=hdr)
    assert after.status_code == 200, after.text[:300]
    body = after.json()
    (fp,) = [r for r in body["data"]["product_footprints"] if r["id"] == fid]
    assert fp["kg_co2e_per_unit_excl_biogenic"] is None
    assert fp["primary_data_share"] is None
    assert fp["kg_co2e_per_unit_incl_biogenic"] == 4.05            # 40.5 / 10, as stored
    (ef,) = [r for r in body["data"]["own_emission_factors"] if r["id"] == factor_id]
    assert ef["value"] is None
    # Everything else is exported as it was before the figures changed.
    (fp_before,) = [r for r in before.json()["data"]["product_footprints"] if r["id"] == fid]
    changed = {k for k in fp if fp[k] != fp_before[k]}
    assert changed == {"kg_co2e_per_unit_excl_biogenic", "primary_data_share"}, changed
    notes = _notes_naming_non_finite(body)
    assert len(notes) == 1, body["notes"]
    for named in (f"product_footprints id {fid}: kg_co2e_per_unit_excl_biogenic (inf), "
                  f"primary_data_share (-inf)",
                  f"own_emission_factors id {factor_id}: value (inf)"):
        assert named in notes[0], notes[0]
