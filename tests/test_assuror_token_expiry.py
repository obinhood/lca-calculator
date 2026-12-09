"""The assuror's engagement token expires.

Reproduced on 8fa29a0: `grant_access` stored a bare hash and nothing else, and the read
path never consulted a clock. A token on an engagement concluded on 2016-03-31 read the
engagement and its lineage (200, 200) in December 2026. It died only when it was
re-minted or when the organisation key was revoked (#121).

The product owner's policy, pinned here:

  1. a grant stores an ABSOLUTE expiry: `valid_days` after the grant (default 180,
     1..365, anything else a 400);
  2. once the engagement is concluded, the effective expiry is the earlier of that and
     concluded_at + 60 days, the final-file assembly period (ISSA 5000 para 72, A180);
  3. an expired token gets the SAME 401 as an unknown id or a bad credential;
  4. tokens issued before this were bounded by the migration, so NULL never means
     "never expires";
  5. the tenant sees the token's status, never its hash.

Time is frozen the way `pact_outbound.utcnow` is: `services.calc.utcnow` is the one clock
that stamps the grant, the conclusion and the expiry check. Every boundary has a positive
control one second before it, because a check that refused every token would pass every
refusal.
"""
import importlib.util
import io
import logging
import pathlib
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
import app.models  # noqa: F401  (registers tables on Base.metadata)
from app import main as main_mod
from app.models import AssuranceEngagement, EmissionFactor, Organisation
from app.services import calc

H = "X-API-Key"
A = "X-Assurance-Token"
GENERIC_401 = "valid X-API-Key (owner) or X-Assurance-Token required"
T0 = datetime(2027, 1, 4, 9, 0, 0, tzinfo=timezone.utc)
SECOND = timedelta(seconds=1)
DAY = timedelta(days=1)


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class Env:
    """One tenant, a filed run, an engagement over it, and a stopped clock."""


def _seed_factor(db):
    db.add(EmissionFactor(source="DEFRA_DEMO", version="2024.1", geography="GB",
                          year=2024, category="electricity", subcategory="", unit="kWh",
                          gwp_set="AR6", value=0.17, kg_co2=0.168337, kg_ch4=0.00001,
                          kg_n2o=0.000005, ch4_origin="fossil",
                          method_type="average_data", lca_boundary="generation"))
    db.commit()


def _filed_engagement(c, hdr):
    csv = ("date,category,subcategory,description,quantity,unit,geo\n"
           "2025-01-15,electricity,,HQ,1000,kWh,GB\n")
    c.post("/activities/upload_csv", headers=hdr,
           files={"file": ("a.csv", io.BytesIO(csv.encode()), "text/csv")})
    run = c.post("/calculate/run", headers=hdr).json()["run"]["id"]
    return c.post("/assurance/engagements", headers=hdr,
                  params={"run_id": run, "standard": "ISSA_5000",
                          "level": "reasonable"}).json()["id"]


@pytest.fixture
def env(monkeypatch):
    clock = Clock(T0)
    # raising=False only so this file runs on a tree without the clock and fails there
    # on BEHAVIOUR; `test_the_grant_and_the_expiry_read_the_stopped_clock` proves the
    # patch reaches the app here.
    monkeypatch.setattr(calc, "utcnow", clock, raising=False)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    db = Session()
    _seed_factor(db)
    e = Env()
    e.clock, e.c, e.db = clock, TestClient(main_mod.app), db
    o = Organisation(name="Acme", api_key_hash=main_mod._hash_key("orgkey"))
    db.add(o); db.commit()
    e.owner = {H: "orgkey"}
    e.eng = _filed_engagement(e.c, e.owner)
    try:
        yield e
    finally:
        main_mod.app.dependency_overrides.clear()
        db.close()


def _grant(e, **params):
    return e.c.post(f"/assurance/engagements/{e.eng}/grant_access", headers=e.owner,
                    params=params)


def _token(e, **params):
    r = _grant(e, **params)
    assert r.status_code == 200, r.text
    return {A: r.json()["assurance_token"]}


def _reads(e, hdr, eng=None):
    eng = e.eng if eng is None else eng
    return (e.c.get(f"/assurance/engagements/{eng}", headers=hdr).status_code,
            e.c.get(f"/assurance/engagements/{eng}/lineage", headers=hdr).status_code)


def _conclude(e):
    r = e.c.post(f"/assurance/engagements/{e.eng}/conclude", headers=e.owner,
                 params={"opinion": "qualified"})
    assert r.status_code == 200, r.text


def _access(e):
    """The owner view's `assuror_access` block."""
    r = e.c.get(f"/assurance/engagements/{e.eng}", headers=e.owner)
    assert r.status_code == 200, r.text
    return r.json()["engagement"]["assuror_access"]


def _iso(dt):
    return dt.isoformat()


# --- 1. the stored expiry ------------------------------------------------------------------

def test_the_grant_and_the_expiry_read_the_stopped_clock(env):
    """The negative control for the clock itself: if the patch did not reach the app,
    every boundary below would be measured against the wall clock instead."""
    r = _grant(env)
    assert r.status_code == 200, r.text
    assert r.json()["granted_at"] == _iso(T0)
    assert r.json()["expires_at"] == _iso(T0 + 180 * DAY)


def test_a_token_reads_until_one_second_before_its_stored_expiry(env):
    tok = _token(env)
    env.clock.now = T0 + 180 * DAY - SECOND
    assert _reads(env, tok) == (200, 200)


def test_a_token_is_refused_from_its_stored_expiry(env):
    """Reproduced on 8fa29a0: 200 / 200 at every one of these instants."""
    tok = _token(env)
    for at in (T0 + 180 * DAY, T0 + 181 * DAY, T0 + 10 * 365 * DAY):
        env.clock.now = at
        assert _reads(env, tok) == (401, 401), f"the token still reads at {at}"


@pytest.mark.parametrize("days", [1, 7, 365])
def test_valid_days_sets_the_expiry(env, days):
    tok = _token(env, valid_days=str(days))
    env.clock.now = T0 + days * DAY - SECOND
    assert _reads(env, tok) == (200, 200)
    env.clock.now = T0 + days * DAY
    assert _reads(env, tok) == (401, 401)
    assert _access(env)["expires_at"] == _iso(T0 + days * DAY)


def _stored_hash(e):
    row = e.db.get(AssuranceEngagement, e.eng)
    e.db.refresh(row)
    return row.access_token_hash


@pytest.mark.parametrize("raw", ["0", "366", "-1", "abc", "1.5", "", "1e2", " 30",
                                 "30 ", "+30", "٣٠", "9" * 40])
def test_valid_days_out_of_range_is_a_400_and_changes_nothing(env, raw):
    """Anything but one whole number of days from 1 to 365. The refusal must not mint:
    a grant overwrites the hash, so a refused call that minted anyway would cut the
    assuror off."""
    tok = _token(env)
    before = _stored_hash(env)
    r = _grant(env, valid_days=raw)
    assert r.status_code == 400, f"{raw!r}: {r.status_code} {r.text[:160]}"
    assert "valid_days" in r.json()["detail"]
    assert "assurance_token" not in r.text
    assert _stored_hash(env) == before
    assert _reads(env, tok) == (200, 200)
    assert _access(env)["expires_at"] == _iso(T0 + 180 * DAY)


def test_a_repeated_valid_days_is_a_400(env):
    r = env.c.post(f"/assurance/engagements/{env.eng}/grant_access?valid_days=30"
                   f"&valid_days=365", headers=env.owner)
    assert r.status_code == 400, r.text


def test_a_token_with_no_recorded_expiry_is_refused(env):
    """NULL must not mean "never expires". The migration bounds every existing token, so
    a NULL here could only come from outside the app: it fails closed."""
    tok = _token(env)
    row = env.db.get(AssuranceEngagement, env.eng)
    env.db.refresh(row)
    for value in (None, "", "not a date"):
        row.access_token_expires_at = value
        env.db.commit()
        assert _reads(env, tok) == (401, 401), repr(value)
        assert _access(env)["expired"] is True


def test_regranting_mints_a_new_token_with_a_new_expiry(env):
    old = _token(env)
    env.clock.now = T0 + 100 * DAY
    new = _token(env)
    assert _reads(env, old) == (401, 401)          # as before: the hash is overwritten
    env.clock.now = T0 + 280 * DAY - SECOND
    assert _reads(env, new) == (200, 200)
    env.clock.now = T0 + 280 * DAY
    assert _reads(env, new) == (401, 401)
    assert _access(env)["expires_at"] == _iso(T0 + 280 * DAY)


# --- 2. conclusion shortens it -------------------------------------------------------------

def test_a_concluded_engagement_ends_access_60_days_after_conclusion(env):
    """Granted for 180 days, concluded on day 10: the token stops on day 70."""
    tok = _token(env)
    env.clock.now = C = T0 + 10 * DAY
    _conclude(env)
    env.clock.now = C + 60 * DAY - SECOND
    assert _reads(env, tok) == (200, 200)
    env.clock.now = C + 60 * DAY
    assert _reads(env, tok) == (401, 401), "the token outlived the assembly period"
    assert _access(env)["effective_expires_at"] == _iso(C + 60 * DAY)
    assert _access(env)["expires_at"] == _iso(T0 + 180 * DAY)   # the grant is unchanged


def test_conclusion_never_extends_a_token(env):
    """The EARLIER of the two: a 30-day token concluded on day 5 still stops on day 30,
    not on day 65."""
    tok = _token(env, valid_days="30")
    env.clock.now = T0 + 5 * DAY
    _conclude(env)
    env.clock.now = T0 + 30 * DAY - SECOND
    assert _reads(env, tok) == (200, 200)
    env.clock.now = T0 + 30 * DAY
    assert _reads(env, tok) == (401, 401)
    assert _access(env)["effective_expires_at"] == _iso(T0 + 30 * DAY)


def test_a_grant_after_the_assembly_period_is_refused_and_leaves_the_old_hash(env):
    """It would mint a token that could never read and still overwrite the old hash."""
    _token(env)
    env.clock.now = C = T0 + 10 * DAY
    _conclude(env)
    before = _stored_hash(env)
    env.clock.now = C + 60 * DAY
    r = _grant(env)
    assert r.status_code == 409, r.text
    assert "assurance_token" not in r.text
    assert _stored_hash(env) == before
    assert _access(env)["granted_at"] == _iso(T0)  # the old grant, not this refused one
    # Positive control: one second earlier a grant still works, and stops at C + 60.
    env.clock.now = C + 60 * DAY - SECOND
    r = _grant(env)
    assert r.status_code == 200, r.text
    assert r.json()["effective_expires_at"] == _iso(C + 60 * DAY)


# --- 3. no existence oracle ----------------------------------------------------------------

def _expire_by_stored_expiry(e):
    tok = _token(e)
    e.clock.now = T0 + 180 * DAY
    return tok


def _expire_by_conclusion(e):
    tok = _token(e)
    e.clock.now = C = T0 + 10 * DAY
    _conclude(e)
    e.clock.now = C + 60 * DAY
    return tok


@pytest.mark.parametrize("expire", [_expire_by_stored_expiry, _expire_by_conclusion],
                         ids=["stored expiry", "assembly period"])
def test_an_expired_token_is_not_an_existence_oracle(env, expire):
    """Refused on a real engagement, it must answer exactly as it does on an unknown id,
    or the holder of an expired token learns which ids are real. `_resolve_principal`
    says "this API token expired at ..."; this path must not."""
    tok = expire(env)
    for suffix in ("", "/lineage"):
        real = env.c.get(f"/assurance/engagements/{env.eng}{suffix}", headers=tok)
        unknown = env.c.get(f"/assurance/engagements/999999{suffix}", headers=tok)
        assert (real.status_code, real.json().get("detail")) == \
            (unknown.status_code, unknown.json().get("detail")) == (401, GENERIC_401), \
            f"{suffix}: {real.text[:160]} vs {unknown.text[:160]}"


# --- 5. the tenant sees the status, never the hash -----------------------------------------

def test_the_tenant_sees_the_tokens_status_never_its_hash(env):
    assert _access(env) is None                     # never granted
    tok = _token(env, valid_days="90")
    row = env.db.get(AssuranceEngagement, env.eng)
    env.db.refresh(row)
    owner = env.c.get(f"/assurance/engagements/{env.eng}", headers=env.owner)
    assert owner.json()["engagement"]["assuror_access"] == {
        "status": "live",
        "granted_at": _iso(T0), "granted_by": "org_key", "granted_by_unknown_reason": None,
        "expires_at": _iso(T0 + 90 * DAY),
        "effective_expires_at": _iso(T0 + 90 * DAY), "expired": False}
    assert row.access_token_hash not in owner.text
    # The assuror is shown when their own access ends.
    mine = env.c.get(f"/assurance/engagements/{env.eng}", headers=tok)
    assert mine.json()["engagement"]["assuror_access"]["effective_expires_at"] == \
        _iso(T0 + 90 * DAY)
    assert row.access_token_hash not in mine.text
    # Expired, the tenant still reads the engagement and is told.
    env.clock.now = T0 + 90 * DAY
    assert _access(env)["expired"] is True


# --- 4. the migration ----------------------------------------------------------------------

def _migration():
    path = next(pathlib.Path("migrations/versions").glob("f5753cfb5075_*.py"))
    spec = importlib.util.spec_from_file_location("mf5753cfb5075", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_migration_plan_bounds_open_and_concluded_tokens():
    m = _migration()
    now = T0
    rows = [
        (1, "h1", "in_progress", None),                         # open
        (2, "h2", "planned", None),                             # open
        (3, "h3", "concluded", _iso(now - 10 * DAY)),           # 50 days left
        (4, "h4", "concluded", _iso(now - 90 * DAY)),           # already expired
        (5, "h5", "concluded", "2026-10-06T12:00:00Z"),         # Z spelling
        (6, "h6", "concluded", "garbage"),                      # unreadable
        (7, None, "in_progress", None),                         # never granted
        (8, "", "concluded", _iso(now)),                        # never granted
    ]
    bounded, counts = m.plan(rows, now)
    assert bounded == [
        (1, _iso(now + 30 * DAY)), (2, _iso(now + 30 * DAY)),
        (3, _iso(now + 50 * DAY)), (4, _iso(now - 30 * DAY)),
        (5, "2026-12-05T12:00:00+00:00"), (6, _iso(now + 30 * DAY))]
    assert counts == {"open": 2, "concluded": 3, "concluded_already_expired": 2,
                      "concluded_unreadable": 1}


def test_the_migration_back_fills_and_the_app_then_enforces_it(caplog):
    """Pre-migration rows, planted with the columns absent, then the real upgrade().

    An open engagement keeps its assuror for the grace period; a concluded one is held
    to conclusion + 60 days, which for one concluded 90 days ago means already expired;
    a concluded one whose conclusion cannot be read is refused; an engagement never
    granted is left alone."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        db = Session()
        _seed_factor(db)
        db.add(Organisation(name="Legacy", api_key_hash=main_mod._hash_key("legacykey")))
        db.commit()
        c, owner = TestClient(main_mod.app), {H: "legacykey"}
        engs = {name: _filed_engagement(c, owner)
                for name in ("open", "recent", "stale", "unreadable", "never")}
        db.close()

        now = datetime.now(timezone.utc)
        concluded = {"recent": _iso(now - 10 * DAY), "stale": _iso(now - 90 * DAY),
                     "unreadable": "31/03/2016"}
        with engine.begin() as conn:
            # The schema as it stood before this revision.
            conn.execute(text("ALTER TABLE assurance_engagements "
                              "DROP COLUMN access_token_expires_at"))
            conn.execute(text("ALTER TABLE assurance_engagements "
                              "DROP COLUMN access_granted_at"))
            for name, eid in engs.items():
                if name == "never":
                    continue
                conn.execute(text("UPDATE assurance_engagements SET access_token_hash = :h "
                                  "WHERE id = :i"),
                             {"h": main_mod._hash_key(f"legacy-{name}"), "i": eid})
            for name, at in concluded.items():
                conn.execute(text("UPDATE assurance_engagements SET status = 'concluded', "
                                  "opinion = 'qualified', concluded_at = :c WHERE id = :i"),
                             {"c": at, "i": engs[name]})

        before = datetime.now(timezone.utc)
        with caplog.at_level(logging.INFO, logger="alembic.runtime.migration"):
            with engine.begin() as conn:
                with Operations.context(MigrationContext.configure(conn)):
                    _migration().upgrade()
        after = datetime.now(timezone.utc)

        with engine.connect() as conn:
            stored = {name: tuple(conn.execute(text(
                "SELECT access_granted_at, access_token_expires_at "
                "FROM assurance_engagements WHERE id = :i"), {"i": eid}).one())
                for name, eid in engs.items()}
        assert all(granted is None for granted, _ in stored.values()), \
            "a back-filled row claims a grant time nobody recorded"
        assert stored["never"] == (None, None)
        open_exp = datetime.fromisoformat(stored["open"][1])
        assert before + 30 * DAY <= open_exp <= after + 30 * DAY
        assert stored["recent"][1] == _iso(now + 50 * DAY)
        assert stored["stale"][1] == _iso(now - 30 * DAY)
        assert before + 30 * DAY <= datetime.fromisoformat(stored["unreadable"][1]) \
            <= after + 30 * DAY

        message = " ".join(r.getMessage() for r in caplog.records)
        assert "bounded 4 assuror token(s)" in message, message
        assert "1 on open engagements" in message
        assert "2 on concluded engagements" in message and "1 already expired" in message
        assert "1 on concluded engagements with an unreadable concluded_at" in message

        # And the app reads it: the open and recent assurors keep reading, the stale and
        # unreadable ones are refused with the generic 401, as an unknown id would be.
        tok = {name: {A: f"legacy-{name}"} for name in engs}
        assert _reads_on(c, tok["open"], engs["open"]) == (200, 200)
        assert _reads_on(c, tok["recent"], engs["recent"]) == (200, 200)
        assert _reads_on(c, tok["stale"], engs["stale"]) == (401, 401)
        assert _reads_on(c, tok["unreadable"], engs["unreadable"]) == (401, 401)
        assert _reads_on(c, tok["never"], engs["never"]) == (401, 401)
    finally:
        main_mod.app.dependency_overrides.clear()


def _reads_on(c, hdr, eng):
    return (c.get(f"/assurance/engagements/{eng}", headers=hdr).status_code,
            c.get(f"/assurance/engagements/{eng}/lineage", headers=hdr).status_code)
