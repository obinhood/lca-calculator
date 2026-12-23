"""A line's pedigree score describes the factor actually bound to it.

The technological indicator is read from the activity's mapping_basis, which says how the
RESOLVER's factor matched. An override kept the basis of the suggestion the reviewer
rejected, so the factor the reviewer chose was scored on how a different one matched.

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

def test_an_override_drops_the_basis_of_the_rejected_suggestion(api):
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
    # The journal records the override as what it was, not as a category-only match.
    assert _journal(api, hdr, queued["activity_id"])[-1]["basis"] is None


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
