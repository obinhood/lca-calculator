"""Two hourly writes at once: the one that lands second is a 409 naming the first, never a
500 and never a second claim.

Reproduced on main (a0c23bb) through the API, the other request's write forced into the
window between this request's look and its write (it commits just before this
request's statement reaches the database):
  * two organisations registering one certificate: 200 for the first, 500
    (IntegrityError) for the second; under two spellings, both 200;
  * two retirements of one certificate against two periods: both 200, the second
    overwriting the first's claim;
  * one deliverability pair declared twice: 500.
And a withdrawal (new) meets a retirement made meanwhile with a 409, the claim kept.

An issuer or reference too long for PostgreSQL's unique index was a 500 there too, and is
a 400 on both databases.

Each runs on the app's own engine over a SQLite FILE, and on PostgreSQL over a database of
its own that alembic migrated to head (tests/postgres_util.py).
"""
import random
import unicodedata

import pytest
from sqlalchemy import event, text

from app import main as main_mod
from app.database import Base, _make_engine
from tests.postgres_util import BACKENDS
from tests.test_hourly_certificates_counted_once import (H, cert, make_env, period,
                                                     rate, sql)


@pytest.fixture(params=BACKENDS)
def env(request, tmp_path, monkeypatch):
    if request.param == "sqlite":
        engine = _make_engine(f"sqlite:///{tmp_path / 'app.db'}",
                              connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
    else:
        engine = request.getfixturevalue("postgres_engine")     # alembic, to head
    yield make_env(engine, monkeypatch)
    main_mod.app.dependency_overrides.pop(main_mod.get_db, None)
    engine.dispose()


class Meanwhile:
    """Runs `write` (SQL, on a connection of its own, committed) once, just before the
    first statement this request sends that starts with `starts`: the other request's
    write landing between this one's look and its own."""

    def __init__(self, engine, starts, write, **params):
        self.engine, self.starts, self.write, self.params = engine, starts, write, params
        self.fired = []

    def _before(self, conn, cursor, statement, *_):
        if self.fired or not " ".join(statement.split()).upper().startswith(self.starts):
            return
        self.fired.append(statement)
        with self.engine.connect() as other:
            other.execute(text(self.write), self.params)
            other.commit()

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self._before)
        return self

    def __exit__(self, *exc):
        event.remove(self.engine, "before_cursor_execute", self._before)


_INSERT_CERT = (
    "INSERT INTO granular_certificates (organisation_id, issuer, certificate_ref, "
    "production_start, production_end, kwh, grid_region, kg_co2e_per_kwh) VALUES "
    "(:org, :issuer, 'GC-0001', :s, :e, 100.0, 'GB', 0.0)")


@pytest.mark.parametrize("other,spelling", [("b", "EnergyTagCo"), ("b", "energytagco"),
                                            ("a", "EnergyTagCo")],
                         ids=["other_org", "other_org_other_case", "same_org_retry"])
def test_a_certificate_registered_meanwhile_is_a_409(env, other, spelling):
    org = env.a_id if other == "a" else env.b_id
    with Meanwhile(env.engine, "INSERT INTO GRANULAR_CERTIFICATES", _INSERT_CERT, org=org,
                   issuer=spelling, s=H[0], e=H[1]) as hook:
        r = cert(env, env.a)
    assert hook.fired, "the other registration never ran inside the window"
    assert r.status_code == 409, r.text
    assert "already registered by another request while this one ran" in r.json()["detail"]
    if other == "b":
        assert "by another organisation" in r.json()["detail"]
    else:
        assert "(id " in r.json()["detail"] and "stored as EnergyTagCo/GC-0001" in r.text
    assert sql(env, "SELECT organisation_id, issuer FROM granular_certificates") == [
        (org, spelling)]


def test_two_retirements_against_two_periods_cannot_both_land(env):
    cid = cert(env, env.a).json()["id"]
    d1 = period(env, env.a, "D1", "2027-01-01", "2027-01-01")
    p3 = period(env, env.a, "P3", "2027-01-01", "2027-01-03")      # holds the window too
    with Meanwhile(env.engine, "UPDATE GRANULAR_CERTIFICATES",
                   "UPDATE granular_certificates SET retired_for_period_id = :p, "
                   "retired_at = '2027-01-05T00:00:00' WHERE id = :id", p=p3, id=cid) as hook:
        r = env.client.post(f"/hourly/certificates/{cid}/retire", headers=env.a,
                            params={"reporting_period_id": d1})
    assert hook.fired, "the other retirement never ran inside the window"
    assert r.status_code == 409, r.text
    assert f"already retired against period {p3} (by another request, while this one ran)" \
        in r.json()["detail"], r.text
    assert sql(env, "SELECT retired_for_period_id, retired_at FROM granular_certificates") \
        == [(p3, "2027-01-05T00:00:00")]
    # The control: the same retirement, nothing in its way, against the period holding it.
    again = env.client.post(f"/hourly/certificates/{cid}/retire", headers=env.a,
                            params={"reporting_period_id": p3})
    assert again.status_code == 200 and again.json()["retired_at"] == "2027-01-05T00:00:00"


def test_a_retirement_made_meanwhile_stops_a_withdrawal(env):
    cid = cert(env, env.a).json()["id"]
    d1 = period(env, env.a, "D1", "2027-01-01", "2027-01-01")
    with Meanwhile(env.engine, "DELETE FROM GRANULAR_CERTIFICATES",
                   "UPDATE granular_certificates SET retired_for_period_id = :p, "
                   "retired_at = '2027-01-05T00:00:00' WHERE id = :id", p=d1, id=cid) as hook:
        r = env.client.post(f"/hourly/certificates/{cid}/withdraw", headers=env.a,
                            json={"reason": "Registered twice."})
    assert hook.fired, "the retirement never ran inside the window"
    assert r.status_code == 409, r.text
    assert f"retired against period {d1} (by another request, while this one ran)" \
        in r.json()["detail"]
    assert sql(env, "SELECT id, retired_for_period_id FROM granular_certificates") == [
        (cid, d1)]
    assert sql(env, "SELECT COUNT(*) FROM granular_certificate_withdrawals") == [(0,)]


def test_a_link_declared_meanwhile_is_a_409_naming_it(env):
    with Meanwhile(env.engine, "INSERT INTO DELIVERABILITY_LINKS",
                   "INSERT INTO deliverability_links (organisation_id, from_region, "
                   "to_region, basis) VALUES (:org, 'FR', 'GB', 'interconnector')",
                   org=env.a_id) as hook:
        r = env.client.post("/hourly/deliverability_links", headers=env.a, params={
            "from_region": "fr", "to_region": "GB", "basis": "single_bidding_zone"})
    assert hook.fired, "the other declaration never ran inside the window"
    assert r.status_code == 409, r.text
    assert "already declared by another request, while this one ran (id " in r.text
    assert "basis 'interconnector'" in r.text
    assert sql(env, "SELECT from_region, to_region, basis FROM deliverability_links") == [
        ("FR", "GB", "interconnector")]


# Refused for another reason: a trigger refusing every insert into the table, in the words
# of a CHECK (SQLite's, and PostgreSQL's check_violation).
_REFUSE_ALL = {
    "sqlite": ["CREATE TRIGGER refuse_all BEFORE INSERT ON {t} BEGIN "
               "SELECT RAISE(ABORT, 'CHECK constraint failed: refused'); END"],
    "postgresql": [
        "CREATE FUNCTION refuse_all() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
        "RAISE EXCEPTION 'new row for relation \"{t}\" violates check constraint "
        "\"refused\"' USING ERRCODE = 'check_violation'; END $$",
        "CREATE TRIGGER refuse_all BEFORE INSERT ON {t} FOR EACH ROW "
        "EXECUTE FUNCTION refuse_all()"],
}


@pytest.mark.parametrize("table", ["granular_certificates", "hourly_grid_intensities",
                                   "deliverability_links"])
def test_a_refusal_by_anything_but_the_unique_key_stays_the_error_it_is(env, table):
    """A 409 says the row is there already. A write the database refused for another
    reason is not that, and stays the error it is (500), nothing stored. On main the
    grid-intensity writer answered every refusal 409 'already exists'."""
    with env.engine.begin() as c:
        for ddl in _REFUSE_ALL[env.engine.dialect.name]:
            c.execute(text(ddl.format(t=table)))
    if table == "granular_certificates":
        r = cert(env, env.a)
    elif table == "hourly_grid_intensities":
        r = rate(env, "GB", H[0], 0.3)
    else:
        r = env.client.post("/hourly/deliverability_links", headers=env.a, params={
            "from_region": "FR", "to_region": "GB", "basis": "interconnector"})
    assert r.status_code == 500, r.text
    assert sql(env, f"SELECT COUNT(*) FROM {table}") == [(0,)]


# --- an identity the unique index can hold --------------------------------------------

def _drawn(n, first, last):
    """`n` characters drawn at random: PostgreSQL compresses a repeated one, so 6,000 of
    the letter A fit the index that 6,000 of these do not."""
    draw = random.Random(n)
    return "".join(chr(draw.randint(first, last)) for _ in range(n))


@pytest.mark.parametrize("part", ["issuer", "certificate_ref"])
def test_an_identity_too_long_for_the_index_is_a_400(env, part):
    """Measured on PostgreSQL 16 at 6ea2eda2: 6,000 characters in either part answered 500,
    'index row size 6024 exceeds btree version 4 maximum 2704'. SQLite stored them."""
    sent = {"issuer": "EnergyTagCo", "certificate_ref": "GC-0001"}
    for n, said in ((256, "256"), (6000, "6,000")):
        r = cert(env, env.a, *{**sent, part: _drawn(n, 0x41, 0x5A)}.values())
        assert (r.status_code, r.json()["detail"]) == (
            400, f"{part} must be at most 255 characters, and this one is {said}")
    assert sql(env, "SELECT COUNT(*) FROM granular_certificates") == [(0,)]


def test_the_longest_identity_is_stored_at_its_widest(env):
    """255 characters in both parts at once, each 4 bytes of UTF-8 (CJK Extension B): the
    most the index is ever asked to hold. The length is the stored one: 255 accented
    letters sent decomposed, 510 code points, are 255."""
    widest = _drawn(255, 0x20000, 0x2A6DF)
    accented = "\u00c9" * 255
    for issuer, ref in ((widest, widest), (unicodedata.normalize("NFD", accented), accented)):
        r = cert(env, env.a, issuer, ref)
        assert r.status_code == 200, r.text[:300]
    assert sql(env, "SELECT issuer, certificate_ref FROM granular_certificates "
                    "ORDER BY id") == [(widest, widest), (accented, accented)]
