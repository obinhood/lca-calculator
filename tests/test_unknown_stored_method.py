"""A factor whose stored method is none of the four prices nothing, and says so.

A load refuses such a method now (ef_catalog/loaders/base). A row stored before keeps its
text, 'Economic' here, and was priced as average data. Measured on 5033bb75, with 1,000 USD
of 2025 spend on a factor of 0.5 kg/USD in 2020 money and no USD price index, and 1,000 kWh
of heat on a factor of 0.5 kg/kWh:

    spend_based   refused: 0 kg, one data error naming the missing index
    Economic      bound by the resolver itself (0.95), 500 kg of each, no error, the run
                  "complete", and 'economic' frozen on the line as its method

Whether 1,000 USD needs an inflation and an exchange rate is what the method would have
said. Derived by hand for the remedy: on an average-data factor of 0.4 kg/kWh the heat is
1,000 x 0.4 = 400 kg.
"""
import pytest

from app.models import ActivityRecord, EmissionFactor, EmissionLineItem
from app.services import calc_method, resolver
from tests.postgres_util import BACKENDS
from tests.report_gates_util import api, seeded  # noqa: F401  (fixtures)

HEAD = "category,subcategory,unit,value,geography,year,gwp_set,method_type,base_year\n"
LINES = {"USD": "software", "kWh": "process_heat"}


def _factor(api, unit, method, value=0.5, *, stored=None, version="2025.1", geography="GB"):
    """A factor's id: loaded, then holding `stored` as an earlier load would have left it."""
    out = api.load_factors(f"{HEAD}{LINES[unit]},,{unit},{value},{geography},2020,AR6,"
                           f"{method},2020\n", version)
    assert out["added"] == 1, out
    with api.Session() as db:
        f = db.query(EmissionFactor).order_by(EmissionFactor.id.desc()).first()
        if stored is not None:
            f.method_type = stored
            db.commit()
        return f.id


def _line(api, unit, name="Buyer"):
    o = api.org(name)
    o.upload([("2025-06-15", LINES[unit], "", "bought", 1000, unit, "GB")])
    [a] = o.ok(o.get("/activities"))["items"]
    return o, a


def _run(o):
    """The run's status, its total, its data errors and what it says of each line left out."""
    body = o.ok(o.post("/calculate/run"))
    s = o.ok(o.get("/results/summary", run_id=body["run"]["id"]))
    return (body["run"]["status"], s["total_co2e"], s["coverage"]["data_errors"],
            {e["activity_id"]: e["error"] for e in body["exclusions"]})


@pytest.mark.parametrize("unit", list(LINES))
def test_a_line_already_bound_to_one_is_left_out_with_a_remedy_that_works(api, unit):  # noqa: F811
    bad = _factor(api, unit, "average_data", stored="average_data")
    o, a = _line(api, unit)
    assert (a["factor_id"], a["mapping_status"]) == (bad, "auto")
    filed = o.run()
    with api.Session() as db:           # stored so, and bound, before a load refused it
        db.get(EmissionFactor, bad).method_type = "Economic"
        db.commit()
    was = o.ok(o.get("/assurance/evidence_pack", run_id=filed))

    status, total, errors, why = _run(o)
    assert (status, total, errors) == ("complete_with_exclusions", 0.0, 1)       # was complete, 500.0, 0
    said = why[a["id"]]
    assert f"factor {bad} states its calculation method as 'Economic'" in said
    assert f"POST /mappings/{a['id']}/override?factor_id=" in said
    # The run filed while it was priced keeps its figure and its stamp.
    s = o.ok(o.get("/results/summary", run_id=filed))
    assert s["total_co2e"] == pytest.approx(500.0)
    now = o.ok(o.get("/assurance/evidence_pack", run_id=filed))
    assert now["pack"]["content_hash"] == was["pack"]["content_hash"]

    # The remedy it prints, with a factor of each method it names.
    for i, method in enumerate(calc_method.METHODS):
        assert method in said
        if method == calc_method.SPEND_BASED:
            continue                    # no USD index here: refused for that, as it should be
        good = _factor(api, unit, method, 0.4, version=f"2026.{i}", geography="FR")
        out = o.ok(o.post(f"/mappings/{a['id']}/override", factor_id=good))
        assert out["warnings"] == []
        assert _run(o) == ("complete", pytest.approx(400.0), 0, {})


@pytest.mark.parametrize("unit", list(LINES))
def test_an_override_to_one_says_what_the_run_will(api, unit):  # noqa: F811
    good = _factor(api, unit, "average_data", 0.4)
    o, a = _line(api, unit)
    assert a["factor_id"] == good
    bad = _factor(api, unit, "average_data", version="2026.1", geography="FR",
                  stored="Economic")
    out = o.ok(o.post(f"/mappings/{a['id']}/override", factor_id=bad))
    assert out["warnings"] == [_run(o)[3][a["id"]]] != [None]
    assert "'Economic'" in out["warnings"][0]
    # A request over many lines says it of each, as it does of a supplier's rate.
    out = o.ok(o.post("/activities/scope", scope="3", activity_ids=str(a["id"])))
    assert (out["activities_warned"], len(out["warnings"])) == (1, 1)


def test_an_approval_of_one_suggested_earlier_says_it(api):  # noqa: F811
    bad = _factor(api, "kWh", "average_data", geography="FR")
    o, a = _line(api, "kWh")
    assert (a["mapping_status"], a["suggested_factor_id"]) == ("needs_review", bad)
    with api.Session() as db:
        db.get(EmissionFactor, bad).method_type = "Economic"
        db.commit()
    out = o.ok(o.post(f"/mappings/{a['id']}/approve"))
    assert out["warnings"] == [_run(o)[3][a["id"]]]


@pytest.mark.parametrize("unit", list(LINES))
def test_the_resolver_offers_none_and_binds_the_factor_with_a_method(api, unit):  # noqa: F811
    """It was bound alone, and beside a Global factor with a method. Alone it now leaves the
    line unmapped, which the run counts and shows."""
    _factor(api, unit, "average_data", stored="Economic", version="2026.1")
    o, a = _line(api, unit)
    assert (a["factor_id"], a["suggested_factor_id"]) == (None, None)
    assert a["mapping_status"] == "unmapped"
    s = o.ok(o.get("/results/summary", run_id=o.run()))
    assert (s["partial"], s["partial_reasons"]) == (True, {"unmapped": 1})
    known = _factor(api, unit, "average_data", 0.4, geography="Global")
    o, a = _line(api, unit, "Second buyer")
    assert (a["factor_id"], a["mapping_basis"]) == (known, "global_year_fallback")


@pytest.mark.parametrize("backend", BACKENDS)
def test_no_tier_offers_an_unknown_method_on_either_database(backend, tmp_path, request):
    from sqlalchemy.orm import sessionmaker

    from app.database import _make_engine
    from app.models import Base
    if backend == "sqlite":
        engine = _make_engine(f"sqlite:///{tmp_path / 'm.db'}")
        Base.metadata.create_all(engine)
    else:
        engine = request.getfixturevalue("postgres_engine")

    def factor(category, method):
        return EmissionFactor(source="X", version="1", geography="GB", year=2025,
                              category=category, subcategory="grade a", unit="kg",
                              gwp_set="AR6", value=1.0, method_type=method)

    def proposed(category, subcategory, geo):
        with sessionmaker(bind=engine)() as db:
            return resolver.propose_mapping(db, category, subcategory, None, geo, unit="kg",
                                            activity_year=2025)
    with sessionmaker(bind=engine)() as db:
        db.add_all([factor("odd", "Economic"), factor("plain", "Average-Data"),
                    factor("unsaid", None)])
        db.commit()
    # exact, fuzzy subcategory, category and geography, category alone
    asked = [("grade a", "GB"), ("Grade-A ", "GB"), ("", "GB"), ("", "FR")]
    assert [proposed("odd", *q) for q in asked] == [None] * 4
    # CONTROL: another spelling, and no method at all, are average data in every tier.
    for category in ("plain", "unsaid"):
        assert all(proposed(category, *q) is not None for q in asked)
    if backend == "sqlite":
        engine.dispose()


def test_the_line_items_of_the_refused_run_hold_nothing_of_it(api):  # noqa: F811
    bad = _factor(api, "kWh", "average_data")
    o, a = _line(api, "kWh")
    with api.Session() as db:
        db.get(EmissionFactor, bad).method_type = "Economic"
        db.commit()
    run = o.run()
    with api.Session() as db:
        assert db.query(EmissionLineItem).filter_by(run_id=run).count() == 0
        assert db.get(ActivityRecord, a["id"]).factor_id == bad     # the binding is left to them
