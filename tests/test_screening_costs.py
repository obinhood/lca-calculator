"""The screening register costs each defect once, and names the row that carries it.

Driven through the real routes over the real migration (tests/screening_env.py), with
round factor values (electricity 0.2 kg/kWh) so each expected figure is arithmetic
written beside it. ISAE 3410 para 51(b) and ISSA 5000 para 161 accumulate the
misstatement the figures carry: n copies of one invoice overstate them by n - 1 copies,
and one duplicated invoice is one misstatement however many checks describe it.
"""
import pytest

from app.services.screening import finding_key
from tests.screening_env import (  # noqa: F401  (fixtures)
    ELEC, activity_ids, client, dispose, findings, migrated, org, run, screen, statement,
    upload,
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
    ("gas", [3600, 3700, 1.0], 2, 0, "kWh<->GJ"),           # 3600/1 exact; 3700/1 is 2.8% off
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
