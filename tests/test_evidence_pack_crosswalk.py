"""The evidence pack's Monte Carlo band and the declared classification-chain error.

The pack an assuror reads stated a band drawn from pedigree uncertainty alone, even for
a run whose lines declared a classification chain (crosswalk), and never said it had
left that chain's error out. On eight cement-purchase lines through ISIC 2394 -> NAICS
the pack printed +/-88%; the same run with the declared chain's variance is +/-1331%.
The word "crosswalk" did not appear anywhere in the pack.

The fix ADDS a band and changes none. `monte_carlo` stays pedigree only, key for key and
byte for byte, so it still compares with packs already delivered; the second band and
a plain-words disclosure sit beside it.
"""
import json
import pathlib

import pytest

from app.models import EmissionLineItem, Organisation
from app.services.calc import compute_co2e
from app.services.crosswalk import add_mappings, register
from app.services.evidence_pack import build_evidence_pack
from app.services.uncertainty import propagate
from tests.test_crosswalk_propagation import (
    _activity, _ambiguous_chain, _org, _spend_factor,
)

ITER = 2000
S8 = "8_data_quality_and_uncertainty"
XW_BAND = "monte_carlo_with_crosswalk"
# The six keys section 8 has always copied out of propagate(), in their served order.
PEDIGREE_KEYS = ("interval", "correlation", "correlation_bounds", "coverage",
                 "sensitivity", "reproducibility")
COUNT_KEYS = ("lines_with_declared_chain", "lines_with_quantified_chain",
              "lines_with_chain_quantified_at_zero", "lines_declared_but_unquantifiable",
              "lines_without_a_declared_chain", "share_of_line_co2e_pct")


def _run(db, chained=8, plain=0, chain=None):
    org = _org(db)
    if chained and chain is None:
        chain = _ambiguous_chain(db, spread=(1.0, 11.0, 21.0))
    base = _spend_factor(db, "base", 2.0)
    for i in range(chained):
        _activity(db, org, base, chain=chain, quantity=1000.0 + i)
    for i in range(plain):
        _activity(db, org, base, quantity=500.0 + i)
    return compute_co2e(db, org.id)


def _s8(db, run, iterations=ITER):
    return build_evidence_pack(db, run, uncertainty_iterations=iterations)["sections"][S8]


# --- the band and the disclosure --------------------------------------------------

def test_the_pack_carries_the_crosswalk_band_and_the_disclosure(db):
    run = _run(db, chained=8)
    s8 = _s8(db, run, iterations=5000)
    on = propagate(db, run.id, iterations=5000, include_crosswalk=True)

    band = s8[XW_BAND]
    assert band["interval"] == on["interval"]
    assert band["correlation_bounds"] == on["correlation_bounds"]
    # Measured, not asserted: the declared chain dominates, as a9075fb found.
    w0 = s8["monte_carlo"]["interval"]["relative_half_width_pct"]
    w1 = band["interval"]["relative_half_width_pct"]
    assert w1 > 5 * w0, (w0, w1)

    xw = s8["crosswalk"]
    assert xw["status"] == "quantified"
    for key in COUNT_KEYS:
        assert xw["chain_coverage"][key] == on["crosswalk"][key], key
    assert xw["chain_coverage"]["lines_with_quantified_chain"] == 8
    st = xw["statement"]
    assert "Two Monte Carlo bands" in st
    assert "pedigree uncertainty only" in st and "leaves out" in st
    assert f"±{w1}% with the declared chains, against ±{w0}% without" in st
    assert xw["bands"]["monte_carlo"]["include_crosswalk"] is False
    assert "NOT included" in xw["bands"]["monte_carlo"]["includes"]
    assert "NOT included" in xw["bands"]["pedigree.approx_ci95_low/high"]["includes"]


def test_lines_without_a_chain_are_reported_as_unquantified_by_co2e_share(db):
    """Five lines declare the chain, three do not. The three are named, with their
    share of the CO2e, so the band that includes crosswalk error is not read as
    covering them."""
    run = _run(db, chained=5, plain=3)
    s8 = _s8(db, run)
    assert XW_BAND in s8
    cov = s8["crosswalk"]["chain_coverage"]
    assert cov["lines_with_quantified_chain"] == 5
    assert cov["lines_without_a_declared_chain"] == 3

    gross = undeclared = 0.0
    for li in db.query(EmissionLineItem).filter(EmissionLineItem.run_id == run.id,
                                                EmissionLineItem.method == "location"):
        gross += abs(li.co2e)
        if json.loads(li.details).get("crosswalk") is None:
            undeclared += abs(li.co2e)
    share = cov["share_of_line_co2e_pct"]
    assert share["no_declared_chain"] == round(100.0 * undeclared / gross, 2)
    assert share["quantified_chain"] == round(100.0 * (gross - undeclared) / gross, 2)
    assert (f"3 line(s) ({share['no_declared_chain']}% of line CO2e) declare no chain"
            in s8["crosswalk"]["statement"])
    assert "unquantified, not absent" in s8["crosswalk"]["statement"]


# --- the band that must not move ---------------------------------------------------

def test_the_pedigree_band_is_unchanged_key_for_key(db):
    """POSITIVE CONTROL: green before the fix and after. The run declares a chain that
    WOULD move the band, so equality here means the pedigree band was left alone."""
    run = _run(db, chained=5, plain=3)
    mc = _s8(db, run)["monte_carlo"]
    off = propagate(db, run.id, iterations=ITER)
    on = propagate(db, run.id, iterations=ITER, include_crosswalk=True)
    assert tuple(mc) == PEDIGREE_KEYS
    assert json.dumps(mc) == json.dumps({k: off[k] for k in PEDIGREE_KEYS})
    assert mc["interval"] != on["interval"]


# --- no chains, or none that adds anything ------------------------------------------

def test_a_run_with_no_declared_chain_says_so_and_adds_no_second_band(db):
    run = _run(db, chained=0, plain=6)
    s8 = _s8(db, run)
    assert XW_BAND not in s8
    xw = s8["crosswalk"]
    assert xw["status"] == "none_declared"
    assert XW_BAND not in xw["bands"]
    assert "One Monte Carlo band is given" in xw["statement"]
    assert "No line in this run declares a classification chain" in xw["statement"]
    assert "unquantified, not absent" in xw["statement"]
    assert xw["chain_coverage"]["lines_without_a_declared_chain"] == 6
    assert xw["chain_coverage"]["share_of_line_co2e_pct"]["no_declared_chain"] == 100.0


def test_a_chain_that_cannot_be_quantified_adds_no_band_and_says_why(db):
    chain = [{"from_scheme": "ISIC", "from_code": "nope", "to_scheme": "NAICS"}]
    run = _run(db, chained=4, chain=chain)
    s8 = _s8(db, run)
    assert XW_BAND not in s8
    xw = s8["crosswalk"]
    assert xw["status"] == "declared_no_measured_variance"
    assert xw["chain_coverage"]["lines_declared_but_unquantifiable"] == 4
    assert "could not be quantified" in xw["statement"]
    assert "unknown, not zero" in xw["statement"]


def test_a_one_to_one_chain_is_measured_at_zero_not_unquantifiable(db):
    """Every hop one-to-one: the chain WAS measured, at exactly zero. Counting it as
    unquantifiable told the reader its error was unknown."""
    cid = register(db, from_scheme="CPA", to_scheme="CPC", source="Eurostat",
                   table_version="2.1")["id"]
    add_mappings(db, cid, [{"from_code": "A01", "to_code": "only"}])
    _spend_factor(db, "only", 3.0)
    chain = [{"from_scheme": "CPA", "from_code": "A01", "to_scheme": "CPC"}]
    run = _run(db, chained=5, chain=chain)

    xw = propagate(db, run.id, iterations=ITER, include_crosswalk=True)["crosswalk"]
    assert xw["lines_with_chain_quantified_at_zero"] == 5
    assert xw["lines_declared_but_unquantifiable"] == 0

    s8 = _s8(db, run)
    assert XW_BAND not in s8
    assert s8["crosswalk"]["status"] == "declared_no_measured_variance"
    assert "exactly zero variance" in s8["crosswalk"]["statement"]
    assert "could not be quantified" not in s8["crosswalk"]["statement"]


def test_a_run_whose_lines_could_not_be_counted_is_not_read_as_declaring_none(db):
    """Unknown is never a no: an empty run says nothing about chains either way."""
    s8 = _s8(db, compute_co2e(db, _org(db).id))
    assert s8["crosswalk"]["status"] == "not_determined"
    assert s8["crosswalk"]["chain_coverage"] is None
    assert "No line in this run declares" not in s8["crosswalk"]["statement"]
    assert XW_BAND not in s8


# --- reproducibility ----------------------------------------------------------------

def test_the_crosswalk_band_is_deterministic_inside_the_stamp(db):
    run = _run(db, chained=5, plain=3)
    a = build_evidence_pack(db, run, uncertainty_iterations=ITER)
    b = build_evidence_pack(db, run, uncertainty_iterations=ITER)
    assert a["sections"][S8][XW_BAND] == b["sections"][S8][XW_BAND]
    assert a["pack"]["content_hash"] == b["pack"]["content_hash"]


@pytest.fixture
def api():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from fastapi.testclient import TestClient
    from app.database import Base
    from app import main as main_mod

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(bind=engine)

    def override_get_db():
        s = TestingSession()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override_get_db
    client = TestClient(main_mod.app)
    hdr = {"X-API-Key": client.post("/organisations",
                                    params={"name": "Cement"}).json()["api_key"]}
    seed = TestingSession()
    org = seed.query(Organisation).filter(Organisation.name == "Cement").one()
    chain = _ambiguous_chain(seed, spread=(1.0, 11.0, 21.0))
    base = _spend_factor(seed, "base", 2.0)
    chained = [_activity(seed, org, base, quantity=1000.0 + i).id for i in range(5)]
    for i in range(3):
        _activity(seed, org, base, quantity=500.0 + i)
    seed.close()
    # Declared through the endpoint the preparer uses, on five of the eight lines.
    r = client.post("/activities/crosswalk_chain", headers=hdr, json=chain,
                    params={"activity_ids": ",".join(map(str, chained))})
    assert r.status_code == 200 and r.json()["activities_updated"] == 5, r.text
    run_id = client.post("/calculate/run", headers=hdr).json()["run"]["id"]
    yield client, hdr, run_id
    main_mod.app.dependency_overrides.clear()


def test_each_band_records_how_to_reproduce_it_flag_included(api):
    """Both bands re-drawn from what the pack records match it bit for bit — which is
    only possible because the crosswalk flag, part of the seed, is recorded for each."""
    client, hdr, run_id = api
    s8 = client.get("/assurance/evidence_pack", headers=hdr,
                    params={"run_id": run_id, "uncertainty_iterations": ITER}
                    ).json()["sections"][S8]
    bands = s8["crosswalk"]["bands"]
    ped = bands["monte_carlo"]["reproduce_with"]
    xwb = bands[XW_BAND]["reproduce_with"]
    rep = s8[XW_BAND]["reproducibility"]

    assert ped["include_crosswalk"] is False
    assert xwb["include_crosswalk"] is True and rep["include_crosswalk"] is True
    assert ped["seed"] == s8["monte_carlo"]["reproducibility"]["seed"]
    assert ped["input_fingerprint"] == s8["monte_carlo"]["reproducibility"]["input_fingerprint"]
    assert xwb["input_fingerprint"] == rep["input_fingerprint"] != ped["input_fingerprint"]
    assert xwb["seed"] == rep["seed"] and rep["iterations"] == ITER
    assert s8["crosswalk"]["chain_coverage"]["lines_with_quantified_chain"] == 5

    for name, rw in (("monte_carlo", ped), (XW_BAND, xwb)):
        assert rw["endpoint"] == f"GET /runs/{run_id}/uncertainty"
        body = client.get(f"/runs/{run_id}/uncertainty", headers=hdr, params={
            k: rw[k] for k in ("method", "correlation", "confidence", "iterations",
                               "include_crosswalk")}).json()
        assert body["interval"] == s8[name]["interval"], name
        assert body["reproducibility"]["seed"] == rw["seed"], name
        assert body["reproducibility"]["input_fingerprint"] == rw["input_fingerprint"], name


# --- renderers --------------------------------------------------------------------

def test_the_pack_has_no_partial_renderer_that_could_drop_a_band():
    """The pack is served as JSON only. A PDF/CSV export or a required-data checklist
    would render a SUBSET of it, and the subset would have to carry both bands and the
    disclosure. Registering one must come with that, so this pins that none exists."""
    from app.reports.export import BUILDERS
    assert "evidence_pack" not in BUILDERS
    src = pathlib.Path("frontend/src/frameworks.ts").read_text()
    entry = src[src.index('key: "evidence_pack"'):]
    entry = entry[:entry.index("params:")]
    assert "exportable: false" in entry and "hasChecklist: false" in entry
