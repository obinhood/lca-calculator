"""The hourly report names each certificate whose retirement counts in no period's report,
says why, and says what to do about it.

A retirement stored before POST /hourly/certificates/{id}/retire checked it can be against
a period the certificate was not produced in, one with no dates, or one that is not the
organisation's. No report counts such a certificate. Reproduced on main (4588278c) through
the API: a 100 kWh certificate made in hour 00 of D1 and retired for a period in 2030 was,
in D1's report, `excluded.retired_for_another_period: 1` and nothing else, the entry a
certificate rightly claimed in another period makes. Nothing said that it is claimed
nowhere, nor that it may be withdrawn and registered again (POST .../withdraw: 200).

Such certificates stay in the counts they were in (`excluded` and `reconciliation` are
pinned by other tests and add up as they did) and are named beside them, in
`certificates.retired_for_no_period`: the subset of each count, by certificate, on the
available report and the unavailable one.

The day is test_hourly_certificates_counted_once.py's: 2,600 kWh of load in GB at a
residual of 0.3 kg CO2e/kWh, and one 100 kWh certificate in hour 00.
"""
import re

import pytest
from sqlalchemy import event, text

from app import main as main_mod
from app.database import Base, _make_engine
from tests.postgres_util import BACKENDS
from tests.test_hourly_certificate_void_retirement import (COUNTED_NOWHERE, retire, stored,
                                                           undated, withdraw)
from tests.test_hourly_certificates_counted_once import (H, ONE_CERTIFICATE, cert, figures,
                                                         make_env, period, report, the_day)

NOTHING = {"certificates": 0, "kwh": 0.0, "listed": []}


@pytest.fixture(params=BACKENDS)
def env(request, tmp_path, monkeypatch):
    if request.param == "sqlite":
        engine = _make_engine(f"sqlite:///{tmp_path / 'app.db'}",
                              connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
    else:
        engine = request.getfixturevalue("postgres_engine")
    yield make_env(engine, monkeypatch)
    main_mod.app.dependency_overrides.pop(main_mod.get_db, None)
    engine.dispose()


def void_block(body):
    block = body["certificates"].get("retired_for_no_period")
    assert block is not None, sorted(body["certificates"])
    return block


def in_terms(block):
    """{term: (certificates, kWh)} of the block's certificates, empty terms left out."""
    return {t["term"]: (t["certificates"], t["kwh"]) for t in block["counted_under"]
            if t["certificates"]}


def adds_up(body):
    """The block is a part of the counts beside it, term by term, never an addition to
    them, and every certificate held is still accounted for once."""
    c = body["certificates"]
    rec = c["reconciliation"]
    assert rec["reconciles"] is True, rec
    of = {t["term"]: t for t in rec["terms"]}
    block = void_block(body)
    assert [t["term"] for t in block["counted_under"]] == list(c["excluded"])
    for t in block["counted_under"]:
        assert t["certificates"] <= c["excluded"][t["term"]] == of[t["term"]]["certificates"]
        assert t["kwh"] <= of[t["term"]]["kwh"]
    assert sum(t["certificates"] for t in block["counted_under"]) == block["certificates"]
    assert sum(t["kwh"] for t in block["counted_under"]) == pytest.approx(block["kwh"])


def test_a_certificate_claimed_nowhere_is_named_and_its_remedy_works(env):
    d1 = the_day(env, env.a)
    far = period(env, env.a, "FY2030", "2030-01-01", "2030-12-31")
    cid = cert(env, env.a).json()["id"]
    stored(env, cid, far)
    body = report(env, env.a, d1)
    assert figures(body) == COUNTED_NOWHERE
    # Counted where it always was: 100 kWh retired for another period, nothing added.
    c = body["certificates"]
    assert c["excluded"] == {"retired_for_another_period": 1, "unparseable_window": 0,
                             "outside_period": 0}
    assert c["reconciliation"]["certificate_count"] == {
        "held": 1, "retired_for_another_period": 1, "unparseable_window": 0,
        "outside_period": 0, "placed_in_the_period": 0}
    adds_up(body)
    block = void_block(body)
    remedy = (f"withdraw it (POST /hourly/certificates/{cid}/withdraw, with a reason in the "
              f"JSON body), register it again (POST /hourly/certificates), its window "
              f"corrected if that was what was wrong, and retire it against the period its "
              f"production falls in")
    assert (block["certificates"], block["kwh"], in_terms(block)) == (
        1, 100.0, {"retired_for_another_period": (1, 100.0)})
    assert block["listed"] == [{
        "certificate_id": cid, "certificate": "EnergyTagCo/GC-0001", "kwh": 100.0,
        "production_start": H[0], "production_end": H[1], "produced_in_this_period": True,
        "retired_for_period_id": far, "counted_under": "retired_for_another_period",
        "why": f"it was produced from {H[0]} to {H[1]} (UTC), outside reporting period "
               f"{far} (2030-01-01 to 2030-12-31)",
        "remedy": remedy}]
    assert "claimed in no period's report" in block["note"]
    # The refusal of a retirement gives the same reason and the same remedy.
    said = retire(env, cid, d1).json()["detail"]
    assert remedy in said and block["listed"][0]["why"] in said, said

    # Followed as printed, each step accepted.
    path = re.search(r"POST (/hourly/certificates/\d+/withdraw)", remedy).group(1)
    r = env.client.post(path, headers=env.a, json={"reason": "Retired for the wrong period."})
    assert r.status_code == 200, r.text
    again = cert(env, env.a)
    assert again.status_code == 200, again.text
    assert retire(env, again.json()["id"], d1).status_code == 200
    body = report(env, env.a, d1)
    assert figures(body) == ONE_CERTIFICATE
    assert {k: void_block(body)[k] for k in NOTHING} == NOTHING


def test_a_claim_made_in_another_period_is_not_one_made_nowhere(env):
    """The control. Made on 2 January and retired for it: excluded from D1's report as
    retired for another period, as the void one is, and claimed there."""
    d1 = the_day(env, env.a)
    d2 = period(env, env.a, "D2", "2027-01-02", "2027-01-02")
    cid = cert(env, env.a, start="2027-01-02T00:00:00",
               end="2027-01-02T01:00:00").json()["id"]
    assert retire(env, cid, d2).status_code == 200
    for pid, excluded in ((d1, 1), (d2, 0)):
        body = report(env, env.a, pid)
        assert body["certificates"]["excluded"]["retired_for_another_period"] == excluded
        assert {k: void_block(body)[k] for k in NOTHING} == NOTHING
        adds_up(body)


def mixed(env):
    """One organisation's certificates, each retired in D1's year or not; kWh are powers
    of two, so that a sum says which it holds:

        id  made            retired for            counts in   kWh
        a   D1 hour 01      -                      D1            1
        b   D1 hour 02      D1                     D1            2
        c   D1 hour 03      FY2030                 none          4
        d   D1 hour 04      a period with no dates none          8
        e   D1 hour 05      Bravo's D1             none         16
        f   unreadable      D1                     none         32
        g   3 June 2027     D1                     none         64
        h   3 June 2027     JUNE                   JUNE        128

    D1 places a and b. Retired for another period: c, d, e, h (4 + 8 + 16 + 128 = 156), of
    which h is a claim made and c, d, e (28) are not. f is an unparseable window (32) and g
    is outside the period (64), both retired for D1 and counted in no report. Counted
    nowhere: c, d, e, f, g, 5 certificates and 4 + 8 + 16 + 32 + 64 = 124 kWh.
    """
    p = {"d1": period(env, env.a, "D1", "2027-01-01", "2027-01-01"),
         "far": period(env, env.a, "FY2030", "2030-01-01", "2030-12-31"),
         "undated": undated(env),
         "theirs": period(env, env.b, "D1", "2027-01-01", "2027-01-01"),
         "june": period(env, env.a, "June", "2027-06-01", "2027-06-30")}
    june = {"start": "2027-06-03T00:00:00", "end": "2027-06-03T01:00:00"}
    ids = {}
    for n, (name, window, held) in enumerate((
            ("a", {"start": H[1], "end": H[2]}, None),
            ("b", {"start": H[2], "end": H[3]}, "d1"),
            ("c", {"start": H[3], "end": H[4]}, "far"),
            ("d", {"start": H[4], "end": H[5]}, "undated"),
            ("e", {"start": H[5], "end": H[6]}, "theirs"),
            ("f", {"start": H[6], "end": H[7]}, "d1"),
            ("g", june, "d1"), ("h", june, "june"))):
        r = cert(env, env.a, ref=f"M-{name}", kwh=float(2 ** n), **window)
        assert r.status_code == 200, r.text
        ids[name] = r.json()["id"]
        if held:
            stored(env, ids[name], p[held],
                   **({"production_end": "2027-01-01T99:00:00"} if name == "f" else {}))
    return p, ids


WHY = {"c": "outside reporting period", "d": "has no usable start_date and end_date",
       "e": "the period is not this organisation's", "f": "its production window cannot be "
       "read", "g": "outside reporting period"}


@pytest.mark.parametrize("load", [True, False])
def test_every_kind_is_listed_under_the_term_that_counts_it(env, load):
    p, ids = mixed(env)
    if load:
        r = env.client.post("/hourly/loads", headers=env.a, files={"file": (
            "l.csv", f"hour_start,kwh,grid_region\n{H[1]},1000,GB\n".encode(), "text/csv")})
        assert r.status_code == 200, r.text
    body = report(env, env.a, p["d1"])
    assert body["available"] is load
    c, block = body["certificates"], void_block(body)
    assert c["excluded"] == {"retired_for_another_period": 4, "unparseable_window": 1,
                             "outside_period": 1}
    adds_up(body)
    assert (block["certificates"], block["kwh"], in_terms(block)) == (5, 124.0, {
        "retired_for_another_period": (3, 28.0), "unparseable_window": (1, 32.0),
        "outside_period": (1, 64.0)})
    # Those made in this period first, then by id; f's window cannot be read, so whether it
    # was made in it is unknown.
    assert [(row["certificate"], row["produced_in_this_period"], row["counted_under"])
            for row in block["listed"]] == [
        ("EnergyTagCo/M-c", True, "retired_for_another_period"),
        ("EnergyTagCo/M-d", True, "retired_for_another_period"),
        ("EnergyTagCo/M-e", True, "retired_for_another_period"),
        ("EnergyTagCo/M-f", None, "unparseable_window"),
        ("EnergyTagCo/M-g", False, "outside_period")]
    for row in block["listed"]:
        name = row["certificate"][-1]
        assert (row["certificate_id"], WHY[name] in row["why"]) == (ids[name], True), row
    # The withdraw route agrees with the list, certificate by certificate.
    for name, cid in ids.items():
        assert withdraw(env, cid, "Counted nowhere.").status_code == (
            409 if name in "bh" else 200), name


def test_a_report_with_no_hours_lists_them_too(env):
    """Asked for the period with no dates, d is retired for the period asked, so it is among
    those that cannot be scoped (8 kWh), and c, e, f and g are retired for another period:
    4 + 16 + 32 + 64 = 116. Asked for a period that does not exist, all five are: 124. With
    no hours, whether any was made in the period is unknown."""
    p, ids = mixed(env)
    for asked, terms in (
            (p["undated"], {"retired_for_another_period": (4, 116.0),
                            "period_cannot_be_scoped": (1, 8.0)}),
            (999999, {"retired_for_another_period": (5, 124.0)})):
        body = report(env, env.a, asked)
        assert body["available"] is False
        adds_up(body)
        block = void_block(body)
        assert (block["certificates"], block["kwh"], in_terms(block)) == (5, 124.0, terms)
        assert [(r["certificate_id"], r["produced_in_this_period"])
                for r in block["listed"]] == [(ids[n], None) for n in "cdefg"]


def test_another_organisations_certificates_are_never_listed(env):
    p, _ = mixed(env)
    body = report(env, env.b, p["theirs"])
    assert {k: void_block(body)[k] for k in NOTHING} == NOTHING


def test_a_certificate_over_more_than_a_day_is_sent_to_the_market_instruments(env):
    """An annual certificate, stored before registration was held to a day's window, cannot
    be registered again: told to, its holder would withdraw it and be refused."""
    d1 = the_day(env, env.a)
    far = period(env, env.a, "FY2030", "2030-01-01", "2030-12-31")
    cid = cert(env, env.a).json()["id"]
    stored(env, cid, far, production_end="2028-01-01T00:00:00")
    (row,) = void_block(report(env, env.a, d1))["listed"]
    assert row["remedy"].startswith(f"withdraw it (POST /hourly/certificates/{cid}/withdraw")
    assert "register it again" not in row["remedy"]
    assert "POST /market_instruments with instrument_type=rec" in row["remedy"]
    assert row["remedy"] in retire(env, cid, d1).json()["detail"]
    assert withdraw(env, cid, "An annual certificate.").status_code == 200
    r = cert(env, env.a, end="2028-01-01T00:00:00")
    assert r.status_code == 422, r.text                     # why the usual remedy is wrong
    r = env.client.post("/market_instruments", headers=env.a, params={
        "instrument_type": "rec", "start_date": "2027-01-01", "end_date": "2027-12-31",
        "coverage_kwh": 100, "kg_co2e_per_kwh": 0, "market": "GB"})
    assert r.status_code == 200, r.text


def many(env, n, pid, start, end, tag):
    with env.engine.begin() as c:
        c.execute(text(
            "INSERT INTO granular_certificates (organisation_id, issuer, certificate_ref, "
            "production_start, production_end, kwh, grid_region, kg_co2e_per_kwh, "
            "retired_for_period_id) VALUES (:o, 'Many', :r, :s, :e, 1.0, 'GB', 0.0, :p)"),
            [{"o": env.a_id, "r": f"{tag}-{i:05d}", "s": start, "e": end, "p": pid}
             for i in range(n)])


def test_the_list_is_capped_with_those_made_in_the_period_first(env):
    """60 made in 2026 are stored before 3 made in D1; all 63 are retired for 2030. Fifty
    are listed, D1's three first, and the count is of all of them."""
    d1 = period(env, env.a, "D1", "2027-01-01", "2027-01-01")
    far = period(env, env.a, "FY2030", "2030-01-01", "2030-12-31")
    many(env, 60, far, "2026-03-01T00:00:00", "2026-03-01T01:00:00", "OLD")
    many(env, 3, far, H[3], H[4], "D1")
    block = void_block(report(env, env.a, d1))
    assert (block["certificates"], block["kwh"], len(block["listed"])) == (63, 63.0, 50)
    assert [r["certificate"] for r in block["listed"]] == (
        [f"Many/D1-{i:05d}" for i in range(3)] + [f"Many/OLD-{i:05d}" for i in range(47)])
    assert in_terms(block) == {"retired_for_another_period": (63, 63.0)}


def test_the_number_of_queries_does_not_grow_with_the_certificates(env):
    d1 = period(env, env.a, "D1", "2027-01-01", "2027-01-01")
    far = period(env, env.a, "FY2030", "2030-01-01", "2030-12-31")
    ran = []

    def count(conn, cursor, statement, *_):
        ran.append(statement)

    def queries():
        ran.clear()
        event.listen(env.engine, "before_cursor_execute", count)
        try:
            body = report(env, env.a, d1)
        finally:
            event.remove(env.engine, "before_cursor_execute", count)
        return len(ran), void_block(body)["certificates"]

    many(env, 2, far, H[3], H[4], "FEW")
    few = queries()
    many(env, 400, far, H[3], H[4], "MANY")
    more = queries()
    assert (few[1], more[1]) == (2, 402)
    assert more[0] == few[0], (few, more)
