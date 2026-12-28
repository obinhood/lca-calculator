"""A factor's calculation method means the same however its publisher spells it.

The loader stored `method_type` as given and the engine compared it with its own spelling,
so 'Spend_Based' was priced as if it were not spend. Measured on 4588278c with 1,000 USD of
2025 spend on a factor of 0.5 kg/USD in 2020 money and no USD price index:

    spend_based          refused: 0 kg, 1 data error naming the index
    Spend_Based          500 kg, 0 errors
    Supplier_Specific    data quality 2.0 (supplier_specific 1.2), primary data 0%
    weird                loaded, 500 kg, treated as a default

Derived by hand, once the index is there (2020 = 100, 2025 = 125): 1,000 USD of 2025 money
is 1,000 x 100 / 125 = 800 USD of 2020 money, and 800 x 0.5 = 400 kg.
"""
import json

import pytest

from app.models import EmissionFactor, EmissionLineItem
from app.services import calc_method, dq, resolver
from tests.postgres_util import BACKENDS
from tests.report_gates_util import ADMIN, api, seeded  # noqa: F401  (fixtures)

_HEAD = "category,subcategory,unit,value,geography,year,gwp_set,method_type,base_year\n"
SPELLINGS = {"spend_based": ["Spend_Based", " SPEND_BASED ", "spend-based", "Spend based"],
             "supplier_specific": ["Supplier_Specific", "Supplier-specific"],
             "hybrid": ["Hybrid"], "average_data": ["Average-data", ""]}
_ALL = [(m, s) for m, texts in SPELLINGS.items() for s in (m, *texts)]


def _load(api, method, unit="USD", category="software", base_year=2020):
    return api.load_factors(f"{_HEAD}{category},,{unit},0.5,GB,2025,AR6,{method},{base_year}\n")


def _store(api, factor_id, method):
    """The method as an earlier load stored it: the text the file gave."""
    with api.Session() as db:
        db.get(EmissionFactor, factor_id).method_type = method
        db.commit()


def _factor(api):
    with api.Session() as db:
        f = db.query(EmissionFactor).filter(EmissionFactor.source == "TEST_LOADER").one()
        return f.id, f.method_type


def _spend(api, unit="USD", category="software"):
    org = api.org("Buyer")
    org.upload([("2025-06-15", category, "", "bought", 1000, unit, "GB")])
    return org


def _result(org):
    run = org.run()
    s = org.ok(org.get("/results/summary", run_id=run))
    return s["total_co2e"], s["coverage"]["data_errors"], s, run


def _index(api, year, value):
    r = api.c.post("/reference/price_indices", headers={"X-Admin-Key": ADMIN},
                   params={"currency": "USD", "year": year, "index_value": value})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("stored_by", ["this load", "an earlier load"])
@pytest.mark.parametrize("text", SPELLINGS["spend_based"])
def test_spend_is_aligned_however_the_method_is_spelled(api, text, stored_by):  # noqa: F811
    assert _load(api, text)["added"] == 1
    fid, stored = _factor(api)
    assert stored == "spend_based"
    if stored_by == "an earlier load":
        _store(api, fid, text)
    org = _spend(api)
    total, errors, _s, _run = _result(org)
    assert (total, errors) == (0.0, 1)                  # was 500 kg and no error
    _index(api, 2020, 100.0)
    _index(api, 2025, 125.0)
    total, errors, s, _run = _result(org)
    assert (total, errors) == (pytest.approx(400.0), 0)
    assert s["method_split"]["co2e_by_method"] == {"spend_based": pytest.approx(400.0)}
    assert s["method_split"]["spend_based_share_pct"] == 100.0
    # The row an earlier load stored is evidence: read, never rewritten.
    assert _factor(api)[1] == (text if stored_by == "an earlier load" else "spend_based")


@pytest.mark.parametrize("stored_by", ["this load", "an earlier load"])
@pytest.mark.parametrize("text", SPELLINGS["supplier_specific"])
def test_supplier_data_scores_and_counts_as_supplier_data(api, text, stored_by):  # noqa: F811
    """The factor matches the line in year, place and technology (1 each) and publishes no
    gas breakdown (completeness 2). A supplier's own figure is reliability 1: (1+2+1+1+1)/5 =
    1.2. As a method the table does not know it was 5, and the line scored 2.0."""
    _load(api, text, unit="kg")
    if stored_by == "an earlier load":
        _store(api, _factor(api)[0], text)
    total, errors, s, run = _result(_spend(api, unit="kg"))
    assert (total, errors) == (pytest.approx(500.0), 0)
    assert s["method_split"]["primary_data_share_pct"] == 100.0             # was 0.0
    assert s["method_split"]["co2e_by_method"] == {"supplier_specific": pytest.approx(500.0)}
    with api.Session() as db:
        d = json.loads(db.query(EmissionLineItem.details).filter_by(run_id=run).scalar())
    assert d["method_type"] == "supplier_specific"
    assert d["data_quality"]["indicators"]["reliability"] == 1
    assert d["data_quality"]["overall"] == 1.2


def test_a_filed_run_that_froze_the_publishers_spelling_counts_its_primary_data(api):  # noqa: F811
    """The run froze 'Supplier_Specific', and its 500 kg is a supplier's figure whatever the
    case: 0% primary was wrong, in the summary and in the Scope 3 category alike."""
    _load(api, "supplier_specific", unit="kg")
    org = _spend(api, unit="kg")
    org.ok(org.post("/activities/ghgp-categories", category="software", ghgp_category=1))
    period = org.period()
    org.screen(period, included=(1,))
    run = org.run(period)
    with api.Session() as db:
        li = db.query(EmissionLineItem).filter_by(run_id=run).one()
        li.details = json.dumps({**json.loads(li.details), "method_type": "Supplier_Specific"})
        db.commit()
    s = org.ok(org.get("/results/summary", run_id=run))
    assert s["method_split"]["primary_data_share_pct"] == 100.0
    assert s["method_split"]["co2e_by_method"] == {"supplier_specific": pytest.approx(500.0)}
    c1 = org.report("scope3_inventory", run_id=run)["scope3"]["categories"]["1"]
    assert c1["primary_data_pct"] == 100.0
    assert c1["method_mix_kg"] == {"supplier_specific": pytest.approx(500.0)}


@pytest.mark.parametrize("read_as, frozen, shares", [
    ("supplier_specific", "Supplier_Specific", (100.0, 0.0)),       # was (0.0, 0.0)
    ("spend_based", "Spend-Based", (0.0, 100.0)),                   # was (0.0, 0.0)
    ("average_data", "Average_Data", (0.0, 0.0)),                   # in neither, then and now
    ("average_data", "average_data", (0.0, 0.0)),
])
def test_a_pack_whose_shares_moved_is_filed_under_a_stamp_of_its_own(  # noqa: F811
        api, read_as, frozen, shares):
    """The shares are inside content_hash. Counting a line that 'Supplier_Specific' had left
    out moved the hash of a filed run under the evp-v13 stamp it was filed with, which reads
    as a pack of another run. The pack names the spelling and carries evp-v15; a run whose
    shares did not move keeps its stamp and gains no key."""
    _load(api, "average_data", unit="kg")
    org = _spend(api, unit="kg")
    run = org.run()
    was = org.ok(org.get("/assurance/evidence_pack", run_id=run))
    assert was["pack"]["pack_version"] == "evp-v13"
    with api.Session() as db:
        li = db.query(EmissionLineItem).filter_by(run_id=run, method="location").one()
        li.details = json.dumps({**json.loads(li.details), "method_type": frozen})
        db.commit()
    split = org.ok(org.get("/results/summary", run_id=run))["method_split"]
    assert (split["primary_data_share_pct"], split["spend_based_share_pct"]) == shares
    pack = org.ok(org.get("/assurance/evidence_pack", run_id=run))
    section = pack["sections"]["8_data_quality_and_uncertainty"]
    if any(shares):
        assert split["method_types_reread"] == {frozen: read_as}
        assert section["method_types_reread"] == {frozen: read_as}
        assert pack["pack"]["pack_version"] == "evp-v15"
    else:
        assert "method_types_reread" not in split and "method_types_reread" not in section
        assert pack["pack"]["pack_version"] == "evp-v13"
        assert pack["pack"]["content_hash"] == was["pack"]["content_hash"]


def test_a_respelled_line_too_small_to_move_a_share_leaves_the_filed_stamp(api):  # noqa: F811
    """0.0005 kg of 'Spend_Based' beside 500 kg: 0.0001% of the run, and both shares are
    published as 0.0 with the line and without it. Nothing the pack states changed, so it
    keeps the stamp and the hash it was filed with."""
    _load(api, "average_data", unit="kg")
    org = _spend(api, unit="kg")
    org.upload([("2025-06-01", "software", "", "tiny", 0.001, "kg", "GB")])
    run = org.run()
    was = org.ok(org.get("/assurance/evidence_pack", run_id=run))
    with api.Session() as db:
        lines = db.query(EmissionLineItem).filter_by(run_id=run, method="location").all()
        assert sorted(li.co2e for li in lines) == [pytest.approx(0.0005), pytest.approx(500.0)]
        tiny = min(lines, key=lambda li: li.co2e)
        tiny.details = json.dumps({**json.loads(tiny.details), "method_type": "Spend_Based"})
        db.commit()
    split = org.ok(org.get("/results/summary", run_id=run))["method_split"]
    assert split["co2e_by_method"]["spend_based"] == pytest.approx(0.0005)      # it is read
    assert split["spend_based_share_pct"] == 0.0 and "method_types_reread" not in split
    now = org.ok(org.get("/assurance/evidence_pack", run_id=run))["pack"]
    assert now["pack_version"] == was["pack"]["pack_version"] == "evp-v13"
    assert now["content_hash"] == was["pack"]["content_hash"]


@pytest.mark.parametrize("text", ["weird", "aggregator", "fuel_based"])
def test_a_method_the_engine_does_not_know_is_refused_with_the_ones_it_does(api, text):  # noqa: F811
    out = _load(api, text)
    assert (out["added"], out["skipped"]) == (0, 1)
    [why] = out["skip_reasons"]
    assert repr(text) in why and "software/- GB USD" in why
    # Each method the message names is one a load accepts.
    named = why.split("one of ")[1].rstrip(".").split(", ")
    assert named == list(calc_method.METHODS)
    for i, method in enumerate(named):
        assert _load(api, method, category=f"c{i}")["added"] == 1, method


def test_one_vocabulary():
    """Every table keyed on a method names the same four."""
    from app.ef_catalog.loaders.base import FactorRow
    from app.ef_catalog.registry import EF_DATABASES
    assert set(dq._METHOD_RELIABILITY) == set(calc_method.METHODS)
    assert sorted(resolver.METHOD_RANK, key=resolver.METHOD_RANK.get) == \
        list(calc_method.METHODS)
    assert FactorRow(category="a", subcategory="", unit="kg",
                     value=1.0).method_type in calc_method.METHODS
    # 'aggregator' describes a service that resells other publishers' factors, not a method.
    assert {d["method_type"] for d in EF_DATABASES.values()} - set(calc_method.METHODS) == \
        {"aggregator"}


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_query_reads_the_method_as_python_does(backend, tmp_path, request):
    """`method_sql` and `method_of` give one answer for every stored text, on both
    databases, and a spend factor stored in another case is still a spend candidate."""
    from sqlalchemy.orm import sessionmaker

    from app.database import _make_engine
    from app.models import Base
    from app.services.crosswalk import _factor_values, effective_resolution
    if backend == "sqlite":
        engine = _make_engine(f"sqlite:///{tmp_path / 'm.db'}")
        Base.metadata.create_all(engine)
    else:
        engine = request.getfixturevalue("postgres_engine")
    texts = [s for _m, s in _ALL] + [None, "weird"]
    with sessionmaker(bind=engine)() as db:
        db.add_all([EmissionFactor(source="NAICS", version="1", geography="GB", year=2025,
                                   category="spend", subcategory=f"{i}", unit="USD",
                                   gwp_set="AR6", value=1.0 + i, method_type=t)
                    for i, t in enumerate(texts)])
        db.commit()
        rows = db.query(EmissionFactor.method_type, calc_method.method_sql()).all()
        assert len(rows) == len(texts)
        for stored, read in rows:
            assert read == calc_method.method_of(stored), stored
        assert dict(rows)["Spend based"] == "spend_based"
        spend = [i for i, t in enumerate(texts) if calc_method.method_of(t) == "spend_based"]
        assert len(spend) == 5
        assert sorted(_factor_values(db, "NAICS", [str(i) for i in range(len(texts))])) == \
            [1.0 + i for i in spend]
        assert effective_resolution(db, "NAICS")["codes"] == 5
    if backend == "sqlite":
        engine.dispose()


def test_spend_in_another_currency_still_finds_the_factor(api):  # noqa: F811
    """EUR spend and a USD factor bind only because the factor is spend-based (CC-09). A row
    stored as 'Spend_Based' lost that and the line went unmapped."""
    _load(api, "spend_based")
    fid, _ = _factor(api)
    _store(api, fid, "Spend_Based")
    org = _spend(api, unit="EUR")
    [a] = org.ok(org.get("/activities"))["items"]
    assert a["factor_id"] == fid, a


@pytest.mark.parametrize("method,text", _ALL)
def test_the_reading(method, text):
    assert calc_method.method_of(text) == method
