"""Which meter a Green Button hour belongs to, and when an import may replace one.

Each case was reproduced in review of PR #116. The rule they pin: an import never leaves
one meter's hours under another meter's name, and following the importer's own refusal
never counts a meter twice. Where identity is ambiguous the WHOLE usage point is refused
and the refusal names the statement (a metering_point) that resolves it — each test
follows that advice and checks where it lands. Totals are worked by hand.
"""
import pytest

from tests.green_button_util import (
    COMMERCIAL, RESIDENTIAL, RESIDENTIAL_METER, T0, api_env, feed, hourly, post,
    read_fixture, reading, usage_point,
)

RELATIVE = "/espi/1_1/resource/RetailCustomer/1"      # host-relative, as some utilities emit
RELATIVE_METER = "espi/1_1/resource/RetailCustomer/1/UsagePoint/1"
ABSOLUTE = "https://utility.example/DataCustodian/espi/1_1/resource/RetailCustomer/9"
ABSOLUTE_METER = "utility.example/DataCustodian/espi/1_1/resource/RetailCustomer/9/UsagePoint/1"
ID_A = "urn:uuid:aaaaaaaa-0000-4000-8000-000000000001"
ID_B = "urn:uuid:bbbbbbbb-0000-4000-8000-000000000002"
H00, H01, H02 = "2027-01-01T00:00:00", "2027-01-01T01:00:00", "2027-01-01T02:00:00"


@pytest.fixture
def env():
    yield from api_env()


def _meter(values, customer=RELATIVE, entry_id=ID_A, start=T0):
    return feed(usage_point("1", [reading("01", hourly(values, start=start))],
                            entry_id=entry_id), customer=customer)


def _total(client, hdr, period):
    return client.get("/reports/hourly_scope2", headers=hdr,
                      params={"reporting_period_id": period}).json()["cfe"]["total_load_kwh"]


def _kwh(rows):
    return {k: r.kwh for k, r in rows().items()}


def _refusal(response):
    assert response.status_code == 422, response.text
    return response.json()["detail"]


# --- distinct meters stay distinct --------------------------------------------------------

def test_two_meters_both_numbered_1_at_different_utilities_are_both_kept(env):
    """2+2 kWh at one utility, 3+3 at another, both `UsagePoint/1`. Load: 10.0 kWh."""
    client, hdr, period, rows = env
    a = _meter([2000, 2000], customer="https://utility-a.example/espi/1_1/resource/RetailCustomer/1")
    b = _meter([3000, 3000], customer="https://utility-b.example/espi/1_1/resource/RetailCustomer/1",
               entry_id=ID_B)
    assert post(client, hdr, a).status_code == 200
    rb = post(client, hdr, b)
    assert rb.status_code == 200 and rb.json()["replaced"] == 0
    assert sorted(_kwh(rows).values()) == [2.0, 2.0, 3.0, 3.0]
    assert _total(client, hdr, period) == 10.0


def test_a_partly_overlapping_second_meter_is_refused_whole_then_stored_by_name(env):
    """A: 00-01, 2+2 kWh. B, another utility under the same relative href: 01-02, 3+3.
    Per hour, B's 02:00 used to land under A's name — one meter, full coverage, 7.0 kWh
    where 10.0 were used. Now none of B is stored until it is named; named, the total is
    4.0 + 6.0 = 10.0; and A's later 00-02 download brings it to 6.0 + 6.0 = 12.0."""
    client, hdr, period, rows = env
    post(client, hdr, _meter([2000, 2000]))
    b = _meter([3000, 3000], entry_id=ID_B, start=T0 + 3600)
    detail = _refusal(post(client, hdr, b))
    assert "already holds hours from a different source" in detail
    assert "import with a new metering_point" in detail
    assert _kwh(rows) == {(RELATIVE_METER, H00): 2.0, (RELATIVE_METER, H01): 2.0}
    assert _total(client, hdr, period) == 4.0
    assert post(client, hdr, b, metering_point="site-B").status_code == 200
    assert _total(client, hdr, period) == 10.0
    again = post(client, hdr, _meter([2000, 2000, 2000])).json()
    assert (again["accepted"], again["replaced"]) == (3, 2)
    assert _total(client, hdr, period) == 12.0


def test_a_host_relative_meter_with_no_atom_id_must_be_named(env):
    """Nothing identifies it across files: two utilities' `/UsagePoint/1` would merge."""
    client, hdr, period, rows = env
    a = _meter([2000, 2000], entry_id=False)
    b = _meter([3000, 3000], entry_id=False)
    assert "nothing identifies its meter" in _refusal(post(client, hdr, a))
    assert rows() == {}
    assert post(client, hdr, a, metering_point="site-A").status_code == 200
    assert post(client, hdr, b, metering_point="site-B").status_code == 200
    assert _total(client, hdr, period) == 10.0


def test_two_usage_points_in_one_file_sharing_an_atom_id_are_refused(env):
    client, hdr, _, rows = env
    raw = feed(usage_point("1", [reading("01", hourly([2000]))], entry_id=ID_A),
               usage_point("2", [reading("01", hourly([3000]))], entry_id=ID_A))
    r = post(client, hdr, raw)
    assert r.status_code == 400 and "share the atom id" in r.json()["detail"]
    assert rows() == {}


# --- one meter keeps one identity ---------------------------------------------------------

@pytest.mark.parametrize("href, atom, expected", [
    ("https://Utility.Example:443/a/UsagePoint/1", "URN:UUID:ABC-1",
     ("utility.example", "/a/UsagePoint/1", "urn:uuid:abc-1")),
    ("http://utility.example:80/a/UsagePoint/1/", None, ("utility.example", "/a/UsagePoint/1", "")),
    ("https://utility.example:8443/a/UsagePoint/1", "tag:x,2027:Mixed",
     ("utility.example:8443", "/a/UsagePoint/1", "tag:x,2027:Mixed")),
    ("/espi/UsagePoint/1", None, ("", "/espi/UsagePoint/1", "")),
])
def test_source_identity_is_normalised(href, atom, expected):
    """Host lower-cased, default port and scheme dropped, a non-default port kept;
    urn:uuid lower-cased (RFC 4122), any other atom id left exactly as given."""
    from app.services.green_button import source_identity
    assert source_identity(href, atom) == expected


def test_a_meter_whose_utility_moved_host_is_still_the_same_meter(env):
    """Same atom id at a new host: storing it under the new href would be a second copy
    of a meter already stored (4.0 + 4.0). Refused; the advice replaces in place."""
    client, hdr, period, rows = env
    post(client, hdr, _meter([2000, 2000], customer=ABSOLUTE))
    moved = _meter([2000, 2000], customer=ABSOLUTE.replace("utility.example", "new-utility.example"))
    assert f"import with metering_point='{ABSOLUTE_METER}'" in _refusal(post(client, hdr, moved))
    assert post(client, hdr, moved, metering_point=ABSOLUTE_METER).json()["replaced"] == 2
    assert {p for p, _ in rows()} == {ABSOLUTE_METER} and _total(client, hdr, period) == 4.0

@pytest.mark.parametrize("customer", [
    ABSOLUTE.replace("utility.example", "Utility.Example"),
    ABSOLUTE.replace("utility.example", "utility.example:443"),
    ABSOLUTE.replace("https://", "http://"),
])
def test_host_case_default_port_and_scheme_do_not_make_a_second_meter(env, customer):
    """The same meter re-imported as Utility.Example / :443 / http: still 2+2 = 4.0 kWh,
    not 8.0, under one metering point."""
    client, hdr, period, rows = env
    post(client, hdr, _meter([2000, 2000], customer=ABSOLUTE))
    body = post(client, hdr, _meter([2000, 2000], customer=customer)).json()
    assert (body["accepted"], body["replaced"]) == (2, 2)
    assert {p for p, _ in rows()} == {ABSOLUTE_METER}
    assert _total(client, hdr, period) == 4.0


def test_an_upper_cased_urn_uuid_is_the_same_atom_id(env):
    client, hdr, period, _ = env
    post(client, hdr, _meter([2000, 2000], customer=ABSOLUTE))
    body = post(client, hdr, _meter([2000, 2500], customer=ABSOLUTE,
                                     entry_id=ID_A.upper().replace("URN:UUID:", "urn:uuid:"))).json()
    assert (body["replaced"], body["replaced_with_a_different_kwh"]) == (2, 1)
    assert _total(client, hdr, period) == 4.5


def test_a_reissued_atom_id_is_refused_until_named_with_the_existing_meter(env):
    """Same href, new mRID, 01:00 revised to 2500 Wh. Unnamed: refused, pointing at the
    existing name. A NEW name: refused — it would be a second copy (2+2 + 2+2.5 = 8.5).
    The existing name: replaced, 2.0 + 2.5 = 4.5."""
    client, hdr, period, rows = env
    post(client, hdr, _meter([2000, 2000], customer=ABSOLUTE))
    second = _meter([2000, 2500], customer=ABSOLUTE, entry_id=ID_B)
    detail = _refusal(post(client, hdr, second))
    assert "under a different atom id" in detail
    assert f"metering_point='{ABSOLUTE_METER}' to replace" in detail
    detail = _refusal(post(client, hdr, second, metering_point="HQ"))
    assert f"import with metering_point='{ABSOLUTE_METER}'" in detail
    body = post(client, hdr, second, metering_point=ABSOLUTE_METER).json()
    assert (body["replaced"], body["replaced_with_a_different_kwh"]) == (2, 1)
    assert {p for p, _ in rows()} == {ABSOLUTE_METER}
    assert _total(client, hdr, period) == 4.5


def test_a_usage_point_already_stored_under_another_name_is_not_stored_twice(env):
    """The fixture's 4.717 kWh under its href, then the same file named "HQ": refused
    (the matcher would sum 9.434). Following the advice replaces in place."""
    client, hdr, period, rows = env
    post(client, hdr, read_fixture(RESIDENTIAL))
    detail = _refusal(post(client, hdr, read_fixture(RESIDENTIAL), metering_point="HQ"))
    assert f"is already stored as metering point '{RESIDENTIAL_METER}'" in detail
    ok = post(client, hdr, read_fixture(RESIDENTIAL), metering_point=RESIDENTIAL_METER)
    assert ok.json()["replaced"] == 4
    assert {p for p, _ in rows()} == {RESIDENTIAL_METER}
    assert _total(client, hdr, period) == 4.717


def test_a_named_meter_imported_again_unnamed_is_pointed_back_at_its_name(env):
    client, hdr, period, rows = env
    raw = _meter([2000, 2000], customer=ABSOLUTE)
    post(client, hdr, raw, metering_point="HQ")
    assert "import with metering_point='HQ'" in _refusal(post(client, hdr, raw))
    assert post(client, hdr, raw, metering_point="HQ").json()["replaced"] == 2
    assert {p for p, _ in rows()} == {"HQ"} and _total(client, hdr, period) == 4.0


# --- replacing, deliberately and idempotently ---------------------------------------------

def test_naming_the_meter_is_how_a_caller_says_two_sources_are_one_meter(env):
    client, hdr, _, rows = env
    post(client, hdr, _meter([2000, 2000]))
    rb = post(client, hdr, _meter([3000, 3000], entry_id=ID_B), metering_point=RELATIVE_METER)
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
    """Same UsagePoint: the second download revises 01:00 to 2500 Wh and adds 02:00."""
    client, hdr, _, rows = env
    post(client, hdr, _meter([2000, 2000]))
    body = post(client, hdr, _meter([2500, 1000], start=T0 + 3600)).json()
    assert (body["accepted"], body["replaced"], body["replaced_with_a_different_kwh"]) == (
        2, 1, 1)
    assert _kwh(rows) == {(RELATIVE_METER, H00): 2.0, (RELATIVE_METER, H01): 2.5,
                          (RELATIVE_METER, H02): 1.0}


def test_a_csv_hour_under_the_derived_name_holds_the_whole_meter_until_it_is_named(env):
    """CSV says 9.0 kWh at 00:00 under the fixture's name. Unnamed, none of the file is
    stored (not 3 of 4 hours beside the CSV one); named, all 4 are, replacing the CSV
    hour: 1.25 + 0.98 + 1.012 + 1.475 = 4.717."""
    client, hdr, period, rows = env
    client.post("/hourly/loads", headers=hdr, files={"file": (
        "l.csv", "hour_start,kwh,grid_region,metering_point\n"
                 f"{H00},9.0,CAISO,{RESIDENTIAL_METER}\n", "text/csv")})
    assert "a different source (csv, l.csv)" in _refusal(post(client, hdr,
                                                              read_fixture(RESIDENTIAL)))
    assert _kwh(rows) == {(RESIDENTIAL_METER, H00): 9.0}
    named = post(client, hdr, read_fixture(RESIDENTIAL), metering_point=RESIDENTIAL_METER)
    assert (named.json()["accepted"], named.json()["replaced"]) == (4, 1)
    assert _total(client, hdr, period) == 4.717
