"""What an uncitable crosswalk hop contributes, said as the figures show it.

crosswalk.py stated that a direct UNSPSC -> industry hop "takes the widest uncertainty in
the chain", and each such hop's note that it "should carry" it. No source the module
cites supports the rule (ecoinvent's Table 10.5 and the EPA supply-chain set say nothing
of a correspondence no authority publishes), and nothing implemented it: the hop adds its
own measured spread, which is zero when it resolves to one code. The text now says that,
and that the correspondence's own error is in no band.
"""
import math
import statistics

import pytest

from tests.migrated_api_util import api_on, migrated_schema


@pytest.fixture(scope="module")
def migrated_head(tmp_path_factory):
    return migrated_schema(tmp_path_factory.mktemp("crosswalk_uncitable_hop"))


@pytest.fixture
def api(migrated_head, tmp_path):
    yield from api_on(migrated_head, tmp_path)


ADMIN = {"X-Admin-Key": "uncitable-admin"}
CHAIN = [{"from_scheme": "UNSPSC", "from_code": "30111601", "to_scheme": "NAICS"},
         {"from_scheme": "NAICS", "from_code": "327310", "to_scheme": "ISIC"}]


def _register(api, frm, to, source, version, rows):
    cw = api.c.post("/crosswalks", headers=ADMIN, params={
        "from_scheme": frm, "to_scheme": to, "source": source, "table_version": version})
    assert cw.status_code == 200, cw.text
    r = api.c.post(f"/crosswalks/{cw.json()['id']}/mappings", headers=ADMIN, json=rows)
    assert r.status_code == 200, r.text


@pytest.fixture
def chain(api, monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN["X-Admin-Key"])
    _register(api, "UNSPSC", "NAICS", "vendor", "2024",
              [{"from_code": "30111601", "to_code": "327310"}])
    _register(api, "NAICS", "ISIC", "UNSD", "2017-rev4",
              [{"from_code": "327310", "to_code": "2394"},
               {"from_code": "327310", "to_code": "2395"}])
    api.load_factors([("spend", code, "USD", value, "US", 2024, "AR6", "spend_based",
                       "cradle_to_gate") for code, value in
                      (("327310", 1.0), ("2394", 1.0), ("2395", 21.0))],
                     source="USEEIO supply chain")
    hdr = api.org("Uncitable")
    r = api.c.post("/crosswalks/chain", headers=hdr, json=CHAIN)
    assert r.status_code == 200, r.text
    return r.json()


def test_an_uncitable_hop_adds_only_its_own_measured_spread(chain):
    uncitable, ambiguous = chain["hops"]
    assert (uncitable["uncitable"], ambiguous["uncitable"]) == (True, False)
    assert uncitable["candidates"] == ["327310"]
    assert uncitable["variance_contribution"] == 0.0          # one candidate: no spread
    # NAICS 327310 -> ISIC {2394, 2395} on factors 1.0 and 21.0: the sample variance of
    # their logs is (ln 21)^2 / 2 = 4.634558.
    spread = statistics.stdev([math.log(1.0), math.log(21.0)]) ** 2
    assert ambiguous["variance_contribution"] == pytest.approx(spread)
    assert round(spread, 6) == 4.634558
    # The chain is the sum of each hop's own spread; nothing is copied onto the hop.
    assert chain["total_variance"] == round(0.0 + spread, 6)
    assert chain["uncitable_hops"] == ["UNSPSC->NAICS"]


def test_the_hop_note_says_what_the_hop_contributes(chain):
    note = chain["hops"][0]["uncitable_note"]
    assert "proprietary internal mapping" in note
    assert "widest uncertainty" not in note
    assert "only the measured spread of the codes it resolves to" in note
    assert "in no band" in note


def test_the_chain_note_says_what_an_uncitable_hop_contributes(chain):
    note = chain["note"]
    assert "uncitable_hops" in note
    assert "only its own measured spread" in note


def test_the_module_states_no_rule_it_does_not_apply():
    from app.services import crosswalk, crosswalk_chain
    for doc in (crosswalk.__doc__, crosswalk_chain.chain_uncertainty.__doc__):
        assert "widest uncertainty in the chain" not in " ".join(doc.split())
    assert "flagged `uncitable`" in " ".join(crosswalk.__doc__.split())
