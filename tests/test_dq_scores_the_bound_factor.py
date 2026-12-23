"""A line's pedigree score describes the factor actually bound to it.

The technological indicator is read from the activity's mapping_basis, which says how the
RESOLVER's factor matched. Two paths scored a bound factor on a basis that described
something else: an override kept the basis of the suggestion the reviewer rejected, and an
approved vintage-fallback match carried a basis the table did not know, so it fell to the
human-decision default (2), better than the same match inside the vintage (5).

Driven through the real app on the migrated schema; expected sigmas are derived by hand
from the published pedigree factors.
"""
import math

import pytest

from tests.migrated_api_util import api_on, migrated_schema


@pytest.fixture(scope="module")
def migrated_head(tmp_path_factory):
    return migrated_schema(tmp_path_factory.mktemp("dq_bound_factor"))


@pytest.fixture
def api(migrated_head, tmp_path):
    yield from api_on(migrated_head, tmp_path)


ROW_FR = "2025-01-15,electricity,,Paris office,1000,kWh,FR\n"
# The non-technological cells every FR line below shares with its factor: reliability 3
# (average data, 1.10), completeness 2 (no per-gas breakdown, 1.02), temporal 1 (2025 on
# a 2024 factor), basic uncertainty 1.05 (no transport category).
_COMMON = math.log(1.10) ** 2 + math.log(1.02) ** 2 + math.log(1.05) ** 2
# technological 1/2/5 multiply by 1.00/1.05/2.00; geographical 1 (same) or 4 (1.05).
TECH_UF = {1: 1.00, 2: 1.05, 3: 1.20, 4: 1.50, 5: 2.00}
GEO_UF = {1: 1.00, 4: 1.05}


def _sigma(tech, geo):
    return round(0.5 * math.sqrt(_COMMON + math.log(TECH_UF[tech]) ** 2
                                 + math.log(GEO_UF[geo]) ** 2), 4)


def test_the_hand_derivations_are_what_the_tests_say():
    # Same geography: 0.0544 exact, 0.0597 by a person, 0.3508 on a category-only basis.
    assert (_sigma(1, 1), _sigma(2, 1), _sigma(5, 1), _sigma(2, 4)) == \
        (0.0544, 0.0597, 0.3508, 0.0645)


def _grid(geography, value):
    return ("electricity", "", "kWh", value, geography, 2024, "AR6", "average_data",
            "generation")


def _frozen_dq(api, hdr):
    (line,) = api.lines(hdr, api.run(hdr))
    return line["detail"]["factor_id"], line["detail"]["data_quality"]


def _override(api, hdr, activity_id, factor_id):
    r = api.c.post(f"/mappings/{activity_id}/override", headers=hdr,
                   params={"factor_id": factor_id})
    assert r.status_code == 200, r.text


def _journal(api, hdr, activity_id):
    r = api.c.get("/mappings/audit", headers=hdr, params={"activity_id": activity_id})
    assert r.status_code == 200, r.text
    return r.json()["events"]


# --- UNC-02: an override is scored on the factor the reviewer chose ---------------------

def test_an_override_does_not_score_the_basis_of_the_rejected_suggestion(api):
    api.load_factors([_grid("GB", 0.2)])
    hdr = api.org("Override")
    api.upload(hdr, ROW_FR)
    (queued,) = api.c.get("/mappings/review", headers=hdr).json()["activities"]
    assert (queued["mapping_basis"], queued["suggested_factor"]["geography"]) == \
        ("category_only", "GB")
    api.load_factors([_grid("FR", 0.05)], version="2")
    fr = api.factor_id("FR")
    _override(api, hdr, queued["activity_id"], fr)

    factor_id, dq = _frozen_dq(api, hdr)
    assert factor_id == fr
    assert dq["indicators"]["geographical"] == 1
    assert dq["indicators"]["technological"] == 2       # a person verified the match
    assert dq["sigma_log"] == _sigma(2, 1)               # 0.0597, not 0.3508
    assert dq["rating"] == "high"
    # The journal records the override as what it was: the reviewer rejected a
    # category-only suggestion, which is not how the factor bound matched.
    assert _journal(api, hdr, queued["activity_id"])[-1]["basis"] == \
        "rejected:category_only"


def test_an_override_away_from_an_exact_binding_does_not_keep_exact(api):
    """The flattering direction: the stale basis said exact (technological 1)."""
    api.load_factors([_grid("GB", 0.2), _grid("FR", 0.05)])
    hdr = api.org("OverrideExact")
    api.upload(hdr, ROW_FR)
    (activity_id,) = api.activity_ids(hdr)
    assert _frozen_dq(api, hdr)[1]["indicators"]["technological"] == 1   # auto, exact
    gb = api.factor_id("GB")
    _override(api, hdr, activity_id, gb)

    factor_id, dq = _frozen_dq(api, hdr)
    assert factor_id == gb
    assert (dq["indicators"]["technological"], dq["indicators"]["geographical"]) == (2, 4)
    assert dq["sigma_log"] == _sigma(2, 4)               # 0.0645


def test_an_override_to_the_suggestion_itself_scores_as_approving_it(api):
    """CONTROL: binding the very factor the basis describes keeps the basis, so choosing
    'override' over 'approve' cannot buy a better score for the same match."""
    api.load_factors([_grid("GB", 0.2)])
    scores = {}
    for how in ("approve", "override"):
        hdr = api.org(f"Same{how}")
        api.upload(hdr, ROW_FR)
        (queued,) = api.c.get("/mappings/review", headers=hdr).json()["activities"]
        if how == "approve":
            r = api.c.post(f"/mappings/{queued['activity_id']}/approve", headers=hdr)
            assert r.status_code == 200, r.text
        else:
            _override(api, hdr, queued["activity_id"], queued["suggested_factor"]["id"])
        scores[how] = _frozen_dq(api, hdr)[1]
    assert scores["override"]["indicators"] == scores["approve"]["indicators"]
    assert scores["override"]["indicators"]["technological"] == 5
    assert scores["override"]["sigma_log"] == _sigma(5, 4)


FR_HEAT = ("heat", "", "kWh", 0.05, "FR", 2024, "AR6", "average_data", "combustion")
FR_RENEWABLE = ("electricity", "renewable", "kWh", 0.03, "FR", 2024, "AR6", "average_data",
                "generation")


@pytest.mark.parametrize("catalogue,basis,cells", [
    # A GB factor for an FR row: category only (technological 5), geographical 4.
    ([_grid("GB", 0.2)], "category_only", (5, 4)),
    # An FR factor of another subcategory: category and geography (technological 4).
    ([FR_RENEWABLE], "category_geo", (4, 1)),
])
def test_an_override_back_to_the_suggestion_scores_as_approving_it(api, catalogue, basis,
                                                                    cells):
    """The detour: override to another factor, then back to the suggestion. The line ends
    on the factor approving would have bound, so it scores as approving it, whatever the
    route. The category_geo case keeps a missing basis from passing as 'poor' (5)."""
    api.load_factors(catalogue + [FR_HEAT])
    heat = api.factor_id("FR", "heat")
    scores = {}
    for how in ("approve", "detour"):
        hdr = api.org(f"Back{how}{basis}")
        api.upload(hdr, ROW_FR)
        (queued,) = api.c.get("/mappings/review", headers=hdr).json()["activities"]
        aid, suggested = queued["activity_id"], queued["suggested_factor"]["id"]
        assert queued["mapping_basis"] == basis
        if how == "approve":
            r = api.c.post(f"/mappings/{aid}/approve", headers=hdr)
            assert r.status_code == 200, r.text
        else:
            _override(api, hdr, aid, heat)
            _override(api, hdr, aid, suggested)
        scores[how] = _frozen_dq(api, hdr)
    tech, geo = cells
    for factor_id, dq in scores.values():
        assert (dq["indicators"]["technological"], dq["indicators"]["geographical"]) == \
            cells
        assert dq["sigma_log"] == _sigma(tech, geo)
    assert scores["detour"] == scores["approve"]
    # The override away kept the suggestion's basis only as the record of what was
    # rejected; the override back restored it.
    assert [e["basis"] for e in _journal(api, hdr, aid)][-2:] == [f"rejected:{basis}", basis]


def test_a_second_override_away_scores_as_the_human_decision_it_is(api):
    """Away from the suggestion twice: the suggestion's basis describes the second factor
    no more than the first, so it stays only the record of the rejection, and the FR
    grid factor finally bound scores as a person's choice (technological 2, same
    geography: 0.0597), not on the GB suggestion's category-only basis (5: 0.3508)."""
    api.load_factors([_grid("GB", 0.2), FR_HEAT])
    hdr = api.org("TwiceAway")
    api.upload(hdr, ROW_FR)
    (queued,) = api.c.get("/mappings/review", headers=hdr).json()["activities"]
    assert queued["mapping_basis"] == "category_only"
    api.load_factors([_grid("FR", 0.05)], version="2")
    fr = api.factor_id("FR")
    _override(api, hdr, queued["activity_id"], api.factor_id("FR", "heat"))
    _override(api, hdr, queued["activity_id"], fr)
    factor_id, dq = _frozen_dq(api, hdr)
    assert factor_id == fr
    assert (dq["indicators"]["technological"], dq["indicators"]["geographical"]) == (2, 1)
    assert dq["sigma_log"] == _sigma(2, 1)
    assert [e["basis"] for e in _journal(api, hdr, queued["activity_id"])][-2:] == \
        ["rejected:category_only"] * 2


def test_a_withdrawn_footprints_basis_describes_no_factor():
    """The release clears the suggestion with the binding, so through the API a released
    line has nothing its basis could describe. Should any line carry that basis beside a
    suggestion, an override still keeps none of it: it says why the line was queued."""
    from app.models import ActivityRecord
    from app.services.mapping_decision import override_basis
    from app.services.pact_withdrawal import WITHDRAWN_BASIS
    for status in ("needs_review", "overridden"):
        a = ActivityRecord(mapping_basis=WITHDRAWN_BASIS, mapping_status=status,
                           suggested_factor_id=5, factor_id=5)
        assert (override_basis(a, 5), override_basis(a, 6)) == (None, None)


def test_an_override_to_the_factor_already_bound_changes_no_score(api):
    """The same request twice must score the same. An overridden line's basis describes
    the factor it is on (a PACT binding writes 'exact' with status overridden), so
    re-choosing that factor keeps it, as re-choosing an auto-bound one does."""
    api.load_factors([_grid("FR", 0.05)])
    hdr = api.org("SameFactor")
    api.upload(hdr, ROW_FR)
    (activity_id,) = api.activity_ids(hdr)
    first = _frozen_dq(api, hdr)[1]
    assert (first["indicators"]["technological"], first["sigma_log"]) == (1, _sigma(1, 1))
    for _ in range(2):                                   # auto -> overridden -> overridden
        _override(api, hdr, activity_id, api.factor_id("FR"))
        assert _frozen_dq(api, hdr)[1]["indicators"] == first["indicators"]


# --- UNC-03: a vintage-fallback match scores as the match it is -------------------------

def _approved_run(api, name, category, gwp_set):
    hdr = api.org(name)
    api.upload(hdr, f"2025-01-15,{category},district,Lyon site,1000,kWh,FR\n")
    (queued,) = api.c.get("/mappings/review", headers=hdr).json()["activities"]
    r = api.c.post(f"/mappings/{queued['activity_id']}/approve", headers=hdr)
    assert r.status_code == 200, r.text
    (line,) = api.lines(hdr, api.run(hdr, gwp_set=gwp_set))
    s = api.c.get("/results/summary", headers=hdr).json()["data_quality"]
    return queued["mapping_basis"], line["detail"]["data_quality"], s


def test_an_approved_vintage_fallback_scores_as_the_same_match_inside_the_vintage(api):
    """Steam has a GB AR6 factor; heat only a GB AR5 aggregate, so its FR row is matched
    category-only under another vintage, and computes only in an AR5 run."""
    api.load_factors([("heat", "", "kWh", 0.2, "GB", 2024, "AR5", "average_data",
                       "combustion"),
                      ("steam", "", "kWh", 0.2, "GB", 2024, "AR6", "average_data",
                       "combustion")])
    basis_s, steam, sum_s = _approved_run(api, "PlainCategoryOnly", "steam", "AR6")
    basis_h, heat, sum_h = _approved_run(api, "VintageFallback", "heat", "AR5")
    assert (basis_s, basis_h) == ("category_only", "category_only+vintage_fallback")
    # reliability 3, completeness 2 (subcategory given, no per-gas breakdown), temporal 1,
    # geographical 4 (GB factor for an FR row), technological 5 (category only).
    assert heat["indicators"] == steam["indicators"] == {
        "reliability": 3, "completeness": 2, "temporal": 1, "geographical": 4,
        "technological": 5}
    assert heat["sigma_log"] == steam["sigma_log"] == _sigma(5, 4)   # 0.3517
    assert heat["rating"] == "low"
    # The disclosed emissions-weighted score is the mean indicator: (3+2+1+4+5)/5 = 3.0.
    assert sum_h["emissions_weighted_score"] == sum_s["emissions_weighted_score"] == 3.0


# Every basis the resolver returns (services/resolver.py _propose), each of which
# propose_mapping may also return with '+vintage_fallback' appended.
RESOLVER_BASES = ("exact", "global_geo_sensitive", "exact_global", "fuzzy_subcategory",
                  "category_geo", "category_only")


@pytest.mark.parametrize("basis", RESOLVER_BASES)
@pytest.mark.parametrize("status", ["approved", "overridden", "needs_review", "auto"])
def test_the_vintage_suffix_never_changes_the_technological_score(basis, status):
    from app.services.dq import technological_score
    assert technological_score(f"{basis}+vintage_fallback", status) == \
        technological_score(basis, status)


def test_a_vintage_fallback_is_not_penalised_beyond_its_match():
    """GWP vintage is not one of the five pedigree indicators, and the engine prices an
    aggregate factor only under its own vintage, so the fallback adds no cell."""
    from app.services.dq import technological_score
    assert [technological_score(f"{b}+vintage_fallback", "approved")
            for b in ("exact", "exact_global", "fuzzy_subcategory", "category_geo",
                      "category_only")] == [1, 2, 3, 4, 5]
