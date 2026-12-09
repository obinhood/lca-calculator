"""Who granted the assuror's token is recorded, and shown wherever access is shown.

Reproduced on 25d9b73: a named admin granted assuror access. The grant response, the
engagement view's `assuror_access` block (the tenant's and the assuror's own), the list's
columns and its block, and the export's columns all gave the time and the expiry, and
not one named the admin. Revoking the token then recorded `revoked_by`, so the file said
who cut the assuror off and never who let them in.

`grant_access` now records its principal through `actor_fields`, as the revocation and
the opinion do. Pinned below: (1) it is recorded and served on every surface; (2) it
outlives expiry and revocation; (3) a re-grant replaces it, a refused grant does not;
(4) a grant made before it was recorded reads as unknown, with the reason, on every
surface, and the migration invents nobody; (5) none of this carries token material.
Fixtures and the stopped clock are test_assuror_token_revoke's.
"""
import importlib.util
import pathlib

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app import main as main_mod
from app.models import AssuranceEngagement, Organisation
from app.services.assurance import GRANTED_BY_UNKNOWN_REASON
from tests.test_assuror_token_expiry import _filed_engagement, _seed_factor
from tests.test_assuror_token_revoke import (  # noqa: F401  (env: fixture)
    A, DAY, H, T0, _access, _assuror, _conclude, _grant, _iso, _listed, _reads, _revoked,
    _row, env,
)

ADMIN = "user:admin@acme.test"
OPS = "user:ops@acme.test"
MIGRATION = "834f66d3b500"
GRANT_KEYS = {"engagement_id", "assurance_token", "granted_at", "granted_by",
              "expires_at", "effective_expires_at", "note"}


def _exported(e):
    r = e.c.get("/organisations/export", headers=e.owner)
    assert r.status_code == 200, r.text
    row = next(x for x in r.json()["data"]["assurance_engagements"] if x["id"] == e.eng)
    return r, row


def _unknown_notes(body):
    return [n for n in body["notes"] if "access_granted_actor" in n]


# --- 1. recorded, and served everywhere access is shown ------------------------------------

@pytest.mark.parametrize("who", ["admin", "owner"])
def test_the_grant_names_its_principal_on_every_surface(env, who):
    """Reproduced on 25d9b73: none of these surfaces named the admin. A named admin is
    recorded by email and id; the org key, which names no person, as itself."""
    actor, uid = (ADMIN, env.admin_id) if who == "admin" else ("org_key", None)
    r = _grant(env, getattr(env, who))
    assert r.status_code == 200, r.text
    assert set(r.json()) == GRANT_KEYS
    assert r.json()["granted_by"] == actor

    row = _row(env)
    assert (row.access_granted_actor, row.access_granted_actor_user_id,
            row.access_granted_at) == (actor, uid, _iso(T0))

    view = _access(env)
    assert (view["granted_by"], view["granted_by_unknown_reason"]) == (actor, None)

    item = _listed(env)
    assert item["assuror_access"] == view
    assert (item["access_granted_actor"], item["access_granted_actor_user_id"]) == (actor, uid)

    body, exported = _exported(env)
    assert (exported["access_granted_actor"],
            exported["access_granted_actor_user_id"]) == (actor, uid)
    assert _unknown_notes(body.json()) == []        # recorded, so nothing to explain

    # The assuror is shown what issued their access, as they are shown what entered the
    # opinion (`concluded_by`): as a role, never a person's email
    # (tests/test_assuror_sees_role_only.py).
    mine = env.c.get(f"/assurance/engagements/{env.eng}",
                     headers={A: r.json()["assurance_token"]})
    assert mine.status_code == 200, mine.text
    assert mine.json()["engagement"]["assuror_access"]["granted_by"] == \
        {"admin": "tenant admin", "owner": "tenant organisation key"}[who]


# --- 2. it outlives the token ----------------------------------------------------------------

def test_a_revoked_token_still_says_who_granted_it(env):
    """The revocation ends the grant; it does not erase who made it. Granted by one
    admin, revoked by another: the block names both, each in its own key."""
    _assuror(env, env.admin)
    _revoked(env, env.ops)
    for block in (_access(env), _listed(env)["assuror_access"]):
        assert block["status"] == "revoked"
        assert (block["granted_by"], block["granted_by_unknown_reason"],
                block["revoked_by"]) == (ADMIN, None, OPS)
    assert _exported(env)[1]["access_granted_actor"] == ADMIN


@pytest.mark.parametrize("how", ["stored expiry", "assembly period"])
def test_an_expired_token_still_says_who_granted_it(env, how):
    _assuror(env, env.admin)
    if how == "stored expiry":
        env.clock.now = T0 + 180 * DAY
    else:
        env.clock.now = C = T0 + 10 * DAY
        _conclude(env)
        env.clock.now = C + 60 * DAY
    for block in (_access(env), _listed(env)["assuror_access"]):
        assert block["status"] == "expired"
        assert (block["granted_by"], block["granted_by_unknown_reason"]) == (ADMIN, None)


# --- 3. a re-grant replaces it; a refused grant does not -----------------------------------

def test_a_regrant_replaces_the_grant_actor(env):
    """As it replaces the time. The record is of the CURRENT grant, not a history."""
    _assuror(env, env.admin)
    env.clock.now = T1 = T0 + 3 * DAY
    _assuror(env, env.ops)
    row = _row(env)
    assert (row.access_granted_actor, row.access_granted_at) == (OPS, _iso(T1))
    assert row.access_granted_actor_user_id not in (None, env.admin_id)
    assert (_access(env)["granted_by"], _access(env)["granted_at"]) == (OPS, _iso(T1))
    assert ADMIN not in _listed(env).values()


def test_a_regrant_after_a_revocation_names_the_new_granter(env):
    _assuror(env, env.admin)
    _revoked(env, env.admin)
    _assuror(env, env.ops)
    access = _access(env)
    assert (access["status"], access["granted_by"]) == ("live", OPS)
    assert "revoked_by" not in access


def test_a_refused_grant_leaves_the_grant_actor_as_it_was(env):
    """After the assembly period a grant is refused (409) and changes nothing, its
    principal included: the record must not name someone whose grant never happened.
    (Refused for the org key: the people's tokens expire before the clock gets there.)"""
    _assuror(env, env.admin)
    env.clock.now = C = T0 + 10 * DAY
    _conclude(env)
    env.clock.now = C + 60 * DAY
    r = _grant(env, env.owner)
    assert r.status_code == 409, r.text
    row = _row(env)
    assert (row.access_granted_actor, row.access_granted_actor_user_id) == \
        (ADMIN, env.admin_id)
    assert _access(env)["granted_by"] == ADMIN


# --- 4. a grant from before this reads as unknown, with the reason --------------------------

def _forget_the_granter(e):
    """A grant as one made before this change looks: time and expiry, nobody."""
    row = _row(e)
    row.access_granted_actor = row.access_granted_actor_user_id = None
    e.db.commit()


def test_a_legacy_grant_reads_as_unknown_with_its_reason_everywhere(env):
    # Another tenant's legacy grant too: the export counts this tenant's only.
    _assuror(env, env.other_owner, env.other_eng)
    theirs = _row(env, env.other_eng)
    theirs.access_granted_actor = None
    env.db.commit()
    tok = _assuror(env, env.admin)
    _forget_the_granter(env)
    view = _access(env)
    assert view["status"] == "live"
    assert view["granted_by"] is None, "a legacy grant was given a granter"
    assert view["granted_by_unknown_reason"] == GRANTED_BY_UNKNOWN_REASON
    assert MIGRATION in GRANTED_BY_UNKNOWN_REASON and "unknown" in GRANTED_BY_UNKNOWN_REASON
    assert _listed(env)["assuror_access"] == view

    body, exported = _exported(env)
    assert exported["access_granted_actor"] is None
    notes = _unknown_notes(body.json())
    assert len(notes) == 1 and "1 engagement(s)" in notes[0], notes
    assert GRANTED_BY_UNKNOWN_REASON in notes[0]

    # Who granted it does not decide whether it reads: the token is as live as before.
    assert _reads(env, tok) == (200, 200)
    # Revoked, it is still unknown who granted it, and still says why.
    _revoked(env, env.admin)
    revoked = _access(env)
    assert (revoked["granted_by"], revoked["granted_by_unknown_reason"],
            revoked["revoked_by"]) == (None, GRANTED_BY_UNKNOWN_REASON, ADMIN)


def test_never_granted_is_not_an_unknown_granter(env):
    """The export's note counts grants, not engagements: one never granted has no
    granter to be unknown, and its NULL column is not explained as if it had."""
    assert _access(env) is None
    body, exported = _exported(env)
    assert exported["access_granted_actor"] is None
    assert _unknown_notes(body.json()) == []


def _migration():
    path = next(pathlib.Path("migrations/versions").glob(f"{MIGRATION}_*.py"))
    spec = importlib.util.spec_from_file_location(f"m{MIGRATION}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_migration_back_fills_nobody_and_the_app_says_so():
    """A token granted under the schema as it stood before this revision, then the real
    upgrade(): its granter stays NULL, and the app reads it as unknown, not as anyone."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    m = _migration()
    assert m.down_revision == "41e341834fa2"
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
        db.close()
        c, owner = TestClient(main_mod.app), {H: "legacykey"}
        granted, never = _filed_engagement(c, owner), _filed_engagement(c, owner)
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE assurance_engagements "
                              "DROP COLUMN access_granted_actor_user_id"))
            conn.execute(text("ALTER TABLE assurance_engagements "
                              "DROP COLUMN access_granted_actor"))
            conn.execute(text("UPDATE assurance_engagements SET access_token_hash = :h, "
                              "access_granted_at = :g, access_token_expires_at = :x "
                              "WHERE id = :i"),
                         {"h": main_mod._hash_key("legacy-token"), "g": "2026-11-01T00:00:00+00:00",
                          "x": "2099-01-01T00:00:00+00:00", "i": granted})
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                m.upgrade()
        with engine.connect() as conn:
            stored = conn.execute(text(
                "SELECT id, access_granted_actor, access_granted_actor_user_id "
                "FROM assurance_engagements ORDER BY id")).all()
        assert [tuple(r) for r in stored] == [(granted, None, None), (never, None, None)]

        view = c.get(f"/assurance/engagements/{granted}", headers=owner).json()
        access = view["engagement"]["assuror_access"]
        assert (access["status"], access["granted_by"],
                access["granted_by_unknown_reason"]) == \
            ("live", None, GRANTED_BY_UNKNOWN_REASON)
        assert c.get(f"/assurance/engagements/{never}",
                     headers=owner).json()["engagement"]["assuror_access"] is None
        tok = {A: "legacy-token"}
        assert c.get(f"/assurance/engagements/{granted}", headers=tok).status_code == 200
    finally:
        main_mod.app.dependency_overrides.clear()


# --- 5. no token material ------------------------------------------------------------------

def test_naming_the_granter_carries_no_token_material(env):
    """No route was added, and the one that emits a token emits only that one, once. The
    surfaces that now name the granter carry neither the token nor its hash."""
    tok = _assuror(env, env.admin)
    stored = _row(env).access_token_hash
    texts = [env.c.get(f"/assurance/engagements/{env.eng}", headers=env.owner).text,
             env.c.get("/assurance/engagements", headers=env.owner).text,
             _exported(env)[0].text]
    for body in texts:
        assert ADMIN in body
        for secret in (tok[A], stored):
            assert secret not in body
