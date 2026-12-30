"""Migration 9b3e5d7c1a2f: the certificates, grid rates and deliverability links already
stored hold to the rule the writers now keep, one row whatever the spelling.

Each test runs the real chain with `alembic` in a subprocess, on an empty SQLite file and
on an empty PostgreSQL database of its own (tests/postgres_util.py): upgraded to the
revision before, seeded with SQL, then upgraded to this one. On main (a0c23bb) there is
no such revision, and the upgrade to it fails.
"""
import unicodedata

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.database import _make_engine
from tests.postgres_util import BACKENDS
from tests.test_hourly_load_uniqueness import _alembic

MIGRATION, PREVIOUS = "9b3e5d7c1a2f", "91a6b71f09e4"
INDEX = "uq_gc_issuer_lower_ref"
H0, H1 = "2027-01-01T00:00:00", "2027-01-01T01:00:00"

# id, organisation, issuer, reference, region, retired for period. 2 and 3 are 1 again
# once stripped and the issuer's case ignored: 2 this organisation's, 3 another's, and
# retired. 4 is another certificate (a reference keeps its case); 5 is stored with
# spaces; 6 has a blank reference and region, which the upgrade cannot mend.
_CERTIFICATES = [
    (1, 1, "EnergyTagCo", "GC-0001", "GB", None),
    (2, 1, "energytagco ", "GC-0001", "gb", None),
    (3, 2, "ENERGYTAGCO", " GC-0001", "GB", 2),
    (4, 1, "EnergyTagCo", "gc-0001", "GB", None),
    (5, 1, " Other ", " X-1 ", " fr ", None),
    (6, 1, "EnergyTagCo", "   ", "", None),
]
# id, region, source, version, residual. 11 is 10 again under another spelling; 12 is
# another version and 13 another region, both kept.
_RATES = [(10, "GB", "FEED", "1", 0.3), (11, "gb", "FEED", "1", 0.9),
          (12, " GB ", "FEED", "2", 0.5), (13, "de", "FEED", "1", 0.2)]
# id, organisation, from, to, basis. 21 is 20 again; 22 is another organisation's; 23
# comes from a blank region.
_LINKS = [(20, 1, "FR", "GB", "interconnector"), (21, 1, "fr", " gb", "single_bidding_zone"),
          (22, 2, "fr", "gb", "interconnector"), (23, 1, " ", "GB", "declared")]


@pytest.fixture(params=BACKENDS)
def database_url(request, tmp_path):
    if request.param == "sqlite":
        return f"sqlite:///{tmp_path / 'spellings.db'}"
    return request.getfixturevalue("empty_postgres_url")


def _seed(url):
    engine = _make_engine(url)
    try:
        with engine.begin() as c:
            c.execute(text("INSERT INTO organisations (id, name) VALUES (1, 'A'), (2, 'B')"))
            c.execute(text(
                "INSERT INTO reporting_periods (id, organisation_id, label, start_date, "
                "end_date) VALUES (1, 1, 'D1', '2027-01-01', '2027-01-01'), "
                "(2, 2, 'D1', '2027-01-01', '2027-01-01')"))
            c.execute(text(
                "INSERT INTO granular_certificates (id, organisation_id, issuer, "
                "certificate_ref, production_start, production_end, kwh, technology, "
                "grid_region, kg_co2e_per_kwh, retired_for_period_id, retired_at, "
                "created_at) VALUES (:id, :org, :issuer, :ref, :s, :e, 100.0, 'wind', "
                ":region, 0.0, :period, CASE WHEN :period IS NULL THEN NULL ELSE "
                "'2027-02-01' END, '2026-06-01')"),
                [dict(zip(("id", "org", "issuer", "ref", "region", "period"), r),
                      s=H0, e=H1) for r in _CERTIFICATES])
            c.execute(text(
                "INSERT INTO hourly_grid_intensities (id, grid_region, hour_start, "
                "kg_co2e_per_kwh_average, kg_co2e_per_kwh_residual, source, version) "
                "VALUES (:id, :region, :h, 0.2, :residual, :source, :version)"),
                [dict(zip(("id", "region", "source", "version", "residual"), r), h=H0)
                 for r in _RATES])
            c.execute(text(
                "INSERT INTO deliverability_links (id, organisation_id, from_region, "
                "to_region, basis) VALUES (:id, :org, :frm, :to, :basis)"),
                [dict(zip(("id", "org", "frm", "to", "basis"), r)) for r in _LINKS])
    finally:
        engine.dispose()


def _read(url, query):
    engine = _make_engine(url)
    try:
        with engine.connect() as c:
            return [tuple(r) for r in c.execute(text(query))]
    finally:
        engine.dispose()


def _index(url):
    """The index as the database holds it, or None."""
    sqlite = url.startswith("sqlite")
    rows = _read(url, f"SELECT sql FROM sqlite_master WHERE name = '{INDEX}'" if sqlite
                 else f"SELECT indexdef FROM pg_indexes WHERE indexname = '{INDEX}'")
    return " ".join(rows[0][0].split()) if rows else None


def _tables(url):
    sqlite = url.startswith("sqlite")
    return {r[0] for r in _read(url, "SELECT name FROM sqlite_master WHERE type = 'table'"
                                if sqlite else "SELECT tablename FROM pg_tables WHERE "
                                               "schemaname = 'public'")}


def test_the_upgrade_keeps_the_earliest_of_each_and_reports_the_others(database_url):
    _alembic(database_url, "upgrade", PREVIOUS)
    _seed(database_url)
    said = " ".join(_alembic(database_url, "upgrade", MIGRATION).split())

    assert _read(database_url, "SELECT id, organisation_id, issuer, certificate_ref, "
                               "grid_region, retired_for_period_id FROM "
                               "granular_certificates ORDER BY id") == [
        (1, 1, "EnergyTagCo", "GC-0001", "GB", None),
        (4, 1, "EnergyTagCo", "gc-0001", "GB", None),
        (5, 1, "Other", "X-1", "FR", None),
        (6, 1, "EnergyTagCo", "", "", None)]
    withdrawn = _read(database_url, "SELECT organisation_id, certificate_id, issuer, "
                                    "certificate_ref, grid_region, kwh, "
                                    "retired_for_period_id, retired_at, registered_at, "
                                    "actor, actor_user_id, reason FROM "
                                    "granular_certificate_withdrawals ORDER BY id")
    assert [w[:11] for w in withdrawn] == [
        (1, 2, "energytagco ", "GC-0001", "gb", 100.0, None, None, "2026-06-01", "engine",
         None),
        (2, 3, "ENERGYTAGCO", " GC-0001", "GB", 100.0, 2, "2027-02-01", "2026-06-01",
         "engine", None)]
    mine, theirs = withdrawn[0][11], withdrawn[1][11]
    assert "the same certificate as id 1, 'EnergyTagCo'/'GC-0001', registered earlier by " \
           "this organisation" in mine, mine
    assert "one registered earlier by another organisation" in theirs, theirs
    assert "id 1" not in theirs and "EnergyTagCo" not in theirs, theirs
    assert f"migration {MIGRATION}" in mine
    assert "moved 2 certificate(s)" in said, said
    assert "id 2 (organisation 1, 'energytagco '/'GC-0001', 100.0 kWh) duplicated id 1 " \
           "(organisation 1)" in said, said
    assert "id 3 (organisation 2, 'ENERGYTAGCO'/' GC-0001', 100.0 kWh, retired for " \
           "period 2) duplicated id 1 (organisation 1)" in said, said
    assert "or an identity holding a character that does not print, left as they are" \
        in said and "ids 6" in said, said

    assert _read(database_url, "SELECT id, grid_region, version, kg_co2e_per_kwh_residual "
                               "FROM hourly_grid_intensities ORDER BY id") == [
        (10, "GB", "1", 0.3), (12, "GB", "2", 0.5), (13, "DE", "1", 0.2)]
    assert "deleted 1 rate(s)" in said and "id 11 ('gb', 2027-01-01T00:00:00, source " \
           "'FEED' version '1': average 0.2, residual 0.9) duplicated id 10 (average 0.2, " \
           "residual 0.3)" in said, said

    assert _read(database_url, "SELECT id, organisation_id, from_region, to_region, basis "
                               "FROM deliverability_links ORDER BY id") == [
        (20, 1, "FR", "GB", "interconnector"), (22, 2, "FR", "GB", "interconnector"),
        (23, 1, "", "GB", "declared")]
    assert "deleted 1 link(s)" in said and "id 21 (organisation 1, 'fr' -> ' gb', basis " \
           "'single_bidding_zone') duplicated id 20 (basis 'interconnector')" in said, said
    assert "1 link(s) from or to a blank region" in said and "ids 23" in said, said

    # The database itself now refuses the certificate under another spelling.
    assert _index(database_url) is not None
    engine = _make_engine(database_url)
    try:
        with pytest.raises(IntegrityError, match=INDEX):
            with engine.begin() as c:
                c.execute(text(
                    "INSERT INTO granular_certificates (id, organisation_id, issuer, "
                    "certificate_ref, production_start, production_end, kwh, grid_region, "
                    "kg_co2e_per_kwh) VALUES (100, 2, 'energyTAGco', 'GC-0001', :s, :e, "
                    "1.0, 'GB', 0.0)"), {"s": H0, "e": H1})
    finally:
        engine.dispose()

    # The downgrade drops the index and the records, and restores nothing; the upgrade
    # runs again with nothing left to move.
    _alembic(database_url, "downgrade", PREVIOUS)
    assert _index(database_url) is None
    assert "granular_certificate_withdrawals" not in _tables(database_url)
    assert [r[0] for r in _read(database_url, "SELECT id FROM granular_certificates "
                                              "ORDER BY id")] == [1, 4, 5, 6]
    said = _alembic(database_url, "upgrade", MIGRATION)
    assert "moved" not in said and "deleted" not in said, said
    assert _index(database_url) is not None


def test_the_index_the_upgrade_builds_is_the_models(tmp_path):
    """`alembic check` does not compare an index on an expression, so read it."""
    from sqlalchemy import create_engine
    from sqlalchemy.schema import CreateIndex
    from app.models import GranularCertificate
    url = f"sqlite:///{tmp_path / 'head.db'}"
    _alembic(url, "upgrade", MIGRATION)
    assert _index(url) == ("CREATE UNIQUE INDEX uq_gc_issuer_lower_ref ON "
                           "granular_certificates (lower(issuer), certificate_ref)")
    model = next(i for i in GranularCertificate.__table__.indexes if i.name == INDEX)
    assert _index(url) == " ".join(
        str(CreateIndex(model).compile(create_engine("sqlite://"))).split())


# id, organisation, issuer, reference, retired for period, retired at. Each group is one
# certificate once stripped, composed (NFC) and the issuer's case ignored:
#   1-2   the earliest unretired, a later copy of the same organisation's retired: that
#         retirement is the organisation's claim, carried to 1;
#   3-4   the earliest retired already: its own claim stands, 4's is not kept;
#   5-6   the later copy another organisation's: its period is that organisation's, and
#         is never carried;
#   7-10  two retired copies: the earliest of them (9) is carried, 10's is not kept;
#   11-12 'Électricité' composed, and decomposed by another organisation;
#   13    a reference stored decomposed, with no copy;
#   14-15 both retired against one period: one claim, kept on 14.
_NFC, _REF = "\u00c9lectricit\u00e9", "G\u00c9-1"
_RETIRED = [
    (1, 1, "Reg", "R-9", None, None), (2, 1, "reg ", "R-9", 1, "2027-02-01T10:00:00"),
    (3, 1, "Two", "T-1", 1, "2027-02-02T00:00:00"),
    (4, 1, "two", "T-1", 3, "2027-02-03T00:00:00"),
    (5, 1, "Cross", "C-1", None, None), (6, 2, "cross", "C-1", 2, "2027-02-04T00:00:00"),
    (7, 1, "Many", "M-1", None, None), (8, 1, "many", "M-1", None, None),
    (9, 1, "MANY", "M-1", 1, "2027-02-05T00:00:00"),
    (10, 1, "Many ", "M-1", 3, "2027-02-06T00:00:00"),
    (11, 1, _NFC, "U-1", None, None),
    (12, 2, unicodedata.normalize("NFD", _NFC), "U-1", None, None),
    (13, 1, "Reg", unicodedata.normalize("NFD", _REF), None, None),
    (14, 1, "Both", "B-1", 1, "2027-02-07T00:00:00"),
    (15, 1, "both", "B-1", 1, "2027-02-08T00:00:00"),
]


def test_a_later_copy_s_retirement_is_its_organisation_s_claim_and_is_kept(database_url):
    _alembic(database_url, "upgrade", PREVIOUS)
    engine = _make_engine(database_url)
    try:
        with engine.begin() as c:
            c.execute(text("INSERT INTO organisations (id, name) VALUES (1, 'A'), (2, 'B')"))
            # 3 is FY2027: the certificates' hour, 2027-01-01 00:00, is inside it.
            c.execute(text(
                "INSERT INTO reporting_periods (id, organisation_id, label, start_date, "
                "end_date) VALUES (1, 1, 'D1', '2027-01-01', '2027-01-01'), (2, 2, 'D1', "
                "'2027-01-01', '2027-01-01'), (3, 1, 'FY2027', '2027-01-01', '2027-12-31')"))
            c.execute(text(
                "INSERT INTO granular_certificates (id, organisation_id, issuer, "
                "certificate_ref, production_start, production_end, kwh, grid_region, "
                "kg_co2e_per_kwh, retired_for_period_id, retired_at, created_at) VALUES "
                "(:id, :org, :issuer, :ref, :s, :e, 10.0, 'GB', 0.0, :period, :at, "
                "'2026-06-01')"),
                [dict(zip(("id", "org", "issuer", "ref", "period", "at"), r), s=H0, e=H1)
                 for r in _RETIRED])
    finally:
        engine.dispose()
    said = " ".join(_alembic(database_url, "upgrade", MIGRATION).split())

    assert _read(database_url, "SELECT id, organisation_id, issuer, certificate_ref, "
                               "retired_for_period_id, retired_at FROM "
                               "granular_certificates ORDER BY id") == [
        (1, 1, "Reg", "R-9", 1, "2027-02-01T10:00:00"),
        (3, 1, "Two", "T-1", 1, "2027-02-02T00:00:00"),
        (5, 1, "Cross", "C-1", None, None),
        (7, 1, "Many", "M-1", 1, "2027-02-05T00:00:00"),
        (11, 1, _NFC, "U-1", None, None),
        (13, 1, "Reg", _REF, None, None),
        (14, 1, "Both", "B-1", 1, "2027-02-07T00:00:00")]
    withdrawn = _read(database_url, "SELECT certificate_id, retired_for_period_id, reason "
                                    "FROM granular_certificate_withdrawals ORDER BY id")
    assert [w[:2] for w in withdrawn] == [(2, 1), (4, 3), (6, 2), (8, None), (9, 1), (10, 3),
                                          (12, None), (15, 1)]
    reason = {w[0]: w[2] for w in withdrawn}
    assert "Its retirement against period 1, this organisation's claim, is carried to id " \
           "1." in reason[2], reason[2]
    assert "is carried to id 7." in reason[9], reason[9]
    for cid, kept in ((4, 3), (10, 7)):
        assert f"Its retirement against period 3 is not kept: id {kept} is retired against " \
               f"period 1, and one certificate is retired once." in reason[cid], reason[cid]
    assert "Its retirement against period 2 is not kept: the certificate is another " \
           "organisation's." in reason[6], reason[6]
    assert "carried" not in reason[6] and "id 5" not in reason[6], reason[6]
    assert "Id 14 is retired against period 1 too: that claim stands, once." in reason[15]
    assert "Its retirement" not in reason[8] and "Its retirement" not in reason[12]
    assert "carried 2 retirement(s) of a later copy to the registration kept, in the same " \
           "organisation: id 2's against period 1 to id 1; id 9's against period 1 to id 7" \
        in said, said

    # The carried claim holds: id 1 is retired against period 1, so FY2027 may not take it.
    # The control, id 5, holds no claim of its own, and FY2027 takes it. Asked of today's
    # register, which reads today's schema.
    _alembic(database_url, "upgrade", "head")
    from sqlalchemy.orm import Session
    from app.services import hourly_certificate_register as register
    engine = _make_engine(database_url)
    try:
        with Session(engine) as s:
            with pytest.raises(register.Refused) as refused:
                register.retire(s, 1, 1, 3, now="2027-03-01T00:00:00")
            assert refused.value.status == 409
            assert "already retired against period 1" in refused.value.detail
            assert register.retire(s, 1, 5, 3, now="2027-03-01T00:00:00")[
                "retired_for_period_id"] == 3
    finally:
        engine.dispose()
