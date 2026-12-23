"""Every way on that a Green Button import prints is one the API accepts as printed.

Each test follows the refusal's words and checks where they land. Reproduced on 0ecb8f7:

  * AN HOUR ANOTHER UPLOAD STORED WHILE THE IMPORT RAN was rejected with "Import the file
    again to replace it." When that upload was a CSV under the usage point's derived
    name, importing again was refused whole (422): the name now holds hours from a
    different source. Naming the meter (metering_point) is what the API accepts then.
  * A FILE OF TWO USAGE POINTS was told "import with metering_point=..." for one of them
    (a different source under its name; the usage point stored under another name; its
    derived name over the register's limit). The whole file named is refused (400): a
    metering_point names one usage point. That usage point from a file of its own is not.
  * A POINT HOLDING THIS USAGE POINT'S HOURS AND A CSV HOUR was refused with "None of
    this usage point's hours are stored under it" (23 were) and "if it is a different
    meter, import with a new metering_point", which rule 1 refuses: the usage point is
    stored under the old name already.
  * A RE-ISSUED ATOM ID (the stored meter's host-qualified href, another atom id) was
    told, if it is a different meter, to take a new name, or to store each under its own
    name. Rule 1 refuses its href under any other name while that meter is stored, so the
    two cannot both be stored, and the way on that is accepted is to store one of them.
  * AN IMPORT EVERY HOUR OF WHICH A CSV STORED MEANWHILE was told on 7b84199, if it is a
    different meter, that "the two are now stored under one name" and to delete them. It
    stored none, and a name of its own is accepted with nothing deleted.
"""
import io
import sys

import app.services.calc as calc
from app.services.green_button_import import import_green_button
from app.services.hourly_load_store import insert_new_rows, store_csv_rows
from tests.green_button_util import URL, feed, hourly, reading, usage_point
from tests.test_green_button_meter_register import _day
from tests.test_hourly_load_uniqueness import (  # noqa: F401  (fixture)
    DAY, H0, _another_upload_stores_the_hour_meanwhile, _rows, api,
)
from tests.test_hourly_meter_register_race import POINT

A = POINT + "UPA"
ID_1 = "urn:uuid:aaaaaaaa-0000-4000-8000-000000000001"
ID_2 = "urn:uuid:bbbbbbbb-0000-4000-8000-000000000002"


def _gb(env, raw, **params):
    params.setdefault("grid_region", "GB")
    return env["client"].post(URL, headers=env["hdr"], params=params,
                              files={"file": ("gb.xml", raw, "application/atom+xml")})


def _csv(env, rows, name="b.csv"):
    body = "\n".join(["hour_start,kwh,grid_region,metering_point"]
                     + [f"{h},{kwh},GB,{p}" for h, kwh, p in rows]).encode()
    r = env["client"].post("/hourly/loads", headers=env["hdr"],
                           files={"file": (name, io.BytesIO(body), "text/csv")})
    assert r.status_code == 200, r.text
    return r.json()


def _rejected_h0(response, point=A):
    assert response.status_code == 200, response.text
    (refused,) = [x for x in response.json()["rejections"]
                  if x["hour_start"] == H0 and x["metering_point"] == point]
    return refused["reason"]


def _refused_source(response, point):
    (refused,) = [s for s in response.json()["refused_sources"]
                  if s["metering_point"] == point]
    return refused["reason"]


def _replaces_all(response, n=24):
    assert response.status_code == 200, response.text
    assert (response.json()["accepted"], response.json()["replaced"]) == (n, n)


def _delete_all(env, point=A, n=24):
    gone = env["client"].delete("/hourly/loads", headers=env["hdr"],
                                params={"metering_point": point})
    assert gone.status_code == 200 and gone.json()["deleted"] == n, gone.text


def _a_green_button_import_meanwhile(monkeypatch, env, raw, **params):
    """Another Green Button import, committed while the request under test runs, after
    it decided which hours are new and before it inserts them."""
    real, fired = calc._utcnow_iso, []

    def now():
        if sys._getframe(1).f_code.co_name == "store_load_row" and not fired:
            fired.append(True)
            with env["Session"]() as other:
                import_green_button(other, env["org_id"], raw, filename="other.xml",
                                    grid_region="GB", **params)
                other.commit()
        return real()
    monkeypatch.setattr(calc, "_utcnow_iso", now)
    return fired


# --- an hour another upload stored while the import ran -----------------------------------

def test_an_hour_a_csv_stored_meanwhile_is_replaced_by_naming_the_meter(api, monkeypatch):
    raw = feed(_day("UPA"))
    fired = _another_upload_stores_the_hour_meanwhile(monkeypatch, api, A, H0)
    said = _rejected_h0(_gb(api, raw))
    assert fired == [H0], "the other upload did not run inside the window"
    assert "Import the file again to replace it" not in said, said
    assert "holds hours from a different source (csv, other.csv)" in said, said
    assert f"import the file again with metering_point='{A}' to replace it" in said, said
    monkeypatch.undo()
    assert _gb(api, raw).status_code == 422                # the way on 0ecb8f7 offered
    _replaces_all(_gb(api, raw, metering_point=A))         # the way offered now
    assert _rows(api, A, H0) == [(1.0, "gb.xml")]


def test_if_that_csv_hour_is_another_meter_each_is_stored_under_its_own_name(api, monkeypatch):
    raw = feed(_day("UPA"))
    _another_upload_stores_the_hour_meanwhile(monkeypatch, api, A, H0)
    said = _rejected_h0(_gb(api, raw))
    monkeypatch.undo()
    assert "if it is a different meter, the two are now stored under one name: delete " \
           "them (DELETE /hourly/loads?metering_point=" in said, said
    _delete_all(api)
    assert _gb(api, raw).json()["accepted"] == 24
    assert _csv(api, [(H0, 7.0, "site-B")], name="other.csv")["accepted"] == 1
    assert all(_rows(api, A, h) == [(1.0, "gb.xml")] for h in DAY)


def _a_csv_stores_every_hour_meanwhile(monkeypatch, env, point):
    """A CSV upload of the day's 24 hours under `point`, committed after the import under
    test found each of them absent and before it inserts them: it stores none."""
    fired = []

    def insert(db, rows):
        if not fired:
            fired.append(len(rows))
            with env["Session"]() as other:
                out = store_csv_rows(other, env["org_id"], [
                    (i + 2, h, 7.0, "GB", point) for i, h in enumerate(DAY)], "other.csv")
                assert out["accepted"] == 24, out
                other.commit()
        return insert_new_rows(db, rows)
    monkeypatch.setattr("app.services.green_button_import.insert_new_rows", insert)
    return fired


def test_an_import_that_stored_no_hour_beside_the_csv_is_told_to_take_a_name_of_its_own(
        api, monkeypatch):
    """None of this usage point's hours is stored under the name, so if it is another
    meter the two are not stored together, and nothing is to be deleted for it."""
    raw = feed(_day("UPA"))
    fired = _a_csv_stores_every_hour_meanwhile(monkeypatch, api, A)
    r = _gb(api, raw)
    monkeypatch.undo()
    assert fired == [24], "the other upload did not run inside the window"
    assert r.status_code == 422, r.text
    (said,) = {x["reason"] for x in r.json()["error"]["context"]["rejections"]}
    assert "stored under one name" not in said and "DELETE" not in said, said
    assert "if it is a different meter, import with a new metering_point." in said, said
    assert f"import the file again with metering_point='{A}' to replace it" in said, said
    assert _gb(api, raw).status_code == 422                           # as it was
    other = _gb(api, raw, metering_point="site-B")                    # a different meter
    assert other.status_code == 200 and other.json()["accepted"] == 24, other.text
    assert all(_rows(api, A, h) == [(7.0, "other.csv")] for h in DAY)  # nothing deleted


def test_the_same_from_a_file_of_two_takes_that_usage_point_from_a_file_of_its_own(
        api, monkeypatch):
    two = feed(_day("UPA"), _day("UPB"))
    _a_csv_stores_every_hour_meanwhile(monkeypatch, api, A)
    r = _gb(api, two)
    monkeypatch.undo()
    assert r.status_code == 200 and r.json()["accepted"] == 24, r.text   # B
    (said,) = {x["reason"] for x in r.json()["rejections"] if x["metering_point"] == A}
    assert "stored under one name" not in said and "DELETE" not in said, said
    assert ("if it is a different meter, import this usage point from a file of its own "
            "with a new metering_point.") in said, said
    assert _gb(api, two, metering_point="site-B").status_code == 400   # one name, two meters
    assert _gb(api, feed(_day("UPA")), metering_point="site-B").json()["accepted"] == 24
    assert all(_rows(api, A, h) == [(7.0, "other.csv")] for h in DAY)


def test_an_hour_the_same_usage_point_stored_meanwhile_is_replaced_by_importing_again(
        api, monkeypatch):
    """The control: the other upload was this usage point (a double-submitted file), so
    the name holds nothing else, and the file as it was replaces the hour."""
    raw = feed(_day("UPA"))
    fired = _a_green_button_import_meanwhile(monkeypatch, api, feed(_day("UPA", wh=2000)))
    said = _rejected_h0(_gb(api, raw))
    assert fired and said.endswith("Import the file again to replace it."), said
    monkeypatch.undo()
    _replaces_all(_gb(api, raw))
    assert _rows(api, A, H0) == [(1.0, "gb.xml")]


def test_a_named_import_is_told_to_name_the_meter_again(api, monkeypatch):
    raw = feed(_day("UPA"))
    _another_upload_stores_the_hour_meanwhile(monkeypatch, api, "HQ", H0)
    said = _rejected_h0(_gb(api, raw, metering_point="HQ"), point="HQ")
    assert said.endswith("Import the file again, with metering_point='HQ', to replace "
                         "it."), said
    monkeypatch.undo()
    _replaces_all(_gb(api, raw, metering_point="HQ"))
    assert _rows(api, "HQ", H0) == [(1.0, "gb.xml")]


# --- a file of two usage points -----------------------------------------------------------

def _from_a_file_of_its_own(said, point):
    assert (f"this usage point from a file of its own with metering_point={point}"
            in said), said


def test_an_hour_stored_meanwhile_in_a_file_of_two_usage_points(api, monkeypatch):
    two = feed(_day("UPA"), _day("UPB"))
    _another_upload_stores_the_hour_meanwhile(monkeypatch, api, A, H0)
    said = _rejected_h0(_gb(api, two))
    _from_a_file_of_its_own(said, f"'{A}'")
    monkeypatch.undo()
    assert _gb(api, two, metering_point=A).status_code == 400   # one name, two meters
    _replaces_all(_gb(api, feed(_day("UPA")), metering_point=A))


def test_a_usage_point_under_a_name_holding_another_source_in_a_file_of_two(api):
    _csv(api, [(H0, 7.0, A)])
    two = feed(_day("UPA"), _day("UPB"))
    r = _gb(api, two)
    assert r.json()["accepted"] == 24                            # B
    said = _refused_source(r, A)
    _from_a_file_of_its_own(said, f"'{A}'")
    assert _gb(api, two, metering_point=A).status_code == 400
    assert _gb(api, feed(_day("UPA")), metering_point=A).json()["accepted"] == 24


def test_a_usage_point_stored_under_another_name_in_a_file_of_two(api):
    assert _gb(api, feed(_day("UPA")), metering_point="HQ").status_code == 200
    two = feed(_day("UPA"), _day("UPB"))
    said = _refused_source(_gb(api, two), A)
    _from_a_file_of_its_own(said, "'HQ'")
    assert _gb(api, two, metering_point="HQ").status_code == 400
    _replaces_all(_gb(api, feed(_day("UPA")), metering_point="HQ"))


def test_a_usage_point_whose_derived_name_is_refused_in_a_file_of_two(api):
    long_id = "X" * 1100
    two = feed(_day(long_id), _day("UPB"))
    said = _refused_source(_gb(api, two), POINT + long_id)
    _from_a_file_of_its_own(said, "<a name the register accepts>")
    assert _gb(api, two, metering_point="SITE-A").status_code == 400
    assert _gb(api, feed(_day(long_id)), metering_point="SITE-A").json()["accepted"] == 24


# --- a point holding this usage point's hours and another source's ------------------------

def test_a_point_holding_this_usage_point_and_a_csv_hour_is_described_as_it_is(api):
    raw = feed(_day("UPA"))
    assert _gb(api, raw).json()["accepted"] == 24
    assert _csv(api, [(H0, 7.0, A)])["replaced"] == 1
    r = _gb(api, raw)
    assert r.status_code == 422
    said = r.json()["detail"]
    assert "None of this usage point's hours are stored under it" not in said, said
    assert "beside hours of this usage point stored before" in said, said
    assert "import with a new metering_point" not in said, said
    refused = _gb(api, raw, metering_point="site-B")               # what 0ecb8f7 offered
    assert "is already stored as metering point" in refused.json()["detail"]
    # Offered now: the same meter, named; or another meter, each under its own name.
    assert f"import with metering_point='{A}' to replace them" in said, said
    assert "the two are already stored under one name: delete them (DELETE " \
           "/hourly/loads?metering_point=" in said, said
    _delete_all(api)
    assert _gb(api, raw, metering_point="site-A").json()["accepted"] == 24
    assert _csv(api, [(H0, 7.0, "site-B")])["accepted"] == 1


# --- a re-issued atom id: the stored meter's href, the same meter or another -------------

def _atom(atom_id, wh=1000, hours=24):
    return feed(usage_point("UPA", [reading("01", hourly([wh] * hours))], entry_id=atom_id))


def test_a_reissued_atom_id_is_never_told_to_take_a_new_name(api):
    assert _gb(api, _atom(ID_1)).json()["accepted"] == 24
    r = _gb(api, _atom(ID_2, wh=2000))
    assert r.status_code == 422
    said = r.json()["detail"]
    assert "under a different atom id" in said, said
    assert "import with a new metering_point" not in said, said
    assert "if it is a different meter, the two cannot both be stored" in said, said
    refused = _gb(api, _atom(ID_2, wh=2000), metering_point="site-B")  # 0ecb8f7's way
    assert refused.status_code == 422
    assert "has its href already stored, under a different atom id" in refused.text
    # Offered now: the one stored instead of the other.
    _delete_all(api)
    assert _gb(api, _atom(ID_2, wh=2000)).json()["accepted"] == 24
    assert _rows(api, A, H0) == [(2.0, "gb.xml")]


def test_an_hour_a_reissued_atom_id_stored_meanwhile(api, monkeypatch):
    fired = _a_green_button_import_meanwhile(monkeypatch, api, _atom(ID_2, 2000, 1),
                                             metering_point=A)
    said = _rejected_h0(_gb(api, _atom(ID_1)))
    monkeypatch.undo()
    assert fired and "now holds hours from this href under a different atom id" in said
    assert "so importing the file again as it was would be refused" in said, said
    assert f"import the file again with metering_point='{A}' to replace it" in said, said
    assert "store each under its own metering point" not in said, said
    assert "if it is a different meter, the two cannot both be stored" in said, said
    assert _gb(api, _atom(ID_1)).status_code == 422                 # as it was
    _replaces_all(_gb(api, _atom(ID_1), metering_point=A))          # the same meter
    assert _rows(api, A, H0) == [(1.0, "gb.xml")]
    _delete_all(api)                                                # or one of the two
    assert _gb(api, _atom(ID_1)).json()["accepted"] == 24
    assert _gb(api, _atom(ID_2, 2000, 1), metering_point="site-B").status_code == 422


def test_beside_a_csv_hour_a_reissued_atom_id_is_what_the_refusal_names(api):
    """A name holding a CSV hour and the href under another atom id: the way on must be
    one rule 1 accepts for both, so the refusal names the atom id, not the CSV."""
    assert _gb(api, _atom(ID_2, wh=2000), metering_point=A).json()["accepted"] == 24
    assert _csv(api, [(H0, 7.0, A)])["replaced"] == 1
    said = _gb(api, _atom(ID_1)).json()["detail"]
    assert "under a different atom id" in said, said
    assert "import with a new metering_point" not in said, said
    assert _gb(api, _atom(ID_1), metering_point="site-B").status_code == 422
    _delete_all(api)
    assert _gb(api, _atom(ID_1)).json()["accepted"] == 24
