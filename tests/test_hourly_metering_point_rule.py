"""One rule for what a metering point may be, where load is stored and where meters are
registered.

Reproduced on main (06516aa) through the API: the register refuses a metering point
longer than 1,024 characters or holding a control character, but load was stored under
one. A CSV row naming the meter "SITE<TAB>B" (a quoted cell) was accepted, 24 of 24; the
period then read register_incomplete, and the remedy the report gave, "Register each (POST
/hourly/meters)", answered 400. A Green Button import stored such a point (a caller's
metering_point, or a usage point's derived name over 1,024 characters) the same way, and
with register_meters=true the whole file was refused without saying which point failed.

Now the load store applies the register's own rule (hourly_load_store.point_refusal): a
CSV row under such a point is refused with the register's message, a Green Button import
refuses a caller's point naming it (400) and a usage point whose derived name fails
(naming it, storing the rest), and the report, for rows stored before, names the way out
the API does accept: delete them and upload them again under a point it accepts.
"""
import io
import itertools

import pytest
from hypothesis import example, given, strategies as st
from sqlalchemy import text

from app.models import HourlyLoad
from tests.green_button_util import BASE, T0, URL, feed, hourly, reading, usage_point
from tests.meter_register_util import D2, api, csv_upload, register, report, rows_for

RULE = "metering_point must be at most 1024 characters with no control characters"
BAD = ["SITE\tB", "M" * 1025]
POINT = BASE.split("://")[1] + "/RetailCustomer/9B6C7066/UsagePoint/"   # + usage point id
_ORGS = itertools.count()


@pytest.fixture
def env():
    yield from api()


def _cell(point):
    return '"' + point.replace('"', '""') + '"'


def _upload(env, rows, hdr=None):
    body = "\n".join(["hour_start,kwh,grid_region,metering_point"] + rows).encode()
    return env["client"].post("/hourly/loads", headers=hdr or env["hdr"],
                              files={"file": ("l.csv", io.BytesIO(body), "text/csv")})


def _stored_points(env, org_id):
    with env["Session"]() as s:
        return sorted(r[0] for r in s.execute(text(
            "SELECT DISTINCT metering_point FROM hourly_loads WHERE organisation_id = :o"),
            {"o": org_id}))


def _gb(env, raw, **params):
    return env["client"].post(URL, headers=env["hdr"], params={"grid_region": "GB", **params},
                              files={"file": ("gb.xml", raw, "application/atom+xml")})


def _day(up_id):
    return usage_point(up_id, [reading("01", hourly([1000] * 24, start=T0))])


# --- the CSV upload -------------------------------------------------------------------------

@pytest.mark.parametrize("point", BAD, ids=["embedded_tab", "1025_chars"])
def test_the_csv_upload_refuses_each_row_under_a_point_the_register_refuses(env, point):
    """On main: accepted 24, rejected 0. The meter beside it in the same file is stored:
    the refusal is per row, as every other row rule is."""
    r = _upload(env, [f"{h},10,GB,{_cell(point)}" for h in D2] + rows_for("SITE B", D2, 10))
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["accepted"], body["rejected"]) == (24, 24)
    assert {x["reason"].split(":")[0] for x in body["rejections"]} == {RULE}
    assert _stored_points(env, env["org_id"]) == ["SITE B"]
    # The register refuses exactly that point, with the same words.
    refused = env["client"].post("/hourly/meters", headers=env["hdr"],
                                 params={"metering_point": point})
    assert refused.status_code == 400 and refused.json()["detail"] == RULE


@given(point=st.one_of(
    st.text(alphabet=st.characters(min_codepoint=0, max_codepoint=0x7f)
            | st.sampled_from("\x85\xa0\u2028\u00e9"), max_size=8),
    st.integers(min_value=1020, max_value=1030).map(lambda n: "M" * n)))
@example(point="SITE\tB")
@example(point="M" * 1025)
@example(point="M" * 1024)
def test_every_point_the_csv_upload_stores_can_be_registered(env, point):
    """The property the two rules failed: whatever point an upload stores, POST
    /hourly/meters takes it. Each example is a new organisation."""
    made = env["client"].post("/organisations", params={"name": f"P{next(_ORGS)}"}).json()
    hdr = {"X-API-Key": made["api_key"]}
    _upload(env, [f"2027-01-02T00:00:00,1,GB,{_cell(point)}"], hdr=hdr)
    for stored in _stored_points(env, made["id"]):
        r = env["client"].post("/hourly/meters", headers=hdr,
                               params={"metering_point": stored})
        assert r.status_code == 200, (stored, r.text)


# --- the Green Button import ----------------------------------------------------------------

@pytest.mark.parametrize("register_meters", [False, True], ids=["plain", "register_meters"])
def test_a_green_button_import_refuses_a_callers_point_the_register_refuses_naming_it(
        env, register_meters):
    """On main: stored without register_meters (200), and refused with it naming no point."""
    params = {"metering_point": "HOME\x01"}
    if register_meters:
        params["register_meters"] = "true"
    r = _gb(env, feed(_day("UPA")), **params)
    assert r.status_code == 400, r.text
    assert "'HOME\\x01'" in r.json()["detail"] and RULE in r.json()["detail"]
    assert _stored_points(env, env["org_id"]) == []


def test_a_usage_point_whose_derived_name_the_register_refuses_is_refused_naming_it(env):
    """Two usage points, one whose host-qualified href is 1,083 characters. On main, with
    register_meters=true, the whole file was refused (400) naming no point. Now that
    usage point alone is refused, named, and the other is stored and registered: the
    import never meets a point it cannot register."""
    register(env, "HQ")
    long_id = "L" * 1000
    r = _gb(env, feed(_day("OK"), _day(long_id)), register_meters="true",
            active_from="2027-01-01")
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["refused_sources"]) == 1, body["refused_sources"]
    refused = body["refused_sources"][0]
    assert refused["metering_point"] == POINT + long_id
    assert RULE in refused["reason"] and "1083 characters" in refused["reason"]
    assert refused["reason"].count(long_id[:40]) >= 1 and refused["hours"] == 24
    assert body["metering_points"] == [POINT + "OK"]
    assert body["meter_register"]["registered_by_this_import"] == [POINT + "OK"]
    assert _stored_points(env, env["org_id"]) == [POINT + "OK"]
    with env["Session"]() as s:
        assert [m for (m,) in s.execute(text("SELECT metering_point FROM hourly_meters "
                                             "ORDER BY id"))] == ["HQ", POINT + "OK"]
    # And every point a Green Button import stores can be registered by hand too.
    again = _gb(env, feed(_day("OTHER"), _day(long_id)))
    assert again.status_code == 200, again.text
    for stored in again.json()["metering_points"]:
        assert env["client"].post("/hourly/meters", headers=env["hdr"],
                                  params={"metering_point": stored}).status_code == 200


# --- load stored under such a point before this rule ----------------------------------------

def test_the_report_names_the_way_out_for_load_already_stored_under_such_a_point(env):
    """Rows main stored under "SITE<TAB>B". The report no longer offers to register a point
    the register refuses: it names the rows' deletion and a re-upload, and following that
    verifies the period."""
    register(env, "A")
    csv_upload(env, rows_for("A", D2, 10))
    with env["Session"]() as s:
        s.add_all(HourlyLoad(organisation_id=env["org_id"], metering_point="SITE\tB",
                             hour_start=h, kwh=10.0, grid_region="GB") for h in D2)
        s.commit()
    cov = report(env, env["d2"])["hour_coverage"]
    reg = cov["meter_register"]
    assert cov["meter_set"] == "register_incomplete"
    assert reg["with_load_not_in_register"] == [{
        "metering_point": "SITE\tB", "entity_id": None, "register": "not_registered",
        "metering_point_refused": RULE}]
    for said in (cov["warning"], reg["note"]):
        assert "DELETE /hourly/loads?metering_point=" in said, said
        assert "Register each (POST /hourly/meters)" not in said
        assert "register each (POST /hourly/meters)" not in said
    # The way out it names is one the API accepts.
    gone = env["client"].delete("/hourly/loads", headers=env["hdr"],
                                params={"metering_point": "SITE\tB"})
    assert gone.status_code == 200, gone.text
    csv_upload(env, rows_for("SITE B", D2, 10))
    register(env, "SITE B")
    assert report(env, env["d2"])["hour_coverage"]["meter_set"] == \
        "verified_against_register"


def _stored_before_the_rule(env, raw, metering_point=None):
    """A file's hours stored as main stored them, with no metering-point rule: the
    parser's own rows, under the names and source it gives them. Returns that name."""
    from app.services.green_button import SOURCE_FORMAT, parse_green_button
    rows = parse_green_button(raw, metering_point)["rows"]
    with env["Session"]() as s:
        s.add_all(HourlyLoad(
            organisation_id=env["org_id"], metering_point=r["metering_point"],
            hour_start=r["hour_start"], kwh=r["kwh"], grid_region="GB",
            source_file="gb.xml", source_format=SOURCE_FORMAT, source_ref=r["source_ref"],
            estimated_kwh=r["estimated_kwh"]) for r in rows)
        s.commit()
    (point,) = {r["metering_point"] for r in rows}
    return point


@pytest.mark.parametrize("up_id, named", [("L" * 1000, None), ("UPX", "HOME\x01")],
                         ids=["derived_name_too_long", "callers_name_with_control_char"])
def test_a_usage_point_stored_under_such_a_point_before_this_rule_is_told_the_way_out(
        env, up_id, named):
    """Hours main stored under a point the register refuses: a usage point's 1,083
    character href, or a caller's name holding a control character. Before this fix
    every refusal sent the caller to another refusal: the import as it was (422) said to
    import under another name; that (422) said to import under the stored name, as a
    second copy would count it twice; and that answered 400, naming a point the register
    refuses. None named the way out, which the API accepts: delete those hours, then
    import again. Each refusal now names it, and following it stores the hours once."""
    raw = feed(_day(up_id))
    stored = _stored_before_the_rule(env, raw, named)
    as_named = _gb(env, raw, metering_point=stored)
    assert as_named.status_code == 400 and RULE in as_named.json()["detail"]
    for refusal in (_gb(env, raw), _gb(env, raw, metering_point="HOME")):
        assert refusal.status_code == 422, refusal.text
        detail = refusal.json()["detail"]
        assert "DELETE /hourly/loads?metering_point=" in detail, detail
        assert f"metering_point='{stored}'" not in detail
        assert f"metering_point={stored!r}" not in detail
    assert _stored_points(env, env["org_id"]) == [stored]
    gone = env["client"].delete("/hourly/loads", headers=env["hdr"],
                                params={"metering_point": stored})
    assert gone.status_code == 200 and gone.json()["deleted"] == 24, gone.text
    again = _gb(env, raw, metering_point="HOME")
    assert again.status_code == 200 and again.json()["accepted"] == 24, again.text
    assert _stored_points(env, env["org_id"]) == ["HOME"]


def test_a_usage_point_with_nothing_stored_is_not_told_to_delete_anything(env):
    """The control: the same refused href with no hours stored before. There is nothing to
    delete, so none is named, and the advice it gives, a name the register accepts, is
    taken as it stands."""
    raw = feed(_day("L" * 1000))
    refusal = _gb(env, raw)
    assert refusal.status_code == 422, refusal.text
    assert "DELETE" not in refusal.json()["detail"]
    assert "metering_point=<a name the register accepts>" in refusal.json()["detail"]
    again = _gb(env, raw, metering_point="HOME")
    assert again.status_code == 200 and again.json()["accepted"] == 24, again.text


def test_a_registrable_unregistered_point_is_still_told_to_register(env):
    """The control: the same report over a point the register accepts keeps the remedy it
    always gave, and names no deletion."""
    register(env, "A")
    csv_upload(env, rows_for("A", D2, 10) + rows_for("SITE B", D2, 10))
    cov = report(env, env["d2"])["hour_coverage"]
    assert "Register each (POST /hourly/meters)" in cov["warning"]
    assert "DELETE /hourly/loads" not in cov["warning"]
    assert "metering_point_refused" not in cov["meter_register"]["with_load_not_in_register"][0]
