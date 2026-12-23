"""A unit is judged by what pint resolves it to, never by how it is spelled (CC-02).

units.py refused bare 'ton', 'tons', 'gal', 'gallon', 'gallons' and 'mt' by exact string,
because pint's default for each is a trap. Every other spelling of the same units got
through and was priced at pint's default: 'gals' and 'kgal' as US gallons, 'bbl' and
'barrels' as pint's 31.5 US gallon barrel, 'kiloton' as 1,000 US short tons, 'cwt' as the
US hundredweight, 'pint' as the US pint, 'nm' as the nanometre and 'MBtu' as a million
Btu. End to end, 100 gals of UK diesel was 1,012.98 kg (100 x 3.785411784 L x 2.676)
where 100 imperial gallons is 1,216.53 kg, and the run said complete with no unit error.

Reference definitions, by hand. US customary from the inch (0.0254 m exactly) and the
avoirdupois pound (0.45359237 kg exactly); imperial from the gallon (4.54609 L exactly,
UK Weights and Measures Act 1985); the international nautical mile is 1852 m; the Btu is
pint's ISO Btu, 1055.056 J:
  US liquid gallon  = 231 in3                      = 3.785411784 L
  US quart, pint, cup, gill, fl oz, fl dram, minim = 1/4, 1/8, 1/16, 1/32, 1/128, 1/1024,
                                                     1/61440 of it
  US bushel = 2150.42 in3 = 35.23907017 L; US peck = 1/4 of it
  imperial quart, pint, cup, gill = 1/4, 1/8, 1/16, 1/32 of 4.54609 L;
  imperial bushel = 8 imperial gal = 36.36872 L; imperial peck = 2 imperial gal
  imperial fl oz = 1/20 of the imperial pint; fl drachm = 1/8 of it; minim = 1/480 of it
  oil barrel 42 US gal = 158.987294928 L; imperial barrel 36 imperial gal = 163.65924 L
  short ton 2000 lb = 907.18474 kg; long ton 2240 lb = 1016.0469088 kg
  US hundredweight 100 lb = 45.359237 kg; UK hundredweight 112 lb = 50.80234544 kg
"""
import re
import shutil

import pytest

from app.services.units import UnitConversionError, convert
from tests.test_demo_seed import _api_over, migrated_db  # noqa: F401  (fixture)

US_GAL = 231 * 0.0254 ** 3 * 1000           # L
IMP_GAL = 4.54609                           # L
LB = 0.45359237                             # kg
BTU_KWH = 1055.056 / 3.6e6                  # kWh
REFERENCE = {                               # one of each, in the target unit beside it
    "L": 1.0, "mL": 1.0, "kg": 1.0, "km": 1.0, "kWh": 1.0,
    "US_liquid_gallon": US_GAL, "imperial_gallon": IMP_GAL,
    "US_liquid_quart": US_GAL / 4, "imperial_quart": IMP_GAL / 4,
    "US_pint": US_GAL / 8, "imperial_pint": IMP_GAL / 8,
    "US_liquid_cup": US_GAL / 16, "imperial_cup": IMP_GAL / 16,
    "US_liquid_gill": US_GAL / 32, "imperial_gill": IMP_GAL / 32,
    "US_fluid_ounce": US_GAL / 128 * 1000, "imperial_fluid_ounce": IMP_GAL / 160 * 1000,
    "US_fluid_dram": US_GAL / 1024 * 1000, "imperial_fluid_drachm": IMP_GAL / 1280 * 1000,
    "imperial_minim": IMP_GAL / 76800 * 1000,
    "oil_barrel": 42 * US_GAL, "imperial_barrel": 36 * IMP_GAL,
    "imperial_bushel": 8 * IMP_GAL, "imperial_peck": 2 * IMP_GAL,
    "tonne": 1000.0, "kilotonne": 1e6, "megatonne": 1e9, "t": 1000.0,
    "short_ton": 2000 * LB, "long_ton": 2240 * LB,
    "US_hundredweight": 100 * LB, "UK_hundredweight": 112 * LB,
    "nmi": 1.852, "nautical_mile": 1.852,
    "Btu": BTU_KWH, "kBtu": 1000 * BTU_KWH, "therm": 1e5 * BTU_KWH, "GJ": 1e9 / 3.6e6,
}
# (spelling, the unit it is converted to)
TRAPS = [
    ("gals", "L"), ("kgal", "L"), ("Mgal", "L"), ("Mgals", "L"), ("kilogallons", "L"),
    ("liquid_gallon", "L"),
    ("barrel", "L"), ("barrels", "L"), ("bbl", "L"), ("bbls", "L"),
    ("kiloton", "kg"), ("kton", "kg"), ("ktons", "kg"), ("kilotons", "kg"),
    ("megaton", "kg"), ("Mton", "kg"),
    ("cwt", "kg"), ("hundredweight", "kg"), ("hundredweights", "kg"),
    ("pint", "L"), ("pints", "L"), ("pt", "L"), ("liquid_pint", "L"),
    ("quart", "L"), ("qt", "L"), ("fluid_ounce", "mL"), ("floz", "mL"),
    ("cup", "L"), ("gill", "L"), ("fluid_dram", "mL"), ("minim", "mL"),
    ("bushel", "L"), ("bushels", "L"), ("bu", "L"), ("peck", "L"), ("pk", "L"),
    ("nm", "km"), ("nanometre", "km"),
    ("MBtu", "kWh"), ("MBTU", "kWh"), ("megaBtu", "kWh"), ("mBtu", "kWh"), ("GBtu", "kWh"),
]


def _refusal(quantity, from_unit, to_unit):
    """The converter's refusal message, or None when it accepted the pair."""
    try:
        convert(quantity, from_unit, to_unit)
    except UnitConversionError as exc:
        return str(exc)
    return None


def _remedies(message):
    """The spellings a refusal tells the reader to write instead."""
    said = re.search(r"Write (.+) instead", message or "")
    return re.findall(r"'([^']+)'", said.group(1)) if said else []


@pytest.mark.parametrize("spelling,target", TRAPS)
def test_a_trap_unit_is_refused_whatever_its_spelling(spelling, target):
    message = _refusal(1.0, spelling, target)
    assert message is not None, (
        f"{spelling!r} was accepted as {convert(1.0, spelling, target)!r} {target}")
    assert message.startswith(f"ambiguous unit {spelling!r}"), message


@pytest.mark.parametrize("spelling,target", [("gals", "L"), ("kgal", "L"), ("bbl", "kg")])
def test_a_trap_is_refused_as_the_target_unit_too(spelling, target):
    """A factor's unit is the other side of the same conversion."""
    other = "L" if target == "kg" else target
    assert _refusal(1.0, other, spelling) is not None
    assert _refusal(1.0, spelling, spelling) is not None, "the identity fast path skipped it"


def test_a_compound_unit_is_judged_name_by_name():
    assert _refusal(1.0, "kgal/day", "L/day") is not None
    assert _refusal(1.0, "kg*nm", "kg*km") is not None
    assert _refusal(1.0, "US_liquid_gallon/day", "L/day") is None
    assert convert(1.0, "US_liquid_gallon/day", "L/day") == pytest.approx(US_GAL)


# One spelling from each trap: what pint reads, what is meant, and every remedy it prints.
NAMED = {
    "gals": ("L", ("US liquid gallon", "imperial gallon")),
    "kgal": ("L", ("US liquid gallon", "kilo", "imperial gallon")),
    "bbl": ("L", ("31.5 US gallon", "42 US gallons")),
    "ktons": ("kg", ("US short ton", "kilo", "metric tonne")),
    "cwt": ("kg", ("US hundredweight", "112 lb")),
    "pints": ("L", ("US pint", "imperial pint")),
    "qt": ("L", ("US liquid quart", "imperial quart")),
    "floz": ("mL", ("US fluid ounce", "imperial fluid ounce")),
    "cup": ("L", ("US cup", "imperial cup")),
    "gill": ("L", ("US gill", "imperial gill")),
    "fluid_dram": ("mL", ("US fluid dram", "imperial fluid drachm")),
    "minim": ("mL", ("US minim", "imperial minim")),
    "bu": ("L", ("US bushel", "imperial bushel")),
    "pk": ("L", ("US peck", "imperial peck")),
    "nm": ("km", ("nano", "nautical mile")),
    "MBtu": ("kWh", ("mega", "1,000 Btu")),
    "ton": ("kg", ("US short ton", "metric tonne")),
    "GALLON": ("L", ("US liquid gallon", "imperial gallon")),
    "mt": ("kg", ("millitonne", "metric ton")),
}


@pytest.mark.parametrize("spelling", sorted(NAMED))
def test_the_refusal_names_the_ambiguity_and_remedies_the_converter_accepts(spelling):
    target, ambiguity = NAMED[spelling]
    message = _refusal(1.0, spelling, target)
    assert message is not None, f"{spelling!r} accepted"
    for words in ambiguity:
        assert words in message, (words, message)
    remedies = _remedies(message)
    assert remedies, f"no remedy named: {message}"
    for remedy in remedies:
        assert _refusal(1.0, remedy, target) is None, (remedy, _refusal(1.0, remedy, target))
        assert convert(1.0, remedy, target) == pytest.approx(REFERENCE[remedy], rel=1e-9), remedy


@pytest.mark.parametrize("spelling,target,expected", [
    ("US_liquid_gallon", "L", US_GAL), ("US_liquid_gallons", "L", US_GAL),
    ("imperial_gallon", "L", IMP_GAL), ("UK_gallon", "L", IMP_GAL),
    ("US_pint", "L", US_GAL / 8), ("imperial_pint", "L", IMP_GAL / 8),
    ("UK_pint", "L", IMP_GAL / 8), ("US_fluid_ounce", "mL", US_GAL / 128 * 1000),
    ("oil_barrel", "L", 42 * US_GAL), ("oil_bbl", "L", 42 * US_GAL),
    ("imperial_bushel", "L", 8 * IMP_GAL), ("imperial_peck", "L", 2 * IMP_GAL),
    ("short_ton", "kg", 2000 * LB), ("short_tons", "kg", 2000 * LB),
    ("US_ton", "kg", 2000 * LB), ("long_ton", "kg", 2240 * LB),
    ("US_hundredweight", "kg", 100 * LB), ("US_cwt", "kg", 100 * LB),
    ("UK_cwt", "kg", 112 * LB), ("short_hundredweight", "kg", 100 * LB),
    ("kilotonne", "kg", 1e6), ("kilotonnes", "kg", 1e6), ("megatonne", "kg", 1e9),
    ("nmi", "km", 1.852), ("km", "m", 1000.0), ("kBtu", "Btu", 1000.0),
    ("Btu", "kWh", BTU_KWH), ("kWh", "MWh", 1e-3), ("tkm", "tkm", 1.0),
])
def test_an_explicit_spelling_stays_accepted(spelling, target, expected):
    """Controls: an explicit US_* or imperial_* name, a unit pint reads as what it says,
    and a prefix that means the same everywhere (kBtu is 1,000 Btu)."""
    assert _refusal(1.0, spelling, target) is None, _refusal(1.0, spelling, target)
    assert convert(1.0, spelling, target) == pytest.approx(expected, rel=1e-9)


def test_a_unit_pint_cannot_read_still_matches_only_itself():
    """No pint default, so no trap: 'piece' (PACT's count unit) converts only to itself."""
    assert _refusal(3.0, "piece", "piece") is None
    assert convert(3.0, "piece", "piece") == 3.0
    assert _refusal(3.0, "piece", "kg") is not None


# --- end to end: upload, auto-map, run ----------------------------------------------------

DIESEL, WASTE, CAR = 2.676, 0.480, 0.171      # demo catalogue, kg CO2e per L / kg / km
ROWS = [  # (description, quantity, unit, category, subcategory)
    ("100 gals of diesel", 100, "gals", "diesel", ""),
    ("1 bbl of diesel", 1, "bbl", "diesel", ""),
    ("1 kiloton of waste", 1, "kiloton", "waste", "landfill_msw"),
    ("1000 nm by car", 1000, "nm", "car", "average"),
    ("control 100 imperial_gallon", 100, "imperial_gallon", "diesel", ""),
    ("control 2 oil_barrel", 2, "oil_barrel", "diesel", ""),
    ("control 1000 tonnes", 1000, "tonnes", "waste", "landfill_msw"),
    ("control 1852 km", 1852, "km", "car", "average"),
]


@pytest.fixture
def api(migrated_db, tmp_path):  # noqa: F811
    path = tmp_path / "app.db"
    shutil.copy(migrated_db, path)
    with _api_over(path) as client:
        made = client.post("/organisations", params={"name": "Units"})
        assert made.status_code == 200, made.text
        yield client, {"X-API-Key": made.json()["api_key"]}


def _upload(client, hdr, rows, name="units.csv"):
    body = "date,category,subcategory,description,quantity,unit,geo\n" + "".join(
        f"2025-03-0{i + 1},{cat},{sub},{d},{q},{u},GB\n"
        for i, (d, q, u, cat, sub) in enumerate(rows))
    r = client.post("/activities/upload_csv", headers=hdr,
                    files={"file": (name, body.encode(), "text/csv")})
    assert r.status_code == 200, r.text
    return r.json()


def _activities(client, hdr):
    page = client.get("/activities", headers=hdr, params={"limit": 100}).json()
    return {a["description"]: a for a in page["items"]}


def test_an_upload_in_a_trap_unit_is_never_priced_at_pints_default(api):
    client, hdr = api
    upload = _upload(client, hdr, ROWS)
    assert upload["mapping"] == {"auto": 4, "needs_review": 0, "unmapped": 4}, upload
    status = {d: a["mapping_status"] for d, a in _activities(client, hdr).items()}
    assert [status[d] for d, *_ in ROWS[:4]] == ["unmapped"] * 4, status
    run = client.post("/calculate/run", headers=hdr).json()
    # Only the four controls are priced:
    #   100 x 4.54609 L x 2.676          =   1,216.533684 kg
    #   2 x 42 x 3.785411784 L x 2.676   =     850.900002 kg
    #   1000 t x 1000 kg x 0.480         = 480,000.000000 kg
    #   1852 km x 0.171                  =     316.692000 kg
    expected = (100 * IMP_GAL * DIESEL + 2 * 42 * US_GAL * DIESEL
                + 1000 * 1000 * WASTE + 1852 * CAR)
    assert run["total_co2e"] == pytest.approx(expected, rel=1e-6)
    assert run["run"]["status"] == "complete_with_exclusions"


def test_a_trap_unit_bound_by_hand_is_a_unit_error_naming_its_remedy(api):
    client, hdr = api
    _upload(client, hdr, ROWS[:1])
    gals = _activities(client, hdr)["100 gals of diesel"]
    diesel = next(f for f in client.get("/factors", headers=hdr).json()["factors"]
                  if f["cat"] == "diesel")
    bound = client.post(f"/mappings/{gals['id']}/override", headers=hdr,
                        params={"factor_id": diesel["id"]})
    assert bound.status_code == 200, bound.text
    run = client.post("/calculate/run", headers=hdr).json()
    assert run["coverage"]["unit_errors"] == 1 and run["total_co2e"] == 0.0, run
    error = next(e["error"] for e in run["exclusions"] if e["activity_id"] == gals["id"])
    assert error.startswith("ambiguous unit 'gals'") and "imperial_gallon" in error, error


def test_a_run_frozen_before_keeps_its_energy_figure(api, monkeypatch):
    """A run computed while 'gals' was priced at pint's US gallon froze its line at that
    reading. SECR re-converts the frozen quantity at render time; refusing it there would
    move a filed energy figure under a run that never changed. Simulated by switching the
    resolved-unit judgement off for the upload and the run, then back on to render."""
    from app.services import units
    client, hdr = api
    monkeypatch.setattr(units, "_trap_reason", lambda unit: None, raising=False)
    _upload(client, hdr, ROWS[:1])
    old = client.post("/calculate/run", headers=hdr).json()
    monkeypatch.undo()
    assert old["total_co2e"] == pytest.approx(100 * US_GAL * DIESEL, rel=1e-9)
    assert _refusal(1.0, "gals", "L") is not None, "the judgement was not restored"

    secr = client.get("/reports/secr", headers=hdr,
                      params={"run_id": old["run"]["id"]}).json()
    energy = secr["energy_use_kwh"]
    # 100 x 3.785411784 L x 10 kWh/L (the demo diesel constant) = 3,785.411784 kWh
    assert energy["diesel"] == pytest.approx(100 * US_GAL * 10.0, rel=1e-9), energy
    assert not [n for n in energy["notes"] if "excluded from energy figure" in n], energy
