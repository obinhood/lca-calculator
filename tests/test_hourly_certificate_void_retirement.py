"""A certificate retired against a period it was not produced in counts in no period's
report, so it may be withdrawn and claimed again where it belongs; every remedy the API
prints on the way is one it then accepts.

main's retire route stored such retirements (H4: 200 for a period the certificate's
hours are outside, and for a period with no dates). This branch refuses them, but a
retirement stored before it stays. Reproduced through the API on this branch before this
change (e11cad7), over a retirement stored as main stored it: re-retiring it against the
same period printed 'Retire it against the period its production falls in'; retiring it
there was 409 'already retired against period N'; withdrawing it was 409 'a retired
certificate ... is not withdrawn'. The certificate had no way out, and stayed out of its
own period's report.

Every figure is the day of tests/test_hourly_certificates_counted_once.py: 2,600 kWh of
load in GB at a residual of 0.3 kg CO2e/kWh, and one 100 kWh certificate in hour 00.
"""
import pytest
from sqlalchemy import text

from app.models import ReportingPeriod
from tests.test_hourly_certificates_counted_once import (  # noqa: F401 (env, a fixture)
    ONE_CERTIFICATE, cert, env, figures, period, report, the_day)

RETIRED_AT = "2026-12-01T09:00:00"
# Out of its own period's report and in no other: all 2,600 kWh at the residual,
# 2,600 x 0.3 = 780.0 kg, nothing matched.
COUNTED_NOWHERE = (0.0, 0.0, 780.0)


def retire(env, cid, pid):
    return env.client.post(f"/hourly/certificates/{cid}/retire", headers=env.a,
                           params={"reporting_period_id": pid})


def withdraw(env, cid, reason):
    return env.client.post(f"/hourly/certificates/{cid}/withdraw", headers=env.a,
                           json={"reason": reason})


def stored(env, cid, pid, **window):
    """A retirement as main's route stored it, and a window as an older writer did."""
    with env.engine.begin() as c:
        sets = "".join(f", {column} = :{column}" for column in window)
        c.execute(text(f"UPDATE granular_certificates SET retired_for_period_id = :p, "
                       f"retired_at = :at{sets} WHERE id = :i"),
                  {"p": pid, "at": RETIRED_AT, "i": cid, **window})


def undated(env):
    with env.Session() as s:
        p = ReportingPeriod(organisation_id=env.a_id, label="undated")
        s.add(p)
        s.commit()
        return p.id


@pytest.mark.parametrize("kind,why", [
    ("outside", "it was produced from 2027-01-01T00:00:00 to 2027-01-01T01:00:00 (UTC), "
                "outside reporting period"),
    ("undated", "has no usable start_date and end_date"),
    ("unreadable", "its production window cannot be read ('2027-01-01T00:00:00' to "
                   "'2027-01-01T99:00:00')"),
    # 03:00 to 01:00 UTC: after the start as a string, so the CHECK let it in; the report
    # reads no window whose end is not after its start.
    ("backwards", "its production window cannot be read ('2027-01-01T01:00:00-02:00' to "
                  "'2027-01-01T01:00:00Z')"),
])
def test_a_retirement_that_counts_in_no_period_is_withdrawn_and_claimed_where_it_belongs(
        env, kind, why):
    d1 = the_day(env, env.a)
    cid = cert(env, env.a).json()["id"]          # 100 kWh, produced 2027-01-01 00:00-01:00
    assert figures(report(env, env.a, d1)) == ONE_CERTIFICATE
    if kind == "outside":
        held = period(env, env.a, "FY2026", "2026-01-01", "2026-12-31")
        stored(env, cid, held)
    elif kind == "undated":
        held = undated(env)
        stored(env, cid, held)
    elif kind == "unreadable":                    # its own period, but no hour to be in
        held = d1
        stored(env, cid, held, production_end="2027-01-01T99:00:00")
    else:
        held = d1
        stored(env, cid, held, production_start="2027-01-01T01:00:00-02:00",
               production_end="2027-01-01T01:00:00Z")
    assert figures(report(env, env.a, d1)) == COUNTED_NOWHERE

    remedy = (f"withdraw it (POST /hourly/certificates/{cid}/withdraw, with a reason in the "
              f"JSON body), register it again (POST /hourly/certificates)")
    for pid in sorted({held, d1}):
        r = retire(env, cid, pid)
        assert r.status_code == 409, r.text
        detail = r.json()["detail"]
        assert (f"already retired against period {held}, and that retirement counts in no "
                f"period's report: ") in detail, detail
        assert why in detail and remedy in detail, detail
    # A duplicate's 409 sends it the same way.
    r = cert(env, env.a, "energytagco")
    assert r.status_code == 409, r.text
    assert f"withdraw it (POST /hourly/certificates/{cid}/withdraw)" in r.json()["detail"]

    # Followed as printed: withdrawn, the retirement kept in the record, ...
    w = withdraw(env, cid, "Retired against a period it was not produced in.")
    assert w.status_code == 200, w.text
    assert f"retirement against period {held} counted in no period's report" \
        in w.json()["note"], w.json()
    (record,) = env.client.get("/hourly/certificate_withdrawals",
                               headers=env.a).json()["items"]
    assert (record["certificate_id"], record["retired_for_period_id"],
            record["retired_at"]) == (cid, held, RETIRED_AT)
    # ... registered again, and retired against D1, where it counts once.
    again = cert(env, env.a)
    assert again.status_code == 200, again.text
    done = retire(env, again.json()["id"], d1)
    assert done.status_code == 200 and done.json()["retired_for_period_id"] == d1, done.text
    assert figures(report(env, env.a, d1)) == ONE_CERTIFICATE


def test_a_retirement_that_counts_is_never_withdrawn(env):
    """The control: the same steps over a retirement stored the same way, in the period
    the certificate was produced in. It is a claim made, and nothing moves."""
    d1 = the_day(env, env.a)
    fy2026 = period(env, env.a, "FY2026", "2026-01-01", "2026-12-31")
    cid = cert(env, env.a).json()["id"]
    stored(env, cid, d1)
    assert figures(report(env, env.a, d1)) == ONE_CERTIFICATE
    r = retire(env, cid, fy2026)
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == (
        f"certificate already retired against period {d1}; retiring it again would be "
        f"the double count this guard prevents")
    for r in (cert(env, env.a, "energytagco"), withdraw(env, cid, "Changed our mind.")):
        assert r.status_code == 409, r.text
        assert "/withdraw" not in r.json()["detail"], r.text
        assert f"retired against period {d1}" in r.json()["detail"], r.text
    assert retire(env, cid, d1).status_code == 200
    assert env.client.get("/hourly/certificate_withdrawals",
                          headers=env.a).json()["items"] == []
    assert figures(report(env, env.a, d1)) == ONE_CERTIFICATE
