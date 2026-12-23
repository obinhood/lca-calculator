"""The screening register costs each defect once, and names the row that carries it.

Driven through the real routes over the real migration (tests/screening_env.py), with
round factor values (electricity 0.2 kg/kWh) so each expected figure is arithmetic
written beside it. ISAE 3410 para 51(b) and ISSA 5000 para 161 accumulate the
misstatement the figures carry: n copies of one invoice overstate them by n - 1 copies,
and one duplicated invoice is one misstatement however many checks describe it.
"""
import json
import math

import pytest

from app.models import ActivityFinding
from app.services.screening import finding_key
from tests.screening_env import (  # noqa: F401  (fixtures)
    ELEC, NOTE, activity_ids, client, dispose, findings, migrated, org, org_factor, rebind,
    run, screen, statement, upload,
)

MONTHS = [1000, 1050, 980, 1100, 1020, 990, 1200, 1150, 1010, 1080, 970]


def _series(c, migrated, name, december, category="electricity"):
    hdr, oid = org(c, name)
    qs = MONTHS + [december]
    upload(c, hdr, [(f"2025-{m:02d}-15", category, "HQ meter", q)
                    for m, q in zip(range(1, 13), qs)])
    return hdr, activity_ids(migrated, oid)


def _signatures(c, hdr):
    return findings(c, hdr, "unit_signature")[1]


# --- UNC-04: each row is tested, not only the smallest and largest ------------------

def test_a_month_keyed_in_mwh_is_flagged_though_a_sibling_widens_the_range(client, migrated):
    """Dec keyed 1.05 (its MWh figure) among kWh months. Feb is 1050, so Feb / Dec is
    exactly 1000, the kWh<->MWh constant, while max / min is 1200 / 1.05 = 1142.86, 14%
    off it: comparing only the extremes found nothing."""
    hdr, ids = _series(client, migrated, "U4 twelve months", 1.05)
    feb, dec = ids[1], ids[11]
    screen(client, hdr)
    sig = _signatures(client, hdr)
    assert [f["related_activity_ids"] for f in sig] == [[feb, dec]]
    assert sig[0]["severity"] == "high"
    assert "kWh<->MWh" in sig[0]["observed"]
    # The offending row is named: Dec, not Feb, is the one in the wrong unit.
    assert f"activity {dec} is probably recorded in the wrong unit" in sig[0]["observed"]
    assert f"activity {feb} is probably recorded" not in sig[0]["observed"]
    # Its effect is the larger of the two rows it names: 1050 kWh x 0.2 = 210 kg.
    assert sig[0]["estimated_effect_kg"] == pytest.approx(1050 * ELEC)


def test_the_same_months_with_december_in_kwh_raise_nothing(client, migrated):
    """The negative control varies the cause: Dec keyed 1050 kWh rather than 1.05."""
    hdr, _ = _series(client, migrated, "U4 control", 1050)
    screen(client, hdr)
    assert _signatures(client, hdr) == []


@pytest.mark.parametrize("category,quantities,offender,sibling,label", [
    ("electricity", [1, 1000, 1100], 0, 1, "kWh<->MWh"),    # 1000/1 exact; 1100/1 is 10% off
    ("gas", [3600, 3700, 1.0], 2, 0,                        # 3600/1 exact; 3700/1 is 2.8% off
     "kWh<->kJ, MWh<->MJ, GWh<->GJ"),
    ("gas", [2.0, 2000, 2100], 0, 1, "kWh<->MWh"),          # 2000/2 exact; 2100/2 is 5% off
])
def test_a_wrong_unit_row_is_found_whatever_its_siblings(client, migrated, category,
                                                         quantities, offender, sibling, label):
    hdr, oid = org(client, f"U4 {category} {quantities}")
    upload(client, hdr, [(f"2025-{i + 1:02d}-10", category, "Boiler meter", q)
                         for i, q in enumerate(quantities)])
    ids = activity_ids(migrated, oid)
    screen(client, hdr)
    sig = _signatures(client, hdr)
    assert [f["related_activity_ids"] for f in sig] == [sorted([ids[offender], ids[sibling]])]
    assert label in sig[0]["observed"]
    assert f"activity {ids[offender]} is probably recorded in the wrong unit" \
        in sig[0]["observed"]


def test_a_pair_keeps_its_identity_and_names_no_culprit(client, migrated):
    """Two rows alone cannot say which is wrong: Feb 1050 or Dec 1.05. The finding names
    both and blames neither, and keeps the key it always had, so a disposition made
    against it still attaches."""
    hdr, oid = org(client, "U4 pair")
    upload(client, hdr, [("2025-02-15", "electricity", "HQ meter", 1050),
                         ("2025-12-15", "electricity", "HQ meter", 1.05)])
    feb, dec = activity_ids(migrated, oid)
    screen(client, hdr)
    sig = _signatures(client, hdr)
    assert [f["related_activity_ids"] for f in sig] == [[feb, dec]]
    assert sig[0]["finding_key"] == finding_key("unit_signature", [feb, dec], "1000.0")
    assert f"one of activities {feb} and {dec} is probably recorded in the wrong unit" \
        in sig[0]["observed"]
    assert f"activity {feb} is probably recorded" not in sig[0]["observed"]


def test_an_ordinary_seasonal_series_raises_no_unit_prompt(client, migrated):
    """No month stands 3x from the median of its series (summer 290 against a median of
    675), so no row is tested at all. Comparing the extremes read 1100 / 290 = 3.79 as
    the US gallon<->litre constant on a kWh gas meter."""
    hdr, _ = org(client, "U4 seasonal")
    qs = [1100, 1050, 1000, 900, 700, 600, 650, 750, 300, 290, 310, 305]
    upload(client, hdr, [(f"2025-{i + 1:02d}-10", "gas", "Boiler meter", q)
                         for i, q in enumerate(qs)])
    screen(client, hdr)
    assert _signatures(client, hdr) == []


@pytest.mark.parametrize("quantities,pairs,blamed", [
    ([1.0, 1.02, 1000, 1020], [(0, 2), (1, 3)], None),   # half in MWh, half in kWh
    ([1000, 1010, 1020, 1.0], [(0, 3)], 3),             # the control: one MWh row
])
def test_a_row_is_blamed_only_where_its_group_has_a_level(client, migrated, quantities,
                                                          pairs, blamed):
    """Two rows keyed in MWh and two in kWh: the median, sqrt(1.02 x 1000) = 31.94, sits
    between them, and naming the row farther from it blamed the 1.0 row in one pair and
    the 1020 row in the other, two rows that cannot both be the wrong ones. Neither half
    holds the group's level, so each pair names both rows and blames neither. With three of
    the four rows within 3x of the median (the control), the MWh row is named."""
    hdr, oid = org(client, f"N3 {quantities}")
    upload(client, hdr, [(f"2025-{i + 1:02d}-15", "electricity", "HQ meter", q)
                         for i, q in enumerate(quantities)])
    ids = activity_ids(migrated, oid)
    screen(client, hdr)
    sig = _signatures(client, hdr)
    assert sorted(f["related_activity_ids"] for f in sig) == \
        [[ids[i], ids[j]] for i, j in pairs]
    for f in sig:
        a, b = f["related_activity_ids"]
        if blamed is None:
            assert f"one of activities {a} and {b} is probably recorded in the wrong unit" \
                in f["observed"]
            assert "no level holds most of them" in f["observed"]
            assert f"activity {a} is probably" not in f["observed"]
            assert f"activity {b} is probably" not in f["observed"]
        else:
            assert f"activity {ids[blamed]} is probably recorded in the wrong unit" \
                in f["observed"]
            assert "no level holds" not in f["observed"]


def test_the_median_a_finding_cites_is_one_a_reader_can_recompute(client, migrated):
    """Twelve months with December keyed 1.05: an even count, so the median is the
    geometric mean of the middle two, sqrt(1010 x 1020) = 1014.99. The text said 'the
    median (1014.99)', where the median of the twelve figures is 1015: it now names the two
    figures and how they are combined."""
    hdr, _ = _series(client, migrated, "N3 median text", 1.05)
    screen(client, hdr)
    (f,) = _signatures(client, hdr)
    median = math.sqrt(1010 * 1020)
    assert f"{median:g}" == "1014.99"
    assert (f"stands {median / 1.05:.1f}x below the median (1014.99, with an even count "
            f"the geometric mean of the middle two, 1010 and 1020) of the 12 rows in its "
            f"group") in f["observed"], f["observed"]


def test_a_disposition_stays_on_its_pair_when_the_group_grows(client, migrated):
    """Jan 1010 and Mar 1.0 kWh, two rows: one finding, accepted. February's 1000 arrives,
    and the group of three reaches Mar from both 1000 (exact) and 1010 (1% off): the screen
    filed the exact pair as a new open finding and superseded the accepted one, its
    decision left on a dead row. A pair the register holds is kept while it still fits."""
    hdr, oid = org(client, "N6 the group grows")
    upload(client, hdr, [("2025-01-15", "electricity", "HQ meter", 1010),
                         ("2025-03-15", "electricity", "HQ meter", 1.0)])
    jan, mar = activity_ids(migrated, oid)
    screen(client, hdr)
    (pair,) = _signatures(client, hdr)
    dispose(client, hdr, pair["id"], "accepted", "genuine_operational_change")
    upload(client, hdr, [("2025-02-15", "electricity", "HQ meter", 1000)], fname="feb.csv")
    out = screen(client, hdr)
    assert (out["findings_created"], out["findings_superseded"]) == (0, 0)
    (kept,) = _signatures(client, hdr)
    assert (kept["id"], kept["related_activity_ids"], kept["status"]) == \
        (pair["id"], [jan, mar], "accepted")
    assert kept["disposition"]["reason_code"] == "genuine_operational_change"


def test_the_same_three_rows_screened_at_once_file_the_exact_pair(client, migrated):
    """The control: the three rows with no finding held. The exact constant is filed."""
    hdr, oid = org(client, "N6 control")
    upload(client, hdr, [("2025-01-15", "electricity", "HQ meter", 1010),
                         ("2025-03-15", "electricity", "HQ meter", 1.0),
                         ("2025-02-15", "electricity", "HQ meter", 1000)])
    _, mar, feb = activity_ids(migrated, oid)
    screen(client, hdr)
    assert [f["related_activity_ids"] for f in _signatures(client, hdr)] == [[mar, feb]]


def test_a_pair_the_old_screen_filed_keeps_its_disposition(client, migrated):
    """Before scr-v2 the screen compared a group's smallest and largest rows, the largest
    being the last of equal ones: for Jan 1000, Mar 1.0 and Apr 1000 it filed (Mar, Apr).
    The median rule reached Mar from Jan, the first row at that level, so after the upgrade
    the accepted (Mar, Apr) was superseded and an open (Jan, Mar) filed in its place. Every
    row at a level is a sibling now, and the pair the register holds is kept."""
    hdr, oid = org(client, "N6 filed before the upgrade")
    upload(client, hdr, [("2025-01-15", "electricity", "HQ meter", 1000),
                         ("2025-03-15", "electricity", "HQ meter", 1.0),
                         ("2025-04-15", "electricity", "HQ meter", 1000)])
    _, mar, apr = activity_ids(migrated, oid)
    s = migrated()      # the finding as the old screen filed it, accepted, with no history
    try:
        old = ActivityFinding(
            organisation_id=oid, activity_id=mar, related_activity_ids=json.dumps([mar, apr]),
            finding_key=finding_key("unit_signature", [mar, apr], "1000.0"),
            check_code="unit_signature", severity="high", status="accepted",
            expectation="e", threshold="t", observed="o", estimated_effect_kg=200.0,
            effect_quantifiable=True, disposition_reason_code="genuine_operational_change",
            disposition_note=NOTE["note"], dispositioned_at="2026-11-01T00:00:00",
            screening_version="scr-v1", detected_at="2026-11-01T00:00:00",
            created_at="2026-11-01T00:00:00")
        s.add(old)
        s.commit()
        held = old.id
    finally:
        s.close()
    out = screen(client, hdr)
    assert (out["findings_created"], out["findings_superseded"]) == (0, 0)
    (kept,) = _signatures(client, hdr)
    assert (kept["id"], kept["related_activity_ids"], kept["status"]) == \
        (held, [mar, apr], "accepted")


# --- UNC-05: a 'corrected' finding that a re-screen finds again re-opens -------------

def _duplicate_invoice(c, migrated, name):
    """5000 kWh of load and one 1000 kWh invoice uploaded twice: 7000 kWh x 0.2 = 1400 kg
    of inventory, so 5% materiality is 70 kg, and one copy is 1000 x 0.2 = 200 kg."""
    hdr, oid = org(c, name)
    upload(c, hdr, [("2025-01-15", "electricity", "Site A", 5000),
                    ("2025-02-15", "electricity", "Feb invoice", 1000),
                    ("2025-02-15", "electricity", "Feb invoice", 1000)])
    screen(c, hdr)
    dup = findings(c, hdr, "duplicate_row")[1]
    assert len(dup) == 1
    return hdr, activity_ids(migrated, oid), dup[0]


def test_a_corrected_finding_that_a_rescreen_detects_again_reopens(client, migrated):
    hdr, _, dup = _duplicate_invoice(client, migrated, "U5 corrected, data unchanged")
    dispose(client, hdr, dup["id"], "corrected", "corrected_at_source")

    out = screen(client, hdr)                      # nothing in the data changed
    assert out["findings_reopened"] == 1
    (row,) = findings(client, hdr, "duplicate_row")[1]
    assert row["id"] == dup["id"] and row["status"] == "open"
    assert row["disposition"]["reason_code"] is None and row["disposition"]["by"] is None
    # The old disposition is kept, not discarded (ISAE 3410 para 69).
    history = row.get("disposition_history")
    assert history is not None and len(history) == 1, history
    (old,) = history
    assert old["status"] == "corrected" and old["reason_code"] == "corrected_at_source"
    assert old["note"] and old["dispositioned_at"] and old["cleared_at"] == out["screened_at"]

    led = out["misstatement_ledger"]
    assert led["accumulated_uncorrected_effect_kg"] == pytest.approx(200.0)
    assert led["materiality_kg"] == pytest.approx(70.0)
    assert led["exceeds_materiality"] is True
    res = run(client, hdr)
    assert res["total_co2e"] == pytest.approx(7000 * ELEC)   # both copies are counted
    st = statement(client, hdr, res["run"]["id"])
    assert st["statement"]["accumulated_uncorrected_effect_kg"] == pytest.approx(200.0)
    assert any("misstatement of 200.0 kgCO2e exceeds the 5.0% materiality threshold "
               "(70.0 kgCO2e)" in b for b in st["blockers"])


def test_a_correction_that_removed_the_copy_is_superseded_not_reopened(client, migrated):
    """The control varies the cause: the duplicate copy is deleted before the re-screen."""
    hdr, ids, dup = _duplicate_invoice(client, migrated, "U5 really corrected")
    dispose(client, hdr, dup["id"], "corrected", "corrected_at_source")
    assert client.delete(f"/activities/{ids[2]}", headers=hdr).status_code == 200
    out = screen(client, hdr)
    assert (out["findings_reopened"], out["findings_superseded"]) == (0, 1)
    (row,) = findings(client, hdr, "duplicate_row", live_only=False)[1]
    assert row["status"] == "superseded"
    assert row["disposition"]["reason_code"] == "corrected_at_source"


def test_a_correction_marked_but_not_made_is_still_counted_on_the_run(client, migrated):
    """Marked corrected, the data unchanged, and no re-screen before the run: the latest
    pass found the copy in exactly this data, so the run still counts it (7000 x 0.2 =
    1400 kg). The statement froze 0.0, no blocker, and screened against its data. The copy
    is counted, 200 kg against the 70 kg materiality, and the statement says why."""
    hdr, _, dup = _duplicate_invoice(client, migrated, "U5 marked, not made")
    dispose(client, hdr, dup["id"], "corrected", "corrected_at_source")
    led = findings(client, hdr)[0]["misstatement_ledger"]
    assert led["accumulated_uncorrected_effect_kg"] == pytest.approx(200.0)
    assert led["corrected_counted_as_uncorrected"] == 1
    res = run(client, hdr)
    assert res["total_co2e"] == pytest.approx(7000 * ELEC)
    st = statement(client, hdr, res["run"]["id"])
    assert st["statement"]["findings_corrected"] == 1
    assert st["statement"]["accumulated_uncorrected_effect_kg"] == pytest.approx(200.0)
    assert st["statement"]["corrected_counted_as_uncorrected"] == 1
    assert st["statement"]["screened_against_run_data"] is True
    assert any("misstatement of 200.0 kgCO2e exceeds the 5.0% materiality threshold "
               "(70.0 kgCO2e)" in b for b in st["blockers"]), st["blockers"]
    assert any(w.startswith("1 finding(s) marked corrected are counted as uncorrected")
               for w in st["warnings"]), st["warnings"]


def test_a_correction_made_and_not_yet_screened_is_taken_as_made(client, migrated):
    """The control varies the cause: the copy is deleted, so the data is no longer what the
    pass read. The correction is taken as made (6000 x 0.2 = 1200 kg, nothing accumulated),
    and the run says its data was not screened."""
    hdr, ids, dup = _duplicate_invoice(client, migrated, "U5 made, not screened")
    dispose(client, hdr, dup["id"], "corrected", "corrected_at_source")
    assert client.delete(f"/activities/{ids[2]}", headers=hdr).status_code == 200
    led = findings(client, hdr)[0]["misstatement_ledger"]
    assert led["accumulated_uncorrected_effect_kg"] == pytest.approx(0.0)
    assert led["corrected_counted_as_uncorrected"] == 0
    res = run(client, hdr)
    assert res["total_co2e"] == pytest.approx(6000 * ELEC)
    st = statement(client, hdr, res["run"]["id"])
    assert st["statement"]["accumulated_uncorrected_effect_kg"] == pytest.approx(0.0)
    assert st["statement"]["corrected_counted_as_uncorrected"] == 0
    assert st["statement"]["screened_against_run_data"] is False
    assert not any("marked corrected" in w for w in st["warnings"])
    assert st["blockers"] == []


def test_a_superseded_finding_that_returns_keeps_its_old_disposition(client, migrated):
    """The other re-open path: a defect that went away and came back re-opens, and the
    disposition it carried goes into its history rather than being discarded."""
    hdr, oid = org(client, "U5 returning overlap")
    upload(client, hdr, [("2025-02-05", "electricity", "Jan bill", 400,
                          ("2025-01-01", "2025-01-31")),
                         ("2025-02-20", "electricity", "Jan bill", 500,
                          ("2025-01-15", "2025-02-14"))])
    _, b = activity_ids(migrated, oid)
    screen(client, hdr)
    (ov,) = findings(client, hdr, "overlapping_coverage_window")[1]
    dispose(client, hdr, ov["id"], "accepted", "genuine_operational_change")

    def window(start, end):
        r = client.post("/activities/coverage_window", headers=hdr, params={
            "coverage_start": start, "coverage_end": end, "activity_ids": str(b)})
        assert r.status_code == 200, r.text

    window("2025-02-01", "2025-02-28")
    assert screen(client, hdr)["findings_superseded"] == 1
    window("2025-01-15", "2025-02-14")
    assert screen(client, hdr)["findings_reopened"] == 1
    (row,) = findings(client, hdr, "overlapping_coverage_window")[1]
    assert row["status"] == "open" and row["disposition"]["reason_code"] is None
    history = row.get("disposition_history")
    assert history is not None and len(history) == 1, history
    (old,) = history
    assert old["status"] == "superseded"
    assert old["reason_code"] == "genuine_operational_change"


# --- UNC-06: n copies of one invoice put n - 1 copies at risk ------------------------

@pytest.mark.parametrize("copies", [2, 3, 5])
def test_a_duplicate_group_costs_every_copy_beyond_the_first(client, migrated, copies):
    """2500 kWh of load plus a 100 kWh invoice present `copies` times. Each copy is
    100 x 0.2 = 20 kg, the run counts them all, so it is overstated by copies - 1 of them.
    Materiality is 5% of (2500 + 100 x copies) x 0.2 kg: 27.0, 28.0 and 30.0 kg."""
    hdr, _ = org(client, f"U6 {copies} copies")
    upload(client, hdr, [("2025-01-15", "electricity", "Main site", 2500)]
           + [("2025-02-15", "electricity", "Feb invoice", 100)] * copies)
    led = screen(client, hdr)["misstatement_ledger"]
    (dup,) = findings(client, hdr, "duplicate_row")[1]
    over = (copies - 1) * 100 * ELEC
    assert dup["estimated_effect_kg"] == pytest.approx(over)
    assert led["accumulated_uncorrected_effect_kg"] == pytest.approx(over)
    materiality = (2500 + 100 * copies) * ELEC * 0.05
    assert led["materiality_kg"] == pytest.approx(materiality)
    assert led["exceeds_materiality"] is (over > materiality)   # False, True, True

    res = run(client, hdr)
    assert res["total_co2e"] == pytest.approx((2500 + 100 * copies) * ELEC)
    st = statement(client, hdr, res["run"]["id"])
    assert st["statement"]["accumulated_uncorrected_effect_kg"] == pytest.approx(over)
    assert any("materiality threshold" in b for b in st["blockers"]) is (copies > 2)


def test_copies_bound_to_different_factors_cost_all_but_the_smallest(client, migrated):
    """Two copies of a 1000 kWh invoice, the second re-bound to a 0.3 factor: 200 and
    300 kg, and the run counts both, (25000 + 1000) x 0.2 + 1000 x 0.3 = 5500 kg. One copy
    is the extra one and which is not known, so the group costs the larger, 300 kg, as the
    screen did before scr-v2; every copy but the largest cost the smaller, 200 kg, below a
    materiality of 5% of 5500 = 275 kg that the larger exceeds."""
    hdr, oid = org(client, "N2 copies on two factors")
    upload(client, hdr, [("2025-01-15", "electricity", "Site", 25000),
                         ("2025-02-15", "electricity", "Feb invoice", 1000),
                         ("2025-02-15", "electricity", "Feb invoice", 1000)])
    _, _, second = activity_ids(migrated, oid)
    rebind(client, hdr, second, org_factor(migrated, oid, 0.3))
    led = screen(client, hdr)["misstatement_ledger"]
    (dup,) = findings(client, hdr, "duplicate_row")[1]
    assert dup["estimated_effect_kg"] == pytest.approx(1000 * 0.3)
    assert led["accumulated_uncorrected_effect_kg"] == pytest.approx(300.0)
    assert led["materiality_kg"] == pytest.approx(275.0)
    assert led["exceeds_materiality"] is True
    res = run(client, hdr)
    assert res["total_co2e"] == pytest.approx(26000 * ELEC + 1000 * 0.3)
    assert any("misstatement of 300.0 kgCO2e exceeds" in b
               for b in statement(client, hdr, res["run"]["id"])["blockers"])


# --- UNC-07: one defect is accumulated once, however many checks describe it --------

@pytest.mark.parametrize("window", [("", ""), ("2025-01-01", "2025-01-31")])
def test_one_duplicated_invoice_is_one_misstatement_with_or_without_a_window(
        client, migrated, window):
    """25000 kWh of load and a 1000 kWh invoice uploaded twice: (25000 + 2000) x 0.2 =
    5400 kg, materiality 270 kg, one copy 200 kg. With a window the copies also overlap,
    and the overlap is the same copy counted twice, not a second one."""
    hdr, _ = org(client, f"U7 {window[0] or 'no window'}")
    upload(client, hdr, [("2025-03-15", "electricity", "Site A", 25000),
                         ("2025-02-05", "electricity", "Jan invoice", 1000, window),
                         ("2025-02-05", "electricity", "Jan invoice", 1000, window)])
    led = screen(client, hdr)["misstatement_ledger"]
    assert led["accumulated_uncorrected_effect_kg"] == pytest.approx(200.0)
    assert led["materiality_kg"] == pytest.approx(270.0)
    assert led["exceeds_materiality"] is False
    res = run(client, hdr)
    assert res["total_co2e"] == pytest.approx(27000 * ELEC)   # one extra copy, 200 kg
    assert not any("materiality" in b
                   for b in statement(client, hdr, res["run"]["id"])["blockers"])


def test_three_windowed_copies_are_one_defect_of_two_copies(client, migrated):
    """Three copies with one window: the duplicate finding names all three and costs two
    copies (2 x 200 = 400 kg). Each pair of copies also overlaps, and those findings stay
    on the register, but their cost is the same copies again: accumulating them as well
    gave 200 + 3 x 200 = 800 kg before the duplicate's own cost was corrected."""
    hdr, oid = org(client, "U7 three windowed copies")
    w = ("2025-01-01", "2025-01-31")
    upload(client, hdr, [("2025-03-15", "electricity", "Site A", 25000)]
           + [("2025-02-05", "electricity", "Jan invoice", 1000, w)] * 3)
    _, a, b, c = activity_ids(migrated, oid)
    led = screen(client, hdr)["misstatement_ledger"]
    _, live = findings(client, hdr)
    assert sorted((f["check_code"], tuple(f["related_activity_ids"])) for f in live) == [
        ("duplicate_row", (a, b, c)), ("overlapping_coverage_window", (a, b)),
        ("overlapping_coverage_window", (a, c)), ("overlapping_coverage_window", (b, c))]
    assert led["accumulated_uncorrected_effect_kg"] == pytest.approx(400.0)
    assert led["uncorrected_findings"] == 4
    assert led["materiality_kg"] == pytest.approx(28000 * ELEC * 0.05)     # 280 kg
    assert led["exceeds_materiality"] is True


def test_two_checks_naming_the_same_rows_are_accumulated_once(client, migrated):
    """The same January bill keyed twice, once in MWh: the rows overlap (overlapping
    window) and differ by 1000x (unit signature). Both findings name the same two rows,
    and either way the misstatement is the larger row, 1050 x 0.2 = 210 kg, not 420."""
    hdr, oid = org(client, "U7 two checks one pair")
    w = ("2025-01-01", "2025-01-31")
    upload(client, hdr, [("2025-02-05", "electricity", "Jan bill", 1050, w),
                         ("2025-02-06", "electricity", "Jan bill", 1.05, w)])
    ids = activity_ids(migrated, oid)
    led = screen(client, hdr)["misstatement_ledger"]
    _, live = findings(client, hdr)
    assert sorted((f["check_code"], tuple(f["related_activity_ids"])) for f in live) == [
        ("overlapping_coverage_window", tuple(ids)), ("unit_signature", tuple(ids))]
    assert all(f["estimated_effect_kg"] == pytest.approx(1050 * ELEC) for f in live)
    assert led["accumulated_uncorrected_effect_kg"] == pytest.approx(1050 * ELEC)
    assert led["uncorrected_findings"] == 2


def test_an_overlap_with_a_copy_is_the_originals_overlap_again(client, migrated):
    """A January bill uploaded twice (a, b) and another bill c whose window overlaps
    January. b is a copy of a, so b's overlap with c is a's overlap with c again: one
    defect, max(1000, 500) x 0.2 = 200 kg, beside the copy's own 200 kg. Counting both
    overlaps gave 600 kg against a materiality of 5% of (40000 + 2000 + 500) x 0.2 =
    425 kg, a blocker the figures do not carry; it is 400 kg."""
    hdr, oid = org(client, "U7 overlap with a copy")
    jan = ("2025-01-01", "2025-01-31")
    upload(client, hdr, [("2025-03-15", "electricity", "Site A", 40000),
                         ("2025-02-05", "electricity", "Jan bill", 1000, jan),
                         ("2025-02-05", "electricity", "Jan bill", 1000, jan),
                         ("2025-02-20", "electricity", "Jan bill", 500,
                          ("2025-01-15", "2025-02-14"))])
    _, a, b, c = activity_ids(migrated, oid)
    led = screen(client, hdr)["misstatement_ledger"]
    _, live = findings(client, hdr)
    assert sorted((f["check_code"], tuple(f["related_activity_ids"])) for f in live) == [
        ("duplicate_row", (a, b)), ("overlapping_coverage_window", (a, b)),
        ("overlapping_coverage_window", (a, c)), ("overlapping_coverage_window", (b, c))]
    assert led["accumulated_uncorrected_effect_kg"] == pytest.approx(400.0)
    assert led["materiality_kg"] == pytest.approx(425.0)
    assert led["exceeds_materiality"] is False
    res = run(client, hdr)
    assert res["total_co2e"] == pytest.approx(42500 * ELEC)
    assert not any("materiality" in b
                   for b in statement(client, hdr, res["run"]["id"])["blockers"])
