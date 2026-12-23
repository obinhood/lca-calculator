"""A unit is judged by what pint resolves it to, never by how it is spelled (CC-02).

units.py refused bare 'ton', 'tons', 'gal', 'gallon', 'gallons' and 'mt' by exact string,
because pint's default for each is a trap. Every other spelling of the same units got
through and was priced at pint's default: 'gals' and 'kgal' as US gallons, 'bbl' and
'barrels' as pint's 31.5 US gallon barrel, 'kiloton' as 1,000 US short tons, 'cwt' as the
US hundredweight, 'pint' as the US pint, 'nm' as the nanometre and 'MBtu' as a million
Btu. End to end, 100 gals of UK diesel was priced as 378.54 L (100 US gallons) where 100
imperial gallons is 454.61 L, 20% more, and the run said complete with no unit error.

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
    """Every spelling a refusal's remedy sentence names."""
    said = re.search(r"\. ((?:Write|Multiply|Convert)\b.*)$", message or "")
    return re.findall(r"'([^']+)'", said.group(1)) if said else []


def _offered(message):
    """(same, multiplied, converted): the spellings a refusal offers for the same
    quantity, those it offers once the quantity is multiplied out of its prefix, and the
    units it says to convert the quantity to. A remedy worded "Write ... instead" offers
    each of its spellings for the same quantity."""
    def quoted(found):
        return re.findall(r"'([^']+)'", found.group(1)) if found else []
    same = re.search(r"Write (.+?) for the same quantity", message)
    multiplied = re.search(r"out of its prefix and write it in (.+?), or convert", message)
    converted = re.search(r"[Cc]onvert (?:it|the quantity) to (.+?)(?: instead)?\.$", message)
    if not (same or multiplied or converted):
        return quoted(re.search(r"Write (.+) instead", message)), [], []
    return quoted(same), quoted(multiplied), quoted(converted)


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


# What ONE of each spelling is commonly meant as, in the target unit, by hand from the
# definitions above, and the factor of the prefix pint reads in it (1 when it has none, or
# when the prefix is itself the trap). A remedy followed as printed must give one of these.
# A remedy that dropped the prefix gave 5 imperial gallons for 5 kgal, and bare 'ton' was
# offered 'kilotonne' (1,000 times a ton) and 'mt' 'megatonne' (a million times).
LITERAL = {  # spelling: (target, prefix factor, what one of it means)
    "gals": ("L", 1, (US_GAL, IMP_GAL)),
    "kgal": ("L", 1e3, (1e3 * US_GAL, 1e3 * IMP_GAL)),
    "Mgal": ("L", 1e6, (1e6 * US_GAL, 1e6 * IMP_GAL)),
    "bbl": ("L", 1, (42 * US_GAL, 36 * IMP_GAL, 31.5 * US_GAL)),
    "kbbl": ("L", 1e3, (42e3 * US_GAL, 36e3 * IMP_GAL, 31.5e3 * US_GAL)),
    "ton": ("kg", 1, (1000.0, 2000 * LB, 2240 * LB)),
    "kiloton": ("kg", 1e3, (1e6, 2e6 * LB, 2.24e6 * LB)),
    "cwt": ("kg", 1, (100 * LB, 112 * LB)),
    "pints": ("L", 1, (US_GAL / 8, IMP_GAL / 8)),
    "kpt": ("L", 1e3, (1e3 * US_GAL / 8, 1e3 * IMP_GAL / 8)),
    "nm": ("km", 1, (1.852,)),
    "MBtu": ("kWh", 1, (1e3 * BTU_KWH, 1e6 * BTU_KWH)),
    "mt": ("kg", 1, (1000.0,)), "MT": ("kg", 1, (1000.0,)), "mT": ("kg", 1, (1000.0,)),
    "Mt": ("kg", 1, (1000.0, 1e9)),          # metric tons, or the SI megatonne
}


@pytest.mark.parametrize("spelling", sorted(LITERAL))
def test_a_remedy_followed_as_written_gives_what_the_spelling_means(spelling):
    target, factor, means = LITERAL[spelling]
    message = _refusal(1.0, spelling, target)
    assert message is not None, f"{spelling!r} accepted"
    same, multiplied, converted = _offered(message)
    assert same or multiplied or converted, f"no remedy: {message}"

    def gives(quantity, remedy):
        return any(convert(quantity, remedy, target) == pytest.approx(m, rel=1e-9)
                   for m in means)
    for remedy in same:           # 1 <spelling> written as 1 <remedy>
        assert gives(1.0, remedy), (remedy, convert(1.0, remedy, target), message)
    if multiplied:                # the factor it says pint reads, to multiply out
        assert f"(x {factor:,.0f}" in message, message
    for remedy in multiplied:     # 1 <spelling> written as <factor> <remedy>
        assert gives(factor, remedy), (remedy, convert(factor, remedy, target), message)
    for unit in converted:        # a unit to convert to: accepted, and what it says
        assert convert(1.0, unit, target) == pytest.approx(REFERENCE[unit], rel=1e-9), unit


@pytest.mark.parametrize("spelling", ["Mbbl", "Mgal", "mbbl"])
def test_an_m_prefix_is_said_to_be_a_thousand_in_us_oil_and_gas_usage(spelling):
    """pint reads M as a million and m as a thousandth, but 'Mbbl' is a thousand barrels
    to the oil industry: a remedy multiplied out by pint's factor alone is 1,000 times
    too large (or a million times too small) for it."""
    message = _refusal(1.0, spelling, "L")
    assert message is not None and "for a thousand" in message, message


@pytest.mark.parametrize("spelling,reads", [
    ("mt", "millitonne"), ("Mt", "megatonne"), ("MT", "megatesla"), ("mT", "millitesla")])
def test_a_spelling_refused_in_any_case_says_what_pint_reads_it_as(spelling, reads):
    """'mt' is refused in any case, and each case is a different unit to pint. The refusal
    of 'Mt' said pint reads 'mt' as the millitonne and that each spelling is commonly the
    metric ton, though 'Mt' is the SI megatonne."""
    message = _refusal(1.0, spelling, "kg")
    assert message is not None, f"{spelling!r} accepted"
    said = re.match(rf"ambiguous unit '{spelling}': pint reads '{spelling}' as (.+?), but ",
                    message)
    assert said and reads in said.group(1), message
    assert "each is commonly" not in message, message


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


def _demo_figures(client, hdr):
    """The demo catalogue's GB diesel, landfill waste and car figures (kg CO2e per L, kg
    and km), as GET /factors lists them. Read, not copied: re-keying the catalogue (its
    combustion CH4 at the non-fossil GWP, say) moves them, and a copy then fails the tests
    that price a line, for a reason none of them tests."""
    factors = client.get("/factors", headers=hdr).json()["factors"]

    def figure(category, subcategory, unit):
        found = [f["value"] for f in factors if (f["cat"], f["subcat"] or "", f["geo"],
                                                 f["unit"]) == (category, subcategory, "GB", unit)]
        assert len(found) == 1, (category, found)
        return found[0]
    return figure("diesel", "", "L"), figure("waste", "landfill_msw", "kg"), \
        figure("car", "average", "km")


def test_an_upload_in_a_trap_unit_is_never_priced_at_pints_default(api):
    client, hdr = api
    upload = _upload(client, hdr, ROWS)
    assert upload["mapping"] == {"auto": 4, "needs_review": 0, "unmapped": 4}, upload
    status = {d: a["mapping_status"] for d, a in _activities(client, hdr).items()}
    assert [status[d] for d, *_ in ROWS[:4]] == ["unmapped"] * 4, status
    run = client.post("/calculate/run", headers=hdr).json()
    # Only the four controls are priced, each at its demo factor:
    #   100 imperial gallons             = 100 x 4.54609 L        of diesel
    #   2 oil barrels of 42 US gallons   = 2 x 42 x 3.785411784 L of diesel
    #   1000 tonnes                      = 1000 x 1000 kg         of landfill waste
    #   1852 km                          = 1852 km                by car
    DIESEL, WASTE, CAR = _demo_figures(client, hdr)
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
    diesel, _waste, _car = _demo_figures(client, hdr)
    assert old["total_co2e"] == pytest.approx(100 * US_GAL * diesel, rel=1e-9)
    assert _refusal(1.0, "gals", "L") is not None, "the judgement was not restored"

    secr = client.get("/reports/secr", headers=hdr,
                      params={"run_id": old["run"]["id"]}).json()
    energy = secr["energy_use_kwh"]
    # 100 x 3.785411784 L x 10 kWh/L (the demo diesel constant) = 3,785.411784 kWh
    assert energy["diesel"] == pytest.approx(100 * US_GAL * 10.0, rel=1e-9), energy
    assert not [n for n in energy["notes"] if "excluded from energy figure" in n], energy
