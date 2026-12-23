"""The external assuror sees the ROLE of the tenant person who acted, never their email.

Reproduced on 12bd0d4: an assuror reading with X-Assurance-Token was served the tenant's
actor strings as recorded. The engagement view gave `user:<email>` in `concluded_by`,
`assuror_access.granted_by` and each finding's `raised_by` / `resolved_by` (`revoked_by`
too, though a revoked token no longer reads); the lineage gave it in every
`detail.declared_by.<declaration>.actor`, beside the person's numeric `actor_user_id`.

The product owner's decision (9 December 2026, "Show role only"): the assuror is shown a
role; the tenant's own credentials keep reading `user:<email>`. Pinned below: (1) no
tenant email reaches the assuror on either route; (2) each actor kind gets its label;
(3) the basis of the role is stated; (4) the owner's view is unchanged; (5) the reducer
touches nothing but actors; (6) stored data is untouched and no published hash covers the
reduced body; (7) the guard over the fullest view and the routes that admit the assuror.
Fixtures and the stopped clock are test_assuror_token_revoke's.
"""
import io
import json

import pytest
from fastapi.routing import APIRoute

from app import main as main_mod
from app.models import (
    ActivityRecord, ApiToken, AssuranceEngagement, AssuranceFinding, EmissionLineItem,
    Organisation, User,
)
from app.services import assurance as assurance_mod
from app.services.attribution import ENGINE_ACTOR, stamp_declaration
from tests.test_assuror_token_revoke import (  # noqa: F401  (env: fixture)
    A, H, T0, _iso, _person, _token, env,
)

ROLE_BASIS = "current role; the role at the time is not recorded"
ADMIN, MEMBER, OWNER = "tenant admin", "tenant member", "tenant owner"
SUSPENDED = "tenant user (account suspended)"
TOKEN, ORG_KEY = "tenant API token (no named user)", "tenant organisation key"
ENGINE = "engine"
# Free text a tenant typed: it merely CONTAINS "user:" and "@", and is theirs to show.
FREE_DESCRIPTION = "Raised for user: cfo@elsewhere.test; see user:cfo@elsewhere.test notes"
FREE_RESOLUTION = "Answered by mail to auditor@elsewhere.test"
# The declarations a line rests on, by the file its activity came from.
DECLARED = {"m.csv": MEMBER, "l.csv": SUSPENDED, "t.csv": TOKEN, "k.csv": ORG_KEY,
            "e.csv": ENGINE, "n.csv": None}
COA = "CHART_OF_ACCOUNTS"
RETIRED_WHY = "loaded from the wrong ledger extract: see the FY25 close notes"


def _upload(e, hdr, name):
    csv = ("date,category,subcategory,description,quantity,unit,geo\n"
           f"2025-01-15,electricity,,{name},1000,kWh,GB\n")
    r = e.c.post("/activities/upload_csv", headers=hdr,
                 files={"file": (name, io.BytesIO(csv.encode()), "text/csv")})
    assert r.status_code == 200, r.text


def _declare(e, hdr, name):
    r = e.c.post("/activities/scope", headers=hdr,
                 params={"scope": "2", "source_file": name})
    assert r.status_code == 200, r.text


def _activity(e, name):
    e.db.expire_all()
    return e.db.query(ActivityRecord).filter(ActivityRecord.source_file == name).one()


@pytest.fixture
def filed(env):
    """A filed engagement whose every actor field is set, by every kind of actor: a
    member, an admin, an owner, a person since suspended, a token naming no user, the
    organisation key and the engine; one declaration with no actor recorded; and a line
    whose chain is pinned to a crosswalk version the member retired."""
    e = env
    e.owner_user = {H: _person(e.db, e.org, "owner@acme.test", "owner", "own", "admin")[0]}
    leaver, e.leaver_id = _person(e.db, e.org, "leaver@acme.test", "member", "lvr", "write")
    e.leaver = {H: leaver}
    e.rw = {H: _token(e.db, e.org, "rw", "write")}
    for name in DECLARED:
        _upload(e, e.owner, name)
    _declare(e, e.member, "m.csv")
    _declare(e, e.leaver, "l.csv")
    _declare(e, e.rw, "t.csv")
    _declare(e, e.owner, "k.csv")
    for name, who in (("e.csv", ENGINE_ACTOR), ("n.csv", (None, None))):
        a = _activity(e, name)
        a.scope = "2"
        stamp_declaration(a, "scope", who, _iso(T0) if who[0] else None)
        e.db.commit()                   # before the next lookup expires the session
    # A chain pinned to a version of the tenant's own crosswalk that a PERSON retired: #150
    # froze who retired it inside the hop's reason, which the reducer did not read.
    xw = e.c.post("/crosswalks/own", headers=e.member, params={
        "from_scheme": COA, "to_scheme": "UNSPSC", "table_version": "fy25"},
        json={"source": "our ledger"}).json()["id"]
    for path, body in ((f"/crosswalks/own/{xw}/mappings",
                        [{"from_code": "6100", "to_code": "43211500"}]),
                       (f"/crosswalks/own/{xw}/retire", {"reason": RETIRED_WHY}),
                       ("/activities/crosswalk_chain", [{
                           "from_scheme": COA, "from_code": "6100", "to_scheme": "UNSPSC",
                           "table_version": "fy25"}])):
        r = e.c.post(path, headers=e.member, json=body, params={"source_file": "m.csv"}
                     if path.startswith("/activities") else None)
        assert r.status_code == 200, r.text
    run = e.c.post("/calculate/run", headers=e.owner).json()["run"]["id"]
    e.eng = e.c.post("/assurance/engagements", headers=e.owner,
                     params={"run_id": run, "standard": "ISSA_5000",
                             "level": "reasonable"}).json()["id"]
    e.run = run
    g = e.c.post(f"/assurance/engagements/{e.eng}/grant_access", headers=e.admin)
    assert g.status_code == 200, g.text
    e.assuror = {A: g.json()["assurance_token"]}

    def finding(hdr, severity, description):
        r = e.c.post(f"/assurance/engagements/{e.eng}/findings", headers=hdr,
                     params={"severity": severity}, json={"description": description})
        assert r.status_code == 200, r.text
        return r.json()["id"]

    def resolve(fid, hdr, note):
        r = e.c.post(f"/assurance/findings/{fid}/resolve", headers=hdr,
                     json={"resolution_note": note})
        assert r.status_code == 200, r.text

    resolve(finding(e.member, "minor", "f1"), e.admin, FREE_RESOLUTION)
    resolve(finding(e.leaver, "minor", "f2"), e.rw, "f2 answered")
    finding(e.owner, "observation", FREE_DESCRIPTION)
    finding(e.owner_user, "observation", "f4")
    r = e.c.post(f"/users/{e.leaver_id}/status", headers=e.admin,
                 params={"status": "suspended"})
    assert r.status_code == 200, r.text
    r = e.c.post(f"/assurance/engagements/{e.eng}/conclude", headers=e.admin,
                 params={"opinion": "qualified"}, json={"opinion_note": FREE_RESOLUTION})
    assert r.status_code == 200, r.text
    e.emails = [u.email for u in e.db.query(User).filter(User.organisation_id == e.org.id)]
    return e


def _view(e, hdr):
    r = e.c.get(f"/assurance/engagements/{e.eng}", headers=hdr)
    assert r.status_code == 200, r.text
    return r


def _lineage_pages(e, hdr, limit=2):
    """Every page of the lineage, walked by `page.has_more`."""
    pages, offset = [], 0
    while True:
        r = e.c.get(f"/assurance/engagements/{e.eng}/lineage", headers=hdr,
                    params={"limit": limit, "offset": offset})
        assert r.status_code == 200, r.text
        pages.append(r)
        if not r.json()["page"]["has_more"]:
            return pages
        offset += limit


def _declared(pages):
    """(source file, declared-by actor) for every line, from the lineage pages."""
    return sorted((li["activity"]["source_file"],
                   li["detail"]["declared_by"]["scope"]["actor"])
                  for p in pages for li in p.json()["line_items"]
                  if "declared_by" in li["detail"])


def _leaves(node, path=()):
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _leaves(v, path + (k,))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _leaves(v, path + (i,))
    else:
        yield path, node


# --- 1. no tenant email reaches the assuror --------------------------------------------------

def test_no_tenant_email_reaches_the_assuror_on_either_route(filed):
    """Reproduced on 12bd0d4: five actor fields of the view and every declared-by actor
    of the lineage named a tenant user by email. The control: the tenant reads them."""
    bodies = [_view(filed, filed.assuror)] + _lineage_pages(filed, filed.assuror)
    for r in bodies:
        leaked = [m for m in filed.emails if m in r.text]
        assert not leaked, f"{r.request.url.path}: {leaked}"
    owner = _view(filed, filed.owner).text + "".join(
        p.text for p in _lineage_pages(filed, filed.owner))
    assert {"admin@acme.test", "member@acme.test", "leaver@acme.test",
            "owner@acme.test"} <= {m for m in filed.emails if m in owner}


def test_the_assuror_is_not_shown_a_persons_id(filed):
    """`actor_user_id` is a pseudonym: with it, the assuror could match one person's acts.
    The tenant still reads it."""
    for hdr, present in ((filed.assuror, False), (filed.owner, True)):
        keys = {p[-1] for r in _lineage_pages(filed, hdr) for p, _ in _leaves(r.json())}
        assert ("actor_user_id" in keys) is present
        assert ("retired_actor_user_id" in keys) is present


# --- 2. each actor kind has its label --------------------------------------------------------

def test_every_actor_field_of_the_view_is_shown_as_a_role(filed):
    body = _view(filed, filed.assuror).json()
    eng = body["engagement"]
    assert (eng["concluded_by"], eng["assuror_access"]["granted_by"]) == (ADMIN, ADMIN)
    assert [(f["raised_by"], f["resolved_by"]) for f in body["findings"]] == [
        (MEMBER, ADMIN), (SUSPENDED, TOKEN), (ORG_KEY, None), (OWNER, None)]


def test_every_declaration_of_the_lineage_is_shown_as_a_role(filed):
    """A Scope 2 activity has a location and a market line; both carry the declaration.
    An activity declared before deciders were recorded stays NULL: never given one."""
    expected = sorted((name, who) for name, who in DECLARED.items() for _ in range(2))
    assert _declared(_lineage_pages(filed, filed.assuror)) == expected


def _retired_hops(pages):
    return [h for p in pages for li in p.json()["line_items"]
            for h in ((li["detail"].get("crosswalk") or {}).get("hops") or [])
            if "was retired at" in (h.get("unresolved_reason") or "")]


def test_who_retired_a_pinned_crosswalk_version_is_shown_as_a_role(filed):
    """Both lines of m.csv rest on the chain pinned to the version the member retired. The
    assuror reads who as a role, the tenant as recorded; the reason, when and why, alike."""
    ass, own = (_retired_hops(_lineage_pages(filed, h)) for h in (filed.assuror, filed.owner))
    assert len(ass) == len(own) == 2
    assert [h.get("retired_actor") for h in ass] == [MEMBER] * 2
    assert [h.get("retired_actor") for h in own] == ["user:member@acme.test"] * 2
    for a, o in zip(ass, own):
        assert a["unresolved_reason"] == o["unresolved_reason"]
        assert (a.get("retirement_reason"), a.get("retired_at")) == (
            RETIRED_WHY, o.get("retired_at"))


@pytest.mark.parametrize("actor,label", [
    ("user:o@t.test", OWNER), ("user:a@t.test", ADMIN), ("user:m@t.test", MEMBER),
    ("user:au@t.test", "tenant auditor"), ("user:gone@t.test", SUSPENDED),
    ("user:nobody@t.test", "tenant user (role not on record)"),
    ("user:odd@t.test", "tenant user (role not on record)"),
    ("token:17", TOKEN), ("org_key", ORG_KEY), ("engine", ENGINE),
    ("something else", "tenant credential (not recognised)"),
])
def test_the_label_for_each_kind_of_actor(actor, label):
    people = {"o@t.test": ("owner", "active"), "a@t.test": ("admin", "active"),
              "m@t.test": ("member", "active"), "au@t.test": ("auditor", "active"),
              "gone@t.test": ("admin", "suspended"), "odd@t.test": ("wizard", "active")}
    from app.services.assurance import actor_role_label
    assert actor_role_label(actor, people) == label


# --- 3. the basis of the role is stated ------------------------------------------------------

def test_both_routes_say_the_role_is_the_current_one(filed):
    for r in [_view(filed, filed.assuror)] + _lineage_pages(filed, filed.assuror):
        block = r.json()["actor_roles"]
        assert (block["shown_as"], block["role_basis"]) == ("role", ROLE_BASIS)
        assert "cannot show whether the person who raised a finding also resolved it" \
            in block["note"]


# --- 4. the tenant's own view is unchanged ---------------------------------------------------

@pytest.mark.parametrize("who", ["owner", "admin", "auditor"])
def test_the_tenants_own_view_never_passes_through_the_reducer(filed, monkeypatch, who):
    """Byte for byte: the tenant's bodies with the reducer replaced by one that fails are
    the bodies it reads, and every actor reads as recorded."""
    hdr = getattr(filed, who)
    before = [_view(filed, hdr).content] + [p.content for p in _lineage_pages(filed, hdr)]

    def must_not_run(*_a, **_k):
        raise AssertionError("the tenant's own view went through assuror_body")
    monkeypatch.setattr(assurance_mod, "assuror_body", must_not_run, raising=False)
    after = [_view(filed, hdr).content] + [p.content for p in _lineage_pages(filed, hdr)]
    assert after == before
    body = json.loads(before[0])
    assert (body["engagement"]["concluded_by"],
            body["engagement"]["assuror_access"]["granted_by"]) == (
        "user:admin@acme.test", "user:admin@acme.test")
    assert [(f["raised_by"], f["resolved_by"]) for f in body["findings"]][:2] == [
        ("user:member@acme.test", "user:admin@acme.test"),
        ("user:leaver@acme.test", f"token:{_token_id(filed)}")]
    assert "actor_roles" not in body


def _token_id(e):
    return e.db.query(ApiToken).filter(ApiToken.label == "rw").one().id


# --- 5. nothing but actors is touched --------------------------------------------------------

def test_the_reducer_touches_only_actors(filed):
    """Leaf by leaf, the assuror's view is the owner's except at the actor fields, the
    person ids it drops, `assuror_name` (already the owner's only) and `actor_roles`.
    Free text containing "user:" and "@" and `superseded_by` pass through unchanged."""
    def diff(own, ass):
        o, a = dict(_leaves(own)), dict(_leaves(ass))
        return ({p for p in o.keys() & a.keys() if o[p] != a[p]},
                set(o) - set(a), {p[0] for p in set(a) - set(o)})

    changed, dropped, added = diff(_view(filed, filed.owner).json(),
                                   _view(filed, filed.assuror).json())
    assert changed == {("engagement", "concluded_by"),
                       ("engagement", "assuror_access", "granted_by")} | {
        ("findings", i, k) for i, k in ((0, "raised_by"), (0, "resolved_by"),
                                        (1, "raised_by"), (1, "resolved_by"),
                                        (2, "raised_by"), (3, "raised_by"))}
    assert dropped == {("engagement", "assuror_name")} and added == {"actor_roles"}

    own_pages = _lineage_pages(filed, filed.owner)
    ass_pages = _lineage_pages(filed, filed.assuror)
    touched = set()
    for own, ass in zip(own_pages, ass_pages):
        changed, dropped, added = diff(own.json(), ass.json())
        assert {p[-1] for p in changed} <= {"actor", "retired_actor"} and {
            p[-1] for p in dropped} <= {"actor_user_id", "retired_actor_user_id"} and \
            added == {"actor_roles"}
        touched |= {p[-1] for p in changed | dropped}
    # The retirement's actor is a key like any other, and the fixture does carry one.
    assert {"retired_actor", "retired_actor_user_id"} <= touched

    view = _view(filed, filed.assuror).json()
    assert [f["description"] for f in view["findings"]][2] == FREE_DESCRIPTION
    assert view["findings"][0]["resolution_note"] == FREE_RESOLUTION
    assert view["engagement"]["opinion_note"] == FREE_RESOLUTION
    assert view["readiness"] == _view(filed, filed.owner).json()["readiness"]


def test_the_reducer_inherits_a_field_it_does_not_name_and_spares_text(db):
    """A field added later in the exact actor format is reduced without being named; an
    `*_actor` key is read as an actor; text that only contains "user:" or "@" is not."""
    body = {"approved_by_someday": "user:a@t.test", "declared_actor": "org_key",
            "nested": [{"who": "token:9"}], "mapped": {"user:a@t.test": 3},
            "note": "user: a@t.test", "mail": "a@t.test", "said": "ask user:a@t.test",
            "superseded_by": "ISSA_5000", "triggered_by": "backstop", "engine": "engine",
            "resolved_by": None, "created_by_user_id": 4}
    org = Organisation(name="T", api_key_hash="x")
    db.add(org); db.commit()
    db.add(User(organisation_id=org.id, email="a@t.test", role="admin", status="active"))
    db.commit()
    from app.services.assurance import assuror_body
    out = assuror_body(db, org.id, body)
    assert {k: out[k] for k in body if k in out} == {
        "approved_by_someday": ADMIN, "declared_actor": ORG_KEY,
        "nested": [{"who": TOKEN}], "mapped": {ADMIN: 3},
        "note": "user: a@t.test", "mail": "a@t.test", "said": "ask user:a@t.test",
        "superseded_by": "ISSA_5000", "triggered_by": "backstop", "engine": "engine",
        "resolved_by": None}
    assert "created_by_user_id" not in out
    assert body["approved_by_someday"] == "user:a@t.test", "the input was rewritten"
    # Two actors keying one mapping, both admins: merging them would silently lose one.
    db.add(User(organisation_id=org.id, email="b@t.test", role="admin", status="active"))
    db.commit()
    with pytest.raises(ValueError, match="share a role"):
        assuror_body(db, org.id, {"by": {"user:a@t.test": 1, "user:b@t.test": 2}})


def _as_150(version, actor, why):
    """A hop reason as #150 froze it, who retired the version written into the prose."""
    return (f"version {version!r} of this organisation's own {COA} -> UNSPSC table was "
            f"retired at 2026-12-22T23:05:38.331396+00:00 by {actor}: {why}. A retired "
            f"table answers no new lookup and no other table is substituted: pin a live "
            f"version")


def test_the_actor_a_frozen_hop_reason_names_is_reduced_exactly_and_nothing_else(db):
    """Only the slot #150 wrote the actor into is reduced, by the actor grammar: an address
    another extends (by '.uk', or by ': hr', so the longer is tried first), one holding
    ': ', a person since suspended, one not on the user table, a token, the key. The ':'
    after the actor and the tenant's version and reason, which may hold "user:" text of
    their own, are kept exactly. The version is as #150 wrote it, its repr(): quoted for a
    string, bare for the number or boolean a chain's JSON pinned, which it took as it came.
    Under any other key, or in an xw-v5 sentence whose reason opens with "by ...", the same
    text is the tenant's."""
    org = Organisation(name="T", api_key_hash="x")
    db.add(org); db.commit()
    for email, role, status in (("jo@t.test", "admin", "active"),
                                ("jo@t.test.uk", "owner", "active"),
                                ("jo@t.test: hr", "member", "active"),
                                ("a: b@t.test", "auditor", "active"),
                                ("gone@t.test", "member", "suspended")):
        db.add(User(organisation_id=org.id, email=email, role=role, status=status))
    db.commit()
    why = "loaded twice: ask user:jo@t.test or user:cfo@elsewhere.test"
    fake = "fy25's table was retired at 5 by user:jo@t.test: "
    cases = [("fy25", "user:jo@t.test", ADMIN),
             ("fy25", "user:jo@t.test.uk", OWNER),
             ("fy25", "user:jo@t.test: hr", MEMBER),
             ("fy25", "user:a: b@t.test", "tenant auditor"),
             ("fy25", "user:gone@t.test", SUSPENDED),
             ("fy25", "user:nobody@else.test", assurance_mod.UNRESOLVED_LABEL),
             ("fy25", "token:17", TOKEN),
             ("fy25", "org_key", ORG_KEY),
             (fake, "user:jo@t.test", ADMIN)]
    cases += [(pin, "user:jo@t.test", ADMIN)
              for pin in (2025, -5, 2026.5, 1e20, True, float("inf"))]
    for version, actor, label in cases:
        frozen = _as_150(version, actor, why)
        out = assurance_mod.assuror_body(db, org.id, {"hops": [{"unresolved_reason": frozen,
                                                                "note": frozen}]})
        hop = out["hops"][0]
        assert hop["unresolved_reason"] == _as_150(version, label, why), (actor, hop)
        assert hop["note"] == frozen                              # tenant text, as typed
    for version in ("'fy25'", "2025"):
        now = (f"version {version} of this organisation's own CHART_OF_ACCOUNTS -> UNSPSC "
               f"table was retired at 2026-12-22T23:05:38.331396+00:00: by user:jo@t.test: "
               f"twice. A retired table answers no new lookup and no other table is "
               f"substituted: pin a live version")
        out = assurance_mod.assuror_body(db, org.id, {"unresolved_reason": now})
        assert out["unresolved_reason"] == now


# --- 6. render time only ---------------------------------------------------------------------

def test_reading_as_the_assuror_changes_nothing_stored_and_no_hash_covers_it(filed):
    """The rows keep `user:<email>`, the frozen lines keep their bytes, the tenant's
    evidence pack keeps its content_hash, and neither route publishes a hash or an ETag
    that could have been computed over the reduced body."""
    def stored():
        filed.db.expire_all()
        eng = filed.db.get(AssuranceEngagement, filed.eng)
        return ((eng.concluded_actor, eng.access_granted_actor),
                [(f.raised_actor, f.resolved_actor) for f in filed.db.query(
                    AssuranceFinding).filter(AssuranceFinding.engagement_id == eng.id)],
                [li.details for li in filed.db.query(EmissionLineItem).filter(
                    EmissionLineItem.run_id == filed.run).order_by(EmissionLineItem.id)])

    def pack_hash():
        r = filed.c.get("/assurance/evidence_pack", headers=filed.owner,
                        params={"run_id": filed.run, "uncertainty_iterations": 1000})
        assert r.status_code == 200, r.text
        return r.json()["pack"]["content_hash"], r.json()["pack"]["current_state_hash"]

    rows, h = stored(), pack_hash()
    reads = [_view(filed, filed.assuror)] + _lineage_pages(filed, filed.assuror)
    assert stored() == rows and pack_hash() == h
    assert rows[0] == ("user:admin@acme.test", "user:admin@acme.test")
    for r in reads:
        assert "etag" not in r.headers
        assert not [p for p, _ in _leaves(r.json()) if any("hash" in str(k) for k in p)]


def test_the_assuror_token_cannot_read_the_evidence_pack(filed):
    """The pack is the tenant's: it still names people, and a pack the tenant hands over
    carries their emails. The assuror's token is refused it however it is sent."""
    token = filed.assuror[A]
    for hdr in ({A: token}, {H: token}):
        r = filed.c.get("/assurance/evidence_pack", headers=hdr,
                        params={"run_id": filed.run})
        assert r.status_code == 401, r.text


# --- 7. the guard ----------------------------------------------------------------------------

ASSUROR_ROUTES = {("GET", "/assurance/engagements/{engagement_id}"),
                  ("GET", "/assurance/engagements/{engagement_id}/lineage")}


def test_the_routes_that_admit_the_assuror_are_the_ones_guarded_here():
    """A route that takes X-Assurance-Token must answer through `_reader_response` and
    be added to the guard below; a new one fails here until it is."""
    admitting = {(m, r.path) for r in main_mod.app.routes if isinstance(r, APIRoute)
                 and "x_assurance_token" in r.endpoint.__code__.co_varnames
                 for m in r.methods}
    assert admitting == ASSUROR_ROUTES


def test_guard_no_tenant_email_anywhere_in_the_fullest_assuror_view(filed):
    """Every actor field set, by every kind of actor, every lineage page walked: no
    tenant user's email appears anywhere the assuror can read."""
    assert len(filed.emails) >= 6
    texts = [_view(filed, filed.assuror).text] + [
        p.text for p in _lineage_pages(filed, filed.assuror, limit=1)]
    leaked = sorted({m for t in texts for m in filed.emails if m in t})
    assert leaked == [], f"tenant emails reached the assuror: {leaked}"
