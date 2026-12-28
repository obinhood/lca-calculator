"""GET /factors?category= and ?geo= find a value in any case, and only the whole value.

Measured on 4588278c: `category=Electricity` found 0 factors where `category=electricity`
found 1, while the search beside them (`q=`) finds it either way. An empty page reads as
"the catalogue holds none of these".
"""
import pytest

from app.models import EmissionFactor
from tests.finite_util import fenv_both, finite_migrated  # noqa: F401  (fixtures)

# (category, geography) as the catalogue's publishers spell them.
_CATALOGUE = [("electricity", "GB"), ("electricity", "Global"), ("Electricity ", "gb"),
              ("electricity_td", "GB"), ("UK electricity", "GB-SCT"), ("Fuels", "GB"),
              ("Électricité", "FR")]


@pytest.fixture
def ask(fenv_both):  # noqa: F811
    e = fenv_both
    with e.Session() as s:
        s.add_all([EmissionFactor(source="TEST", version="1", geography=g, year=2025,
                                  category=c, subcategory="", unit="kWh", gwp_set="AR6",
                                  value=0.2) for c, g in _CATALOGUE])
        s.commit()

    def get(**params):
        r = e.c.get("/factors", headers=e.hdr, params=params)
        assert r.status_code == 200, r.text
        body = r.json()
        found = [(f["cat"], f["geo"]) for f in body["factors"]]
        assert body["page"]["total_matched"] == len(found)
        return found
    return get


def test_a_filter_ignores_case_and_surrounding_space_and_matches_the_whole_value(ask):
    electricity = [_CATALOGUE[0], _CATALOGUE[1], _CATALOGUE[2]]
    for category in ("electricity", "Electricity", "ELECTRICITY", "  electricity "):
        assert ask(category=category) == electricity, category
    # Whole values: 'electricity' is neither the T&D losses nor the UK row, and a
    # wildcard is a character like any other.
    assert ask(category="uk electricity") == [_CATALOGUE[4]]
    for category in ("electric", "electricity%", "electricity td", "fuel"):
        assert ask(category=category) == [], category
    gb = [row for row in _CATALOGUE if row[1] in ("GB", "gb")]
    for geo in ("GB", "gb", " Gb "):
        assert ask(geo=geo) == gb, geo
    assert ask(geo="GLOBAL") == [_CATALOGUE[1]]
    assert ask(category="ELECTRICITY", geo="gb") == [_CATALOGUE[0], _CATALOGUE[2]]


def test_a_value_outside_ascii_is_still_found_as_it_is_written(ask):
    """SQLite lowers only A to Z. Lowering the asked value in Python and the stored one in
    the database would have lost the match that worked before."""
    assert ask(category="Électricité") == [_CATALOGUE[6]]


def test_a_blank_filter_is_no_filter_as_in_the_search_beside_it(ask):
    everything = ask()
    assert len(everything) == len(_CATALOGUE)
    assert ask(category="  ", geo=" ", q=" ") == everything
