"""Who minted the credential a named person acted with — split out of attribution.py.

A judgement records the PERSON who made it. Whoever holds a credential that vouched for
that person (minted their token, or created their account) can act as them, so the
reviewer-identity measure discloses, for every judgement naming a person, how far that
person's credentials are from one naming no person. Moved here unchanged when the record
classes grew past what one module could hold; attribution.py calls `credential_issuance`.
"""
from typing import Optional

from sqlalchemy.orm import Session

from .attribution import ENGINE, IMPERSONAL, NAMED_PERSON, actor_kind


def _vouchers(db: Session, organisation_id: int, user_id: int) -> list:
    """Every recorded edge saying who could act as this user, or who made them one: the
    minter of each of their tokens, and the creator of their account. (actor, user_id)."""
    from ..models import ApiToken, User
    edges = [(t.issued_by, t.issued_by_user_id) for t in db.query(ApiToken).filter(
        ApiToken.organisation_id == organisation_id, ApiToken.user_id == user_id)]
    u = db.get(User, user_id)
    if u is None or u.organisation_id != organisation_id:
        # The user row is gone or belongs elsewhere: nothing about who vouched for them
        # can be read, which is unknown — never clean.
        edges.append((None, None))
    else:
        edges.append((u.created_by, u.created_by_user_id))
    return edges


def trace_to_root(db: Session, organisation_id: int, user_id: Optional[int]) -> dict:
    """Follow who minted a person's credentials — and who minted THEIR minter's — back to
    the first link that is not a person.

    One hop is not enough. The shared key creates an owner and mints the owner's token
    (and so holds its secret); with that token it mints a token for a second user; acting
    as that second user, the first version of this check saw a token minted by a PERSON
    and disclosed nothing. Every tenant is bootstrapped by the shared key, so the chain
    always ends there eventually — which is why the result is the number of HOPS, not a
    yes/no: one hop is "the shared key minted this person's own credential", more hops is
    the normal bootstrap with people in between.

    Breadth-first, so `hops_to_no_person` is the SHORTEST chain. An edge with no recorded
    minter, or one naming a person who cannot be joined, is UNRECORDED at that hop — never
    clean. A chain that only ever leads back into people already visited (a cycle) has no
    root anyone can name, and is reported as unrecorded too.
    """
    out = {"hops_to_no_person": None, "unrecorded_at_hop": None}
    if user_id is None:
        out["unrecorded_at_hop"] = 1
        return out
    seen, frontier, hop = {user_id}, [user_id], 1
    while frontier and (out["hops_to_no_person"] is None or out["unrecorded_at_hop"] is None):
        nxt = []
        for uid in frontier:
            for actor, actor_uid in _vouchers(db, organisation_id, uid):
                kind = actor_kind(actor)
                if kind == NAMED_PERSON and actor_uid is not None:
                    if actor_uid not in seen:
                        seen.add(actor_uid)
                        nxt.append(actor_uid)
                elif kind in (IMPERSONAL, ENGINE):
                    if out["hops_to_no_person"] is None:
                        out["hops_to_no_person"] = hop
                elif out["unrecorded_at_hop"] is None:
                    out["unrecorded_at_hop"] = hop
        frontier, hop = nxt, hop + 1
    if out["hops_to_no_person"] is None and out["unrecorded_at_hop"] is None:
        out["unrecorded_at_hop"] = hop          # a closed cycle: no nameable root
    return out


def credential_issuance(db: Session, organisation_id: int, rows: list) -> dict:
    """Of the named-person judgements, how many trace — through any number of people — to
    a credential naming no person, and at how many hops; and how many pass through a
    minter that was never recorded.

    DISCLOSED, NOT A VERDICT. The shared key bootstrapping the first owner is the designed
    path, so nearly every chain ends there; the hop count is what separates "the shared
    key minted this person's own token" (1) from the ordinary bootstrap (2 and more). A
    judgement records the person, not which of their tokens, so every credential the
    person holds is followed — an upper bound, the conservative direction.
    """
    named = [uid for actor, _at, uid in rows if actor_kind(actor) == NAMED_PERSON]
    traces = {u: trace_to_root(db, organisation_id, u) for u in set(named)}
    by_hops, unrecorded = {}, 0
    for u in named:
        t = traces[u]
        if t["hops_to_no_person"] is not None:
            k = str(t["hops_to_no_person"])
            by_hops[k] = by_hops.get(k, 0) + 1
        if t["unrecorded_at_hop"] is not None:
            unrecorded += 1
    return {"named_person_judgements": len(named),
            "traced_to_a_credential_naming_no_person": sum(by_hops.values()),
            "by_hops_to_a_credential_naming_no_person": dict(sorted(by_hops.items(),
                                                                    key=lambda kv: int(kv[0]))),
            "passing_through_an_unrecorded_minter": unrecorded}
