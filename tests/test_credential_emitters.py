"""A route whose response IS a credential, or that decides who may act, is tenant admin.

`current_org` decides only READ vs WRITE, so a member's write token reaches every route
that depends on it. `rotate_key`, `POST /tokens` and `POST /users` were already moved to
`require_tenant_admin` for that reason; these were not, and each was reproduced on main
with a member's write token before the fix beside it:

  * `POST /assurance/engagements/{id}/grant_access` minted the assuror's token for a
    member — and, because minting overwrites the stored hash, cut the real assuror off;
  * `POST /pact/clients` handed a member a partner client secret, which `/auth/token`
    exchanges for a bearer over every published footprint;
  * `POST /pact/clients/{id}/revoke` let a member cut a partner off;
  * `GET /pact/clients` — the partner access list — was readable by an auditor's token.

The engagement READ path had the opposite pair of defects, because its owner branch
looked the org up by key hash itself instead of going through `_resolve_principal`: a
REVOKED org key still read the engagement and its lineage, and a read token issued to the
tenant's own auditor user — the credential meant to replace the org key — was refused.

Every refusal here has a positive control beside it: a gate that refused everyone would
pass the refusal while locking the tenant out of its own assurance and PACT surfaces.
"""
import io
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
import app.models  # noqa: F401  (registers tables on Base.metadata)
from app import main as main_mod
from app.models import ApiToken, AssuranceEngagement, EmissionFactor, Organisation, \
    PactClient, User

H = "X-API-Key"
A = "X-Assurance-Token"


def _iso(days):
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()


class Env:
    """One tenant with a person in every role, a filed run and an engagement over it."""


@pytest.fixture
def env():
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
    db.add(EmissionFactor(source="DEFRA_DEMO", version="2024.1", geography="GB",
                          year=2024, category="electricity", subcategory="", unit="kWh",
                          gwp_set="AR6", value=0.17, kg_co2=0.168337, kg_ch4=0.00001,
                          kg_n2o=0.000005, ch4_origin="fossil",
                          method_type="average_data", lca_boundary="generation"))
    db.commit()

    e = Env()
    e.c, e.db = TestClient(main_mod.app), db
    e.org = _org(db, "Acme", "orgkey")
    e.other = _org(db, "Other", "otherkey")
    e.owner = {H: "orgkey"}
    e.admin = {H: _person(db, e.org, "admin@acme.test", "admin", "adm", "admin")}
    e.member = {H: _person(db, e.org, "member@acme.test", "member", "mem", "write")}
    e.auditor = {H: _person(db, e.org, "auditor@firm.test", "auditor", "aud", "read")}
    e.reader = {H: _token(db, e.org, "ro", "read")}        # a firm, not a seat
    e.foreign = {H: _token(db, e.other, "foreign", "read")}

    csv = ("date,category,subcategory,description,quantity,unit,geo\n"
           "2025-01-15,electricity,,HQ,1000,kWh,GB\n")
    e.c.post("/activities/upload_csv", headers=e.owner,
             files={"file": ("a.csv", io.BytesIO(csv.encode()), "text/csv")})
    run = e.c.post("/calculate/run", headers=e.owner).json()["run"]["id"]
    e.eng = e.c.post("/assurance/engagements", headers=e.owner,
                     params={"run_id": run, "standard": "ISSA_5000",
                             "level": "reasonable"}).json()["id"]
    try:
        yield e
    finally:
        main_mod.app.dependency_overrides.clear()
        db.close()


def _org(db, name, key):
    o = Organisation(name=name, api_key_hash=main_mod._hash_key(key))
    db.add(o); db.commit(); db.refresh(o)
    return o


def _token(db, org, secret, scopes, user_id=None, **kw):
    t = ApiToken(organisation_id=org.id, user_id=user_id, label=secret,
                 token_hash=main_mod._hash_key(secret), scopes=scopes,
                 expires_at=kw.get("expires_at") or _iso(30),
                 revoked_at=kw.get("revoked_at"))
    db.add(t); db.commit()
    return secret


def _person(db, org, email, role, secret, scopes, status="active"):
    u = User(organisation_id=org.id, email=email, role=role, status=status)
    db.add(u); db.commit(); db.refresh(u)
    return _token(db, org, secret, scopes, user_id=u.id)


def _grant(e, hdr):
    return e.c.post(f"/assurance/engagements/{e.eng}/grant_access", headers=hdr)


def _new_partner(e, hdr):
    return e.c.post("/pact/clients", headers=hdr, json={"partner_name": "BuyerCo"})


def _reads_engagement(e, hdr):
    """(engagement status, lineage status) for one set of headers."""
    return (e.c.get(f"/assurance/engagements/{e.eng}", headers=hdr).status_code,
            e.c.get(f"/assurance/engagements/{e.eng}/lineage", headers=hdr).status_code)


# --- 1. the assuror's credential -----------------------------------------------------------

def test_a_member_write_token_cannot_mint_the_assuror_credential(env):
    """Reproduced on main: 200 with a fresh `assurance_token`, and the assuror's own
    token — the one an outside firm was actually given — answered 401 from then on."""
    assuror = _grant(env, env.owner).json()["assurance_token"]

    r = _grant(env, env.member)
    assert r.status_code == 403, f"member minted the assuror credential: {r.text[:200]}"
    assert "assurance_token" not in r.text
    assert _reads_engagement(env, {A: assuror}) == (200, 200), \
        "a refused member call still cut the assuror off"


@pytest.mark.parametrize("who", ["owner", "admin"])
def test_an_owner_or_admin_may_still_grant_assuror_access(env, who):
    """The positive control. Re-minting by an admin still replaces the old token: that
    is the only revocation the engagement token has, and it now takes authority to use."""
    first = _grant(env, env.owner).json()["assurance_token"]
    r = _grant(env, getattr(env, who))
    assert r.status_code == 200, r.text
    fresh = r.json()["assurance_token"]
    assert _reads_engagement(env, {A: fresh}) == (200, 200)
    assert _reads_engagement(env, {A: first}) == (401, 401)


# --- 2. partner credentials and the partner access list ------------------------------------

def test_a_member_write_token_cannot_mint_partner_credentials(env):
    """Reproduced on main: 200 with a `client_secret` that `/auth/token` exchanges for a
    bearer over every footprint this tenant publishes."""
    r = _new_partner(env, env.member)
    assert r.status_code == 403, f"member minted a partner credential: {r.text[:200]}"
    assert "client_secret" not in r.text
    assert env.db.query(PactClient).count() == 0


def test_a_member_write_token_cannot_revoke_a_partner(env):
    cid = _new_partner(env, env.owner).json()["client_id"]
    r = env.c.post(f"/pact/clients/{cid}/revoke", headers=env.member)
    assert r.status_code == 403, f"member revoked a partner: {r.text[:200]}"
    row = env.db.query(PactClient).filter(PactClient.client_id == cid).one()
    env.db.refresh(row)
    assert row.revoked is False


@pytest.mark.parametrize("who", ["auditor", "reader", "member"])
def test_only_an_administrator_can_list_the_partner_access_list(env, who):
    """`/pact/clients` names every party granted read access to this tenant's published
    data and whether each grant is live — `/tokens` for partners. On main the read token
    on an auditor user, the weakest credential in the system, listed it."""
    cid = _new_partner(env, env.owner).json()["client_id"]
    r = env.c.get("/pact/clients", headers=getattr(env, who))
    assert r.status_code == 403, f"{who} listed the partner access list: {r.text[:200]}"
    assert cid not in r.text


@pytest.mark.parametrize("who", ["owner", "admin"])
def test_an_owner_or_admin_may_still_manage_partners(env, who):
    hdr = getattr(env, who)
    r = _new_partner(env, hdr)
    assert r.status_code == 200, r.text
    creds = r.json()
    assert creds["client_secret"]
    listed = env.c.get("/pact/clients", headers=hdr)
    assert listed.status_code == 200, listed.text
    assert [i["client_id"] for i in listed.json()["items"]] == [creds["client_id"]]
    revoked = env.c.post(f"/pact/clients/{creds['client_id']}/revoke", headers=hdr)
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["revoked"] is True


# --- 3 and 4. the engagement read path resolves credentials centrally ----------------------

def test_a_revoked_organisation_key_cannot_read_the_engagement(env):
    """Reproduced on main: after `POST /organisations/revoke_key`, the revoked key was
    refused by every `current_org` route and still read the engagement and the run's
    line-item lineage, because this path never looked at `api_key_revoked`."""
    assert _reads_engagement(env, env.owner) == (200, 200)
    r = env.c.post("/organisations/revoke_key", params={"confirm_org_name": "Acme"},
                   headers=env.owner)
    assert r.status_code == 200, r.text
    assert env.c.get("/activities", headers=env.owner).status_code == 401
    assert _reads_engagement(env, env.owner) == (401, 401), \
        "a revoked organisation key still reads the engagement"


@pytest.mark.parametrize("who", ["auditor", "reader", "admin", "member"])
def test_the_owning_tenants_tokens_read_its_own_engagement(env, who):
    """Reproduced on main: 401 for every one of these. The read token on an auditor user
    is what `POST /tokens` offers an assurance firm INSTEAD of the org key, and it could
    not open the engagement it was issued for."""
    assert _reads_engagement(env, getattr(env, who)) == (200, 200)


def test_a_live_credential_is_told_not_found_and_never_to_sign_in_again(env):
    """A refused read by a WORKING credential is not a credential failure.

    Reproduced on main: every answer below was the 401 a dead credential gets, "valid
    X-API-Key (owner) or X-Assurance-Token required", although each key worked on every
    other route. A client that re-authenticates or discards its key on a 401 threw away
    a working credential, and the owner's own key was told a valid key was required.
    Another tenant's id answers exactly as a missing one, as on every other route: 404,
    with one body for both, so the 404 is no existence oracle either. The reference body
    is the sibling route's own (`revoke_access` on an unknown id), not a string written
    here."""
    reference = env.c.post("/assurance/engagements/999999/revoke_access",
                           headers=env.owner)
    assert reference.status_code == 404, reference.text
    other_key = {H: "otherkey"}
    answers = {}
    for label, hdr, eng in (("B's org key, A's engagement", other_key, env.eng),
                            ("B's read token, A's engagement", env.foreign, env.eng),
                            ("B's org key, no such engagement", other_key, 999999),
                            ("A's org key, no such engagement", env.owner, 999999),
                            ("A's member, no such engagement", env.member, 999999)):
        for suffix in ("", "/lineage"):
            r = env.c.get(f"/assurance/engagements/{eng}{suffix}", headers=hdr)
            answers[label + suffix] = (r.status_code, r.json())
    wrong = {k: a for k, a in answers.items() if a != (404, reference.json())}
    assert not wrong, wrong
    # The owning tenant's credentials still read it, so the 404 is not a blanket refusal.
    assert _reads_engagement(env, env.owner) == (200, 200)
    assert _reads_engagement(env, env.member) == (200, 200)


def test_the_assuror_token_and_the_org_key_still_read(env):
    """The negative control for the rewrite: both paths that worked before still do."""
    assuror = _grant(env, env.owner).json()["assurance_token"]
    assert _reads_engagement(env, {A: assuror}) == (200, 200)
    assert _reads_engagement(env, env.owner) == (200, 200)
    owner_view = env.c.get(f"/assurance/engagements/{env.eng}", headers=env.owner).json()
    assuror_view = env.c.get(f"/assurance/engagements/{env.eng}", headers={A: assuror}).json()
    assert "assuror_name" in owner_view["engagement"]
    assert "assuror_name" not in assuror_view["engagement"]


def _expired_assuror(e):
    """A real assuror token for this engagement whose expiry has passed."""
    hdr = {A: _grant(e, e.owner).json()["assurance_token"]}
    stored = e.db.get(AssuranceEngagement, e.eng)
    e.db.refresh(stored)
    stored.access_token_expires_at = _iso(-1)
    e.db.commit()
    return hdr


def _dead_credentials(e):
    """Credentials refused, each for a different reason: by `_resolve_principal`, and an
    assuror token refused by `_engagement_for_reader` because it has expired.

    Another tenant's LIVE token is not here. It used to be, answered with this same 401,
    which told a working credential to sign in again; it now gets the 404 every other
    route gives, one body for a foreign id and a missing one
    (`test_a_live_credential_is_told_not_found_and_never_to_sign_in_again`)."""
    db = e.db
    return {
        "garbage": {H: "not-a-key"},
        "revoked token": {H: _token(db, e.org, "rv", "read", revoked_at=_iso(-1))},
        "expired token": {H: _token(db, e.org, "ex", "read", expires_at=_iso(-1))},
        "suspended user": {H: _person(db, e.org, "gone@acme.test", "member", "sus",
                                      "read", status="suspended")},
        "expired assuror token": _expired_assuror(e),
    }


def test_dead_credentials_cannot_read_the_engagement(env):
    """Each refused for its own reason, and each must be refused here too — this path
    used to be the one place a credential did not pass through `_resolve_principal`."""
    for label, hdr in _dead_credentials(env).items():
        assert _reads_engagement(env, hdr) == (401, 401), label


def _assert_no_oracle(env, creds):
    for label, hdr in creds.items():
        for suffix in ("", "/lineage"):
            real = env.c.get(f"/assurance/engagements/{env.eng}{suffix}", headers=hdr)
            unknown = env.c.get(f"/assurance/engagements/999999{suffix}", headers=hdr)
            assert (real.status_code, real.json().get("detail")) == \
                (unknown.status_code, unknown.json().get("detail")) == \
                (401, "valid X-API-Key (owner) or X-Assurance-Token required"), \
                f"{label}{suffix}: {real.text[:160]} vs {unknown.text[:160]}"


def test_why_a_credential_failed_is_not_an_existence_oracle(env):
    """`_resolve_principal` says WHY it refused (revoked, expired, suspended). Raised only
    for an engagement that exists, that reason would tell the holder of a dead credential
    which ids are real. Every failure must answer exactly as an unknown id does.

    Checked first with the organisation live, so each credential is dead for its OWN
    reason only (an expired assuror token is otherwise valid), then again revoked."""
    creds = _dead_credentials(env)
    _assert_no_oracle(env, creds)
    o = env.db.get(Organisation, env.org.id)
    o.api_key_revoked = True
    env.db.commit()
    creds["revoked org key"] = env.owner
    creds["no credential"] = {}
    _assert_no_oracle(env, creds)


def test_the_engagement_row_never_carries_the_assuror_hash_to_a_reader(env):
    """Widening who may read must not widen what is read: no credential column leaves."""
    _grant(env, env.owner)
    stored = env.db.get(AssuranceEngagement, env.eng)
    env.db.refresh(stored)
    for who in ("auditor", "reader", "owner"):
        r = env.c.get(f"/assurance/engagements/{env.eng}", headers=getattr(env, who))
        assert stored.access_token_hash not in r.text, who
