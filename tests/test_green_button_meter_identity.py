"""Which meter a Green Button hour belongs to, and when an import may replace one.

The defect these pin, reproduced in review of PR #116: the importer named a meter after
the LAST segment of its UsagePoint href, and utilities number usage points from 1. Site
A (2 + 2 kWh) and site B (3 + 3 kWh), both `UsagePoint/1`, shared one name; B silently
overwrote A, and the matching report showed 6.0 kWh of load where 10.0 was used — with
nothing in B's response saying anything had been replaced.
"""
import pytest

from tests.green_button_util import (
    COMMERCIAL, RESIDENTIAL, RESIDENTIAL_METER, api_env, feed, hourly, post,
    read_fixture, reading, usage_point,
)

RELATIVE = "/espi/1_1/resource/RetailCustomer/1"      # host-relative, as some utilities emit
RELATIVE_METER = "espi/1_1/resource/RetailCustomer/1/UsagePoint/1"
H00, H01, H02 = "2027-01-01T00:00:00", "2027-01-01T01:00:00", "2027-01-01T02:00:00"


@pytest.fixture
def env():
    yield from api_env()


def _total(client, hdr, period):
    return client.get("/reports/hourly_scope2", headers=hdr,
                      params={"reporting_period_id": period}).json()["cfe"]["total_load_kwh"]


def _kwh(rows):
    return {k: r.kwh for k, r in rows().items()}


def test_two_meters_both_numbered_1_at_different_utilities_are_both_kept(env):
    """2+2 kWh at one utility, 3+3 at another, both `UsagePoint/1`. Load: 10.0 kWh."""
    client, hdr, period, rows = env
    a = feed(usage_point("1", [reading("01", hourly([2000, 2000]))]),
             customer="https://utility-a.example/espi/1_1/resource/RetailCustomer/1")
    b = feed(usage_point("1", [reading("01", hourly([3000, 3000]))]),
             customer="https://utility-b.example/espi/1_1/resource/RetailCustomer/1")
    assert post(client, hdr, a).status_code == 200
    rb = post(client, hdr, b)
    assert rb.status_code == 200 and rb.json()["replaced"] == 0
    assert sorted(_kwh(rows).values()) == [2.0, 2.0, 3.0, 3.0]
    assert _total(client, hdr, period) == 10.0


def test_a_shared_host_relative_name_from_another_source_is_refused_not_replaced(env):
    """Relative hrefs drop the host, so two utilities can produce the SAME name. The
    second file's UsagePoint has a different atom id (mRID): a different source. Its
    hours are refused, A's 2+2 kWh stand, and the total stays 4.0, not 6.0."""
    client, hdr, period, rows = env
    a = feed(usage_point("1", [reading("01", hourly([2000, 2000]))],
                        entry_id="urn:uuid:aaaaaaaa-0000-4000-8000-000000000001"),
             customer=RELATIVE)
    b = feed(usage_point("1", [reading("01", hourly([3000, 3000]))],
                        entry_id="urn:uuid:bbbbbbbb-0000-4000-8000-000000000002"),
             customer=RELATIVE)
    assert post(client, hdr, a).status_code == 200
    rb = post(client, hdr, b)
    assert rb.status_code == 422
    reasons = {x["reason"] for x in rb.json()["error"]["context"]["rejections"]}
    assert len(reasons) == 1 and "from a different source" in reasons.pop()
    assert _kwh(rows) == {(RELATIVE_METER, H00): 2.0, (RELATIVE_METER, H01): 2.0}
    assert _total(client, hdr, period) == 4.0


def test_naming_the_meter_is_how_a_caller_says_two_sources_are_one_meter(env):
    client, hdr, _, rows = env
    a = feed(usage_point("1", [reading("01", hourly([2000, 2000]))],
                        entry_id="urn:uuid:aaaaaaaa-0000-4000-8000-000000000001"),
             customer=RELATIVE)
    b = feed(usage_point("1", [reading("01", hourly([3000, 3000]))],
                        entry_id="urn:uuid:bbbbbbbb-0000-4000-8000-000000000002"),
             customer=RELATIVE)
    post(client, hdr, a)
    rb = post(client, hdr, b, metering_point=RELATIVE_METER)
    assert rb.status_code == 200
    body = rb.json()
    assert (body["replaced"], body["replaced_with_a_different_kwh"]) == (2, 2)
    assert body["metering_point_named_by_caller"] is True
    assert _kwh(rows) == {(RELATIVE_METER, H00): 3.0, (RELATIVE_METER, H01): 3.0}


def test_reimporting_the_same_file_is_idempotent_and_counts_its_replacements(env):
    """10:00 = 1.200001 kWh, 11:00 = 1.6175 kWh (see the fixture). Twice is still 2.817501."""
    client, hdr, period, rows = env
    first = post(client, hdr, read_fixture(COMMERCIAL)).json()
    before = {k: (r.kwh, r.estimated_kwh, r.source_ref) for k, r in rows().items()}
    second = post(client, hdr, read_fixture(COMMERCIAL)).json()
    assert (first["replaced"], second["replaced"]) == (0, 2)
    assert second["replaced_with_a_different_kwh"] == 0
    assert {k: (r.kwh, r.estimated_kwh, r.source_ref) for k, r in rows().items()} == before
    assert _total(client, hdr, period) == 2.817501


def test_a_later_download_from_the_same_source_may_correct_an_hour(env):
    """Same UsagePoint (href and mRID): the second download overlaps at 01:00 with a
    revised 2500 Wh and adds 02:00. One hour replaced, its value changed."""
    client, hdr, _, rows = env
    uid = "urn:uuid:cccccccc-0000-4000-8000-000000000003"
    post(client, hdr, feed(usage_point("1", [reading("01", hourly([2000, 2000]))],
                                       entry_id=uid), customer=RELATIVE))
    body = post(client, hdr, feed(usage_point(
        "1", [reading("01", hourly([2500, 1000], start=1798765200))], entry_id=uid),
        customer=RELATIVE)).json()
    assert (body["accepted"], body["replaced"], body["replaced_with_a_different_kwh"]) == (
        2, 1, 1)
    assert _kwh(rows) == {(RELATIVE_METER, H00): 2.0, (RELATIVE_METER, H01): 2.5,
                          (RELATIVE_METER, H02): 1.0}


def test_a_csv_hour_under_the_derived_name_is_kept_unless_the_meter_is_named(env):
    """CSV says 9.0 kWh at 00:00 for the fixture's meter. A derived-name import may not
    swap it out; naming the meter may, and is counted."""
    client, hdr, _, rows = env
    client.post("/hourly/loads", headers=hdr, files={"file": (
        "l.csv", "hour_start,kwh,grid_region,metering_point\n"
                 f"{H00},9.0,CAISO,{RESIDENTIAL_METER}\n", "text/csv")})
    body = post(client, hdr, read_fixture(RESIDENTIAL)).json()
    assert (body["accepted"], body["replaced"]) == (3, 0)
    assert "from a different source (csv" in body["rejections"][0]["reason"]
    assert _kwh(rows)[(RESIDENTIAL_METER, H00)] == 9.0
    named = post(client, hdr, read_fixture(RESIDENTIAL), metering_point=RESIDENTIAL_METER)
    assert named.json()["replaced"] == 4                 # 00:00 from CSV + 3 own hours
    assert _kwh(rows)[(RESIDENTIAL_METER, H00)] == 1.25


def test_a_usage_point_already_stored_under_another_name_is_not_stored_twice(env):
    """The fixture's 4.717 kWh stored under its href, then the same file named "HQ":
    two names for one meter, which the matcher would sum to 9.434."""
    client, hdr, period, rows = env
    post(client, hdr, read_fixture(RESIDENTIAL))
    r = post(client, hdr, read_fixture(RESIDENTIAL), metering_point="HQ")
    assert r.status_code == 422
    assert all("already stored under metering point" in x["reason"]
               for x in r.json()["error"]["context"]["rejections"])
    assert {p for p, _ in rows()} == {RESIDENTIAL_METER}
    assert _total(client, hdr, period) == 4.717
