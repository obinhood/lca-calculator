"""An uncertainty band rests on the pedigree compilation its run used, and says which.

Driven through the real app (TestClient over app.main) on a schema the real migrations
built, with factors loaded the way the operator loads them (the ef_catalog loaders that
scripts/load_factors.py calls). Every expected figure is derived by hand below from the
published pedigree factors, never read back from the code under test.

A run with no compilation marker is one of two things, told apart by its own lines. Run
before services/dq.py existed, no line carries a pedigree score (a pre-scoring run).
Run after it but before ecoinvent's SDg95 halving was corrected, its lines froze sigmas
twice the shape parameter (a superseded run); its allocated market lines, until calc
merged the location detail into them, froze no score. Today's engine produces neither,
so each test writes that state onto a run the engine froze, exactly as the migration
that added the marker describes it.
"""
import math

import pytest

from tests.migrated_api_util import api_on, migrated_schema

CURRENT = "ecoinvent_sdg95_v2"
Z975 = 1.959964          # the standard normal's 97.5th percentile

# The all-indicators-poor cells of the pedigree table (each indicator at score 5):
# reliability 1.50, completeness 1.20, temporal 1.50, geographical 1.10, technological 2.00,
# with the default basic uncertainty 1.05 (a line that names no transport category).
SUM_POOR = sum(math.log(u) ** 2 for u in (1.50, 1.20, 1.50, 1.10, 2.00, 1.05))  # 0.853963
# ecoinvent: SDg95 = exp(sqrt(SUM (ln Ui)^2)) = exp(2 sigma), so sigma = 0.5 * sqrt(SUM).
ALL_POOR = round(0.5 * math.sqrt(SUM_POOR), 4)                # 0.4621
# The superseded compilation summed the same contributions without the half.
ALL_POOR_SUPERSEDED = round(math.sqrt(SUM_POOR), 4)           # 0.9241
# A car line names a transport category, whose basic uncertainty is 2.00, not 1.05.
SUM_POOR_CAR = SUM_POOR - math.log(1.05) ** 2 + math.log(2.00) ** 2           # 1.332035
ALL_POOR_CAR = round(0.5 * math.sqrt(SUM_POOR_CAR), 4)                         # 0.5771
ALL_POOR_CAR_SUPERSEDED = round(math.sqrt(SUM_POOR_CAR), 4)                    # 1.1541
# A GB grid line on a GB 2024 factor, bound exact: reliability 3 (average data, 1.10),
# completeness 2 (no per-gas breakdown, 1.02), temporal 1, geographical 1,
# technological 1, basic uncertainty 1.05.
SCORED = round(0.5 * math.sqrt(math.log(1.10) ** 2 + math.log(1.02) ** 2
                               + math.log(1.05) ** 2), 4)     # 0.0544


def test_the_hand_derivations_are_what_the_tests_say():
    assert (round(SUM_POOR, 6), ALL_POOR, ALL_POOR_SUPERSEDED, SCORED) == \
        (0.853963, 0.4621, 0.9241, 0.0544)
    assert (round(SUM_POOR_CAR, 6), ALL_POOR_CAR, ALL_POOR_CAR_SUPERSEDED) == \
        (1.332035, 0.5771, 1.1541)


@pytest.fixture(scope="module")
def migrated_head(tmp_path_factory):
    return migrated_schema(tmp_path_factory.mktemp("uncertainty_compilation"))


@pytest.fixture
def api(migrated_head, tmp_path):
    yield from api_on(migrated_head, tmp_path)


GB_GRID = ("electricity", "grid", "kWh", 0.2, "GB", 2024, "AR6", "average_data", "generation")


def _grid_run(api, name, *kwh):
    """A run of GB grid lines, each 0.2 kg/kWh, bound exact and scored by the engine."""
    api.load_factors([GB_GRID])
    hdr = api.org(name)
    api.upload(hdr, *(f"2024-06-01,electricity,grid,GB office {i},{q},kWh,GB\n"
                      for i, q in enumerate(kwh)))
    return hdr, api.run(hdr)


def _strip_score(co2e=None, method="location"):
    """A line that froze no pedigree score: one computed before services/dq.py existed, or
    an allocated market line frozen before calc merged the location detail into it. With
    no co2e, every line of that method."""
    def edit(li, d):
        if li.method == method and (co2e is None or li.co2e == pytest.approx(co2e)):
            d.pop("data_quality", None)
    return edit


def _as_superseded(li, d):
    """What a line froze before the correction: no marker, sigma twice the shape."""
    dq = d.get("data_quality")
    if dq:
        dq.pop("method", None)
        dq["sigma_log"] = round(2 * dq["sigma_log"], 4)


def _perfect_band(*pairs):
    """Under one shared draw the total is monotone in it, so its percentiles are the
    lines' own: SUM median * exp(+-z sigma)."""
    return (sum(m * math.exp(-Z975 * s) for m, s in pairs),
            sum(m * math.exp(Z975 * s) for m, s in pairs))


# --- UNC-01: an unscored line is sampled at dq's all-poor sigma ------------------------

def test_an_unscored_line_is_sampled_at_dqs_all_poor_sigma(api):
    hdr, run_id = _grid_run(api, "Unscored", 1000)
    (line,) = api.lines(hdr, run_id)
    assert line["co2e"] == pytest.approx(200.0)               # 1000 kWh * 0.2 kg/kWh
    assert line["detail"]["data_quality"]["sigma_log"] == SCORED
    api.edit_frozen(run_id, _strip_score(200.0))

    r = api.band(hdr, run_id, correlation="perfect", iterations=50000)
    assert r["lines"]["unscored"] == 1
    assert r["lines"]["unscored_sigma_applied"] == ALL_POOR
    low, high = _perfect_band((200.0, ALL_POOR))              # 80.85 .. 494.73
    assert r["interval"]["low"] == pytest.approx(low, rel=0.03)
    assert r["interval"]["high"] == pytest.approx(high, rel=0.03)
    assert f"{ALL_POOR:.4f}" in r["lines"]["unscored_note"]
    assert CURRENT in r["lines"]["unscored_note"]


def test_an_unscored_line_draws_exactly_as_an_all_poor_scored_one(api):
    """The control varies the cause: the same line, scored by dq with every indicator
    poor. Identical inputs, so an identical fingerprint and a bit-identical band."""
    from app.services.dq import _UF, score
    hdr, run_id = _grid_run(api, "Equivalent", 1000, 500)
    api.edit_frozen(run_id, _strip_score(100.0))
    unscored = api.band(hdr, run_id, correlation="perfect")

    def all_poor(li, d):
        if li.method == "location" and "data_quality" not in d:
            d["data_quality"] = score({k: 5 for k in _UF}, category="electricity")
    api.edit_frozen(run_id, all_poor)
    scored = api.band(hdr, run_id, correlation="perfect")
    assert (unscored["lines"]["unscored"], scored["lines"]["unscored"]) == (1, 0)
    assert unscored["reproducibility"]["input_fingerprint"] == \
        scored["reproducibility"]["input_fingerprint"]
    assert unscored["interval"] == scored["interval"]


def test_the_propagation_version_moved_with_the_figures(api):
    hdr, run_id = _grid_run(api, "Stamp", 1000)
    assert api.band(hdr, run_id)["propagation_version"] not in (None, "mc-v1")


CAR = ("car", "average", "km", 0.17, "GB", 2024, "AR6", "average_data", "tailpipe")


def test_an_unscored_line_takes_the_all_poor_sigma_of_the_category_it_records(api):
    """calc freezes the activity's category onto every line, so a line that froze no score
    is sampled as dq scores an all-poor line OF THAT CATEGORY: a car line's basic
    uncertainty is 2.00, and the default category's 0.4621 would sample it narrower than
    dq scores any all-poor car line."""
    from app.services.dq import _UF, score
    api.load_factors([CAR])
    hdr = api.org("Car")
    api.upload(hdr, "2024-06-01,car,average,Fleet,1000,km,GB\n")
    run_id = api.run(hdr)
    (line,) = api.lines(hdr, run_id)
    assert (line["co2e"], line["detail"]["activity_category"]) == \
        (pytest.approx(170.0), "car")                        # 1000 km * 0.17 kg/km
    api.edit_frozen(run_id, _strip_score(170.0))
    r = api.band(hdr, run_id, correlation="perfect", iterations=50000)
    assert r["lines"]["unscored_sigma_applied"] == ALL_POOR_CAR
    low, high = _perfect_band((170.0, ALL_POOR_CAR))          # 54.86 .. 526.84
    assert r["interval"]["low"] == pytest.approx(low, rel=0.03)
    assert r["interval"]["high"] == pytest.approx(high, rel=0.03)
    assert f"1 at {ALL_POOR_CAR:.4f}" in r["lines"]["unscored_note"]

    # The control varies the cause: the same line, scored by dq with every indicator poor.
    def all_poor(li, d):
        if li.method == "location" and "data_quality" not in d:
            d["data_quality"] = score({k: 5 for k in _UF}, category="car")
    api.edit_frozen(run_id, all_poor)
    scored = api.band(hdr, run_id, correlation="perfect", iterations=50000)
    assert scored["reproducibility"]["input_fingerprint"] == \
        r["reproducibility"]["input_fingerprint"]


def test_an_unscored_line_that_records_no_category_is_named_as_such(api):
    """A line frozen before calc recorded the activity's category (2026-07-15) cannot say
    which category it is, so it takes the default category's basic uncertainty (1.05) and
    the note says so: a car line among them scores wider than it was sampled. The control
    varies the cause alone: the same unscored car line with its category kept."""
    api.load_factors([CAR])
    hdr = api.org("NoCategory")
    api.upload(hdr, "2024-06-01,car,average,Fleet,1000,km,GB\n")
    run_id = api.run(hdr)
    api.edit_frozen(run_id, _strip_score(170.0))
    kept = api.band(hdr, run_id, correlation="perfect")
    assert kept["lines"]["unscored_sigma_applied"] == ALL_POOR_CAR
    assert "record no activity category" not in kept["lines"]["unscored_note"]

    def forget_category(li, d):
        d.pop("activity_category", None)
    api.edit_frozen(run_id, forget_category)
    r = api.band(hdr, run_id, correlation="perfect")
    assert r["lines"]["unscored_sigma_applied"] == ALL_POOR     # the default category's
    note = r["lines"]["unscored_note"]
    assert f"1 at {ALL_POOR:.4f}" in note
    assert "1 of them record no activity category" in note
    assert "default category's basic uncertainty (1.05)" in note


# --- a run frozen before the bump keeps its figures ------------------------------------

@pytest.mark.parametrize("compilation", [CURRENT, "superseded"])
def test_a_run_frozen_before_the_bump_keeps_its_figures(api, compilation):
    """Nothing is rescaled: not the frozen rows, and not the band, which is drawn from
    the sigmas the run froze, with an unscored line at its own compilation's all-poor
    sigma. A superseded run's scored line froze 2 x 0.0544; its unscored line takes
    0.9241, never the current 0.4621, which would sample it narrower than its own
    compilation scores an all-poor line."""
    hdr, run_id = _grid_run(api, f"Frozen{compilation}", 1000, 500)
    assert sorted(li["co2e"] for li in api.lines(hdr, run_id)) == \
        pytest.approx([100.0, 200.0])                         # 500 and 1000 kWh * 0.2
    api.edit_frozen(run_id, _strip_score(100.0))
    if compilation != CURRENT:
        api.edit_frozen(run_id, _as_superseded, pedigree_method=None)
    before = api.frozen_rows(run_id)

    r = api.band(hdr, run_id, correlation="perfect", iterations=50000)
    assert api.c.get("/assurance/evidence_pack", headers=hdr, params={
        "run_id": run_id, "uncertainty_iterations": 2000}).status_code == 200
    assert api.frozen_rows(run_id) == before

    scored, unscored = ((SCORED, ALL_POOR) if compilation == CURRENT else
                        (round(2 * SCORED, 4), ALL_POOR_SUPERSEDED))
    assert r["lines"]["unscored_sigma_applied"] == unscored
    low, high = _perfect_band((200.0, scored), (100.0, unscored))
    assert r["interval"]["low"] == pytest.approx(low, rel=0.03)
    assert r["interval"]["high"] == pytest.approx(high, rel=0.03)


def _pre_scoring(api, name):
    """A run computed before services/dq.py existed: no marker, and no line scored."""
    hdr, run_id = _grid_run(api, name, 1000, 500)
    api.edit_frozen(run_id, _strip_score(), pedigree_method=None)
    api.edit_frozen(run_id, _strip_score(method="market"))
    return hdr, run_id


def test_a_run_that_predates_pedigree_scoring_is_sampled_at_dqs_all_poor_sigma(api):
    """It froze no sigma on any compilation, so no frozen scale constrains it: each line
    is sampled at dq's own all-poor sigma, 0.4621, not the superseded 0.9241, which drew
    its band twice as wide in log space as dq gives a line about which nothing is known."""
    hdr, run_id = _pre_scoring(api, "PreScoring")
    before = api.frozen_rows(run_id)
    r = api.band(hdr, run_id, correlation="perfect", iterations=50000)
    assert api.frozen_rows(run_id) == before
    assert (r["lines"]["unscored"], r["lines"]["unscored_sigma_applied"]) == (2, ALL_POOR)
    low, high = _perfect_band((200.0, ALL_POOR), (100.0, ALL_POOR))   # 121.28 .. 742.10
    assert r["interval"]["low"] == pytest.approx(low, rel=0.03)
    assert r["interval"]["high"] == pytest.approx(high, rel=0.03)


def test_a_superseded_run_keeps_its_scale_on_both_bases(api):
    """Whether a marker-less run froze scores is read from ALL its lines: a market line
    allocated before calc merged the location detail into it froze none, while the
    location line beside it froze its sigma on the superseded scale. The control varies
    that cause alone: the same run with the location line's score stripped too."""
    for superseded in (True, False):
        hdr, run_id = _grid_run(api, f"Bases{superseded}", 1000)
        api.edit_frozen(run_id, _strip_score(method="market"))
        api.edit_frozen(run_id, _as_superseded if superseded else _strip_score(),
                        pedigree_method=None)
        r = api.band(hdr, run_id, method="market", correlation="perfect", iterations=50000)
        unscored = ALL_POOR_SUPERSEDED if superseded else ALL_POOR
        assert (r["lines"]["count"], r["lines"]["unscored_sigma_applied"]) == (1, unscored)
        low, high = _perfect_band((200.0, unscored))
        assert r["interval"]["low"] == pytest.approx(low, rel=0.03)
        assert r["interval"]["high"] == pytest.approx(high, rel=0.03)


# --- UNC-12: the payload says which compilation the band rests on ----------------------

def test_a_band_on_the_current_compilation_names_it(api):
    hdr, run_id = _grid_run(api, "Current", 1000)
    for path in (None, "/reports/uncertainty"):
        r = api.band(hdr, run_id, path=path)
        assert "pedigree_method" in r, sorted(r)
        assert r["pedigree_method"] == CURRENT
        assert r["pedigree_method_warning"] is None


def test_a_band_on_the_superseded_compilation_is_flagged_and_not_rescaled(api):
    hdr, run_id = _grid_run(api, "Superseded", 1000, 500)
    api.edit_frozen(run_id, _strip_score(100.0))
    api.edit_frozen(run_id, _as_superseded, pedigree_method=None)
    for path in (None, "/reports/uncertainty"):
        r = api.band(hdr, run_id, path=path)
        assert "pedigree_method" in r, sorted(r)
        assert r["pedigree_method"] is None
        warning = r["pedigree_method_warning"] or ""
        assert "superseded pedigree compilation" in warning
        # Counted from the frozen lines: one scored on that compilation, one unscored,
        # sampled at that compilation's all-poor sigma.
        assert "1 scored line(s)" in warning and "1 unscored line(s)" in warning
        assert f"{ALL_POOR_SUPERSEDED:.4f}" in warning
        assert "not rescaled" in warning and CURRENT in warning


def test_a_band_on_a_run_that_predates_pedigree_scoring_says_so(api):
    """Such a run froze no sigma, so a warning that its sigmas are twice the shape
    parameter, or that it rests on the superseded compilation, would be false of it."""
    hdr, run_id = _pre_scoring(api, "PreScoringWarned")
    pack = api.c.get("/assurance/evidence_pack", headers=hdr, params={
        "run_id": run_id, "uncertainty_iterations": 2000}).json()
    s8 = pack["sections"]["8_data_quality_and_uncertainty"]
    for r in (api.band(hdr, run_id), api.band(hdr, run_id, path="/reports/uncertainty"), s8):
        assert r.get("pedigree_method", "absent") is None
        warning = r.get("pedigree_method_warning") or ""
        assert "none of its lines carries a pedigree score" in warning, warning
        assert "froze no sigma" in warning and CURRENT in warning
        assert "each sigma it froze" not in warning and "twice" not in warning, warning
        assert f"{ALL_POOR_SUPERSEDED:.4f}" not in warning, warning


def test_an_unmarked_run_with_no_line_says_only_what_it_froze(api):
    """A run with no line froze nothing a scale could be read from: the pack, which states
    the compilation even where no band can be drawn, may not say such a run predates
    pedigree scoring, nor that a band samples 'each of its 0 line(s)'."""
    hdr = api.org("EmptyUnmarked")
    run_id = api.run(hdr)
    assert api.frozen_rows(run_id)[1] == []
    api.edit_frozen(run_id, pedigree_method=None)
    pack = api.c.get("/assurance/evidence_pack", headers=hdr, params={
        "run_id": run_id, "uncertainty_iterations": 2000}).json()
    warning = pack["sections"]["8_data_quality_and_uncertainty"].get(
        "pedigree_method_warning") or ""
    assert "froze no emission line" in warning and "no band can be drawn" in warning, warning
    assert "predates" not in warning and "0 line(s)" not in warning, warning


def test_an_unknown_compilation_is_named_and_read_as_the_wider_one(api):
    """A marker this service does not know: the scale its lines froze on cannot be
    confirmed, so an unscored line takes the wider of the two known all-poor sigmas,
    and the warning names the marker instead of calling it the superseded one."""
    hdr, run_id = _grid_run(api, "Unknown", 1000, 500)
    api.edit_frozen(run_id, _strip_score(100.0), pedigree_method="ecoinvent_sdg95_v3")
    r = api.band(hdr, run_id)
    assert r.get("pedigree_method") == "ecoinvent_sdg95_v3"
    assert r["lines"]["unscored_sigma_applied"] == ALL_POOR_SUPERSEDED
    assert "'ecoinvent_sdg95_v3', which this service does not know" in \
        (r.get("pedigree_method_warning") or "")


def test_the_fingerprint_covers_the_compilation(api):
    """The control varies the cause alone: the same frozen lines, every one scored, and
    only the run's compilation marker changed."""
    hdr, run_id = _grid_run(api, "Fingerprint", 1000, 500)
    current = api.band(hdr, run_id)["reproducibility"]
    api.edit_frozen(run_id, pedigree_method=None)
    superseded = api.band(hdr, run_id)["reproducibility"]
    assert current["input_fingerprint"] != superseded["input_fingerprint"]
    assert current["seed"] != superseded["seed"]
    assert "pedigree compilation" in current["contract"]


def test_the_evidence_pack_names_the_compilation_of_its_band(api):
    hdr, run_id = _grid_run(api, "Pack", 1000, 500)
    api.edit_frozen(run_id, _strip_score(100.0))
    api.edit_frozen(run_id, _as_superseded, pedigree_method=None)
    pack = api.c.get("/assurance/evidence_pack", headers=hdr, params={
        "run_id": run_id, "uncertainty_iterations": 2000}).json()
    s8 = pack["sections"]["8_data_quality_and_uncertainty"]
    assert "pedigree_method" in s8, sorted(s8)
    assert s8["pedigree_method"] is None
    assert "superseded pedigree compilation" in (s8["pedigree_method_warning"] or "")
    # Section 8 is inside content_hash, so the stamp moved with it: past evp-v10, and past
    # evp-v11, which the crosswalk identity gap took first.
    assert pack["pack"]["pack_version"] not in ("evp-v10", "evp-v11")


def test_the_clamp_note_gives_each_compilations_own_widest_sigma(api):
    """The widest sigma either compilation gives any line is every indicator poor in a
    transport category: 0.5771 now, and 1.1541 on the superseded compilation, computed
    from the tables as that compilation froze it, not twice the rounded 0.5771."""
    hdr, run_id = _grid_run(api, "Clamped", 1000)

    def corrupt(li, d):
        d["data_quality"]["sigma_log"] = 900.0
    api.edit_frozen(run_id, corrupt)
    note = api.band(hdr, run_id)["lines"]["sigma_clamped_note"] or ""
    assert f"{ALL_POOR_CAR:.4f}" in note and f"{ALL_POOR_CAR_SUPERSEDED:.4f}" in note, note
    assert f"{2 * ALL_POOR_CAR:.4f}" not in note, note                # 1.1542


# --- UNC-13: top_n is honoured on both routes, and refused below 1 ---------------------

def _three_factor_run(api):
    api.load_factors([("electricity", "grid", "kWh", 0.2, g, 2024, "AR6", "average_data",
                       "generation") for g in ("GB", "FR", "DE")])
    hdr = api.org("TopN")
    api.upload(hdr, *(f"2024-06-01,electricity,grid,{g} office,{q},kWh,{g}\n"
                      for g, q in (("GB", 3000), ("FR", 2000), ("DE", 1000))))
    return hdr, api.run(hdr)


def test_the_report_alias_honours_top_n(api):
    hdr, run_id = _three_factor_run(api)
    full = api.band(hdr, run_id, path="/reports/uncertainty")
    assert len(full["sensitivity"]["contributors"]) == 3
    alias = api.band(hdr, run_id, path="/reports/uncertainty", top_n=1)
    direct = api.band(hdr, run_id, top_n=1)
    assert len(alias["sensitivity"]["contributors"]) == 1
    assert alias == direct           # "Same payload and parameters"


@pytest.mark.parametrize("top_n", [0, -1])
def test_a_top_n_below_one_is_refused_on_both_routes(api, top_n):
    hdr, run_id = _three_factor_run(api)
    for path in (f"/runs/{run_id}/uncertainty", "/reports/uncertainty"):
        ok = api.c.get(path, headers=hdr, params={"run_id": run_id, "top_n": 1})
        assert ok.status_code == 200, ok.text
        r = api.c.get(path, headers=hdr, params={"run_id": run_id, "top_n": top_n})
        assert r.status_code == 400, (path, r.status_code, r.text[:300])
        assert "top_n must be" in r.text
