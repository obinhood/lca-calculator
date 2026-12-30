"""A scope declaration names the lines left on a factor the mapping would not bind now.

A Global factor binds by itself to a GB line outside Scope 2, and for Scope 2, where the
rate is the local grid's, the resolver only suggests it for a person to review. Measured on
7a2f7128: 1,000 kWh in GB, bound as Scope 3 to a Global factor of 0.5 kg/kWh and then
declared Scope 2, answered `warnings: []`, stayed bound and priced 1,000 x 0.5 = 500 kg. The
review was skipped and nothing said so.

What is asked is whether the resolver would bind the factor the line HOLDS, not whether it
would pick the same one from today's catalogue. Those differ, and the second is not the
declaration's to report. Measured, with the line on the GB average for its own year:

    a supplier's 0.02 kg/kWh is in the catalogue, declared 3   it would pick the supplier's
                                                               rate: 20 kg in place of 170
    next year's edition has loaded, declared 2 or 3            it would price a 2025 line
                                                               with the 2026 factor

The remedies' figures: 1,000 kWh at the Global 0.5 is 500 kg, at the GB 0.17 is 170 kg, and
at the GB 0.2 of 2025 is 200 kg.
"""
import re

import pytest
from sqlalchemy import event

from app.models import ActivityRecord, MappingAuditEvent
from app.services.resolver import AUTO_BIND_THRESHOLD, CONFIDENCE
from tests.resolver_util import live, live_both, migrated  # noqa: F401  (fixtures)

LINE = "{0}-02-01,{1},{2},{3},1000,kWh,{4}"


def _line(description, category="plant_power", *, year=2026, subcategory="", geo="GB"):
    return LINE.format(year, category, subcategory, description, geo)


def _declare(live, hdr, scope, *descriptions):
    ids = ",".join(str(live.row(d)["id"]) for d in descriptions)
    said = live.post(hdr, "/activities/scope", scope=scope, activity_ids=ids)
    assert said["activity_ids"] == [int(i) for i in ids.split(",")]
    return said["warnings"], said["activities_warned"]


def _printed_calls(warning):
    """Each call the text prints, whole: nothing in it is filled in by the test."""
    return re.findall(r"POST (/mappings/\d+/override\?factor_id=\d+)", warning)


def _total(live, hdr):
    body = live.run(hdr)
    assert body["exclusions"] == []
    return pytest.approx(body["total_co2e"])


def test_a_global_factor_bound_as_scope_3_is_named_and_the_printed_call_confirms_it(
        live_both):  # noqa: F811
    live = live_both                                                          # noqa: F811
    hdr, _ = live.org("Declared")
    world = live.factor("plant_power", 0.5, geography="Global", year=2026)
    live.upload(hdr, _line("bill"))
    bound = live.row("bill")
    assert (bound["factor_id"], bound["status"], bound["basis"]) == (world, "auto", "exact_global")
    assert _declare(live, hdr, "3", "bill") == ([], 0)          # CONTROL: it binds for Scope 3

    warnings, count = _declare(live, hdr, "2", "bill")
    assert (len(warnings), count) == (1, 1)
    [warning] = warnings
    assert warning.startswith(f"activity {bound['id']}: factor {world} (Global) was bound "
                              f"automatically and no one has reviewed it")
    assert "a grid's rate depends on where it is" in warning
    # Said, not done: the binding, its basis and the journal are as the upload left them.
    assert live.row("bill") == bound
    with live.Session() as db:
        assert [e.action for e in db.query(MappingAuditEvent)] == ["auto_mapped"]
    assert _total(live, hdr) == 500.0

    [call] = _printed_calls(warning)
    assert live.post(hdr, call)["warnings"] == []
    assert live.row("bill")["status"] == "overridden"
    assert _total(live, hdr) == 500.0
    assert _declare(live, hdr, "2", "bill") == ([], 0)          # a person's decision now


def test_where_the_mapping_would_bind_another_factor_the_printed_call_binds_it(
        live_both):  # noqa: F811
    """GB factors of two years have loaded since. Each line is told the one of its own
    year, so the two together are 200 + 170 = 370 kg, not the 1,000 they were priced at."""
    live = live_both                                                          # noqa: F811
    hdr, _ = live.org("Loaded since")
    live.factor("plant_power", 0.5, geography="Global", year=2026)
    live.upload(hdr, _line("this year"), _line("last year", year=2025))
    live.factor("plant_power", 0.17, year=2026)
    live.factor("plant_power", 0.2, year=2025)
    warnings, count = _declare(live, hdr, "2", "this year", "last year")
    assert (len(warnings), count) == (2, 2)
    assert _total(live, hdr) == 1000.0
    for warning in warnings:
        [call] = _printed_calls(warning)
        live.post(hdr, call)
    assert _total(live, hdr) == 370.0
    assert _declare(live, hdr, "2", "this year", "last year") == ([], 0)


def test_clearing_a_declaration_is_judged_on_the_scope_the_category_gives(live):  # noqa: F811
    """'power' is Scope 2 by rule, 'plant_power' is not. Both are bound to a Global factor
    as declared Scope 3; clearing the declaration skips a review for the first alone."""
    hdr, _ = live.org("Unset")
    live.upload(hdr, _line("by rule", "power"), _line("assumed"))
    _declare(live, hdr, "3", "by rule", "assumed")
    for category in ("power", "plant_power"):
        live.factor(category, 0.5, geography="Global", year=2026)
    live.upload(hdr, _line("the pass is over every line", "water"))
    assert {live.row(d)["basis"] for d in ("by rule", "assumed")} == {"exact_global"}
    warnings, count = _declare(live, hdr, "unset", "by rule", "assumed")
    assert count == 1
    assert warnings[0].startswith(f"activity {live.row('by rule')['id']}: ")
    assert "Scope 2 line" in warnings[0]


def test_a_line_on_a_factor_the_mapping_may_still_bind_is_not_named(live):  # noqa: F811
    """The two cases of the module docstring. Both stay at the average for their own year
    and place, 170 kg, whichever way they are declared."""
    hdr, _ = live.org("Outranked")
    average = live.factor("electricity", 0.17, year=2026)
    live.factor("electricity", 0.02, year=2026, method="supplier_specific")
    live.upload(hdr, _line("bill", "electricity"))
    assert live.row("bill")["factor_id"] == average
    for scope in ("3", "2", "unset"):
        assert _declare(live, hdr, scope, "bill") == ([], 0), scope
        assert _total(live, hdr) == 170.0

    hdr, _ = live.org("Next year")
    edition = live.factor("site_power", 0.17, year=2025)
    live.upload(hdr, _line("dated", "site_power", year=2025))
    live.factor("site_power", 0.15, year=2026, supersedes_id=edition)
    for scope in ("3", "2", "unset"):
        assert _declare(live, hdr, scope, "dated") == ([], 0), scope
        assert _total(live, hdr) == 170.0
    assert (live.row("bill")["factor_id"], live.row("dated")["factor_id"]) == (average, edition)


def test_a_persons_decision_is_not_questioned_and_a_refused_line_is_named_once(live):  # noqa: F811
    hdr, _ = live.org("Decided")
    world = live.factor("plant_power", 0.5, geography="Global", year=2026)
    hybrid = live.factor("utility_supply", 0.02, geography="Global", year=2026, method="hybrid")
    live.factor("elsewhere", 0.3, geography="FR", year=2026)
    live.upload(hdr, _line("automatic"), _line("overridden"), _line("approved", "elsewhere"),
                _line("suggested", "elsewhere"), _line("refused", "utility_supply"),
                _line("no place", geo="Global"))
    live.post(hdr, f"/mappings/{live.row('overridden')['id']}/override", factor_id=world)
    live.post(hdr, f"/mappings/{live.row('approved')['id']}/approve")
    assert (live.row("refused")["factor_id"], live.row("refused")["status"]) == (hybrid, "auto")
    assert live.row("suggested")["status"] == "needs_review"
    warnings, count = _declare(live, hdr, "2", "automatic", "overridden", "approved",
                               "suggested", "refused", "no place")
    said = {w.split(":")[0]: w for w in warnings}
    assert (len(warnings), count) == (2, 2)
    assert set(said) == {f"activity {live.row(d)['id']}" for d in ("automatic", "refused")}
    assert "states a hybrid rate" in said[f"activity {live.row('refused')['id']}"]


def test_lines_of_one_request_are_each_judged_on_their_own_scope(live):  # noqa: F811
    from app.services.mapping_decision import bulk_binding_warnings
    hdr, _ = live.org("Mixed")
    live.factor("plant_power", 0.5, geography="Global", year=2026)
    live.upload(hdr, _line("three"), _line("two"))
    with live.Session() as db:
        three, two = db.query(ActivityRecord).order_by(ActivityRecord.id)
        three.scope, two.scope = "3", "2"
        said = bulk_binding_warnings(db, [three, two])
        assert said["activities_warned"] == 1
        assert said["warnings"][0].startswith(f"activity {two.id}: ")


def _statements(live, call):
    engine, seen = live.Session.kw["bind"], []

    def count(conn, cursor, statement, params, context, executemany):
        seen.append(statement)
    event.listen(engine, "before_cursor_execute", count)
    try:
        return call(), seen
    finally:
        event.remove(engine, "before_cursor_execute", count)


def test_the_count_is_exact_and_the_queries_do_not_grow_with_the_lines(live_both):  # noqa: F811
    """60 lines and 600, each past the 50 that are named, and each line with a description
    of its own, as a real file's have. The route read every line back after its commit, one
    query a line, to list ids it already had. Every question is asked before the write, which
    on SQLite keeps every other writer waiting until the commit."""
    live = live_both                                                          # noqa: F811
    hdr, _ = live.org("Bulk")
    for category in ("plant_power", "mill_power"):
        live.factor(category, 0.5, geography="Global", year=2026)
    live.upload(hdr, *[_line(f"a{i}") for i in range(60)])
    live.upload(hdr, *[_line(f"b{i}", "mill_power") for i in range(600)])
    sent = {}
    for category, lines in (("plant_power", 60), ("mill_power", 600)):
        said, seen = _statements(live, lambda: live.post(
            hdr, "/activities/scope", scope="2", category=category))
        sent[lines] = len(seen)
        assert [s.split()[0] for s in seen].index("UPDATE") == len(seen) - 1
        assert (said["activities_updated"], said["activities_warned"]) == (lines, lines)
        assert len(said["warnings"]) == 50
        with live.Session() as db:
            ids = [a.id for a in db.query(ActivityRecord).filter(
                ActivityRecord.category == category).order_by(ActivityRecord.id)]
        assert sorted(said["activity_ids"]) == ids
        assert [w.split(":")[0] for w in said["warnings"]] == [f"activity {i}" for i in ids[:50]]
    assert sent[600] == sent[60], sent


def test_no_tier_a_description_can_lead_to_binds_by_itself():
    """Lines alike in all but their description are asked about once
    (mapping_decision._unreviewed). That holds while a description can only lead to a
    suggestion."""
    for tier in ("fuzzy_subcategory", "category_geo", "category_only", "vintage_fallback",
                 "supplier_footprint"):
        assert CONFIDENCE[tier] < AUTO_BIND_THRESHOLD, tier
