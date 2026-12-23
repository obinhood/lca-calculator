"""What PACT accepts is type-checked before anything is stored (pact-numbers-08, BND-09).

`pact.validate` checked a SHALL property for presence only (`in (None, "", [], {})`), so a
list or an object where PACT v3.0.3 types a string passed /pact/validate, and the import,
which shares the validator, then answered 500 binding it to a text column. A number where
a string belongs was stored and served. Each case is a conforming document with ONE
property replaced, sent to both routes on a migrated database: the validator names the
property, the import refuses it with the validator's errors (422) and stores nothing.
Each control sends a conforming value of the same property, so the cause that varies is
the value's type and nothing else.
"""
import pytest

from tests.test_demo_seed import _org, _sql, migrated_db, shared  # noqa: F401  (fixtures)
from tests.test_pact_host import _doc

DATE = "2027-06-01T00:00:00Z"

# (id, where, property, value, the field the error names). `where` is "pf" for the
# ProductFootprint, "pcf" for its CarbonFootprint, "geo" for a CarbonFootprint geography
# level other than the country the base document sets (the levels are exclusive).
REFUSED = [
    ("companyName-array", "pf", "companyName", ["Acme GmbH"], "companyName"),
    ("companyName-number", "pf", "companyName", 42, "companyName"),
    ("productDescription-object", "pf", "productDescription", {"en": "PP"},
     "productDescription"),
    ("productNameCompany-array", "pf", "productNameCompany", ["VS", "Widget"],
     "productNameCompany"),
    ("productNameCompany-number", "pf", "productNameCompany", 1234, "productNameCompany"),
    ("comment-array", "pf", "comment", ["x"], "comment"),
    ("validityPeriodStart-object", "pf", "validityPeriodStart", {"d": 1},
     "validityPeriodStart"),
    ("validityPeriodEnd-array", "pf", "validityPeriodEnd", [DATE], "validityPeriodEnd"),
    ("validityPeriodEnd-prose", "pf", "validityPeriodEnd", "soon", "validityPeriodEnd"),
    ("productClassifications-string", "pf", "productClassifications",
     "urn:pact:classification:cpc:34110", "productClassifications"),
    ("extensions-object", "pf", "extensions", {"specVersion": "2.0.0"}, "extensions"),
    ("extension-without-data", "pf", "extensions",
     [{"specVersion": "2.0.0", "dataSchema": "https://x.example/s.json"}],
     "extensions[0].data"),
    ("geographyCountry-array", "pcf", "geographyCountry", ["DE"], "pcf.geographyCountry"),
    ("geographyCountry-number", "pcf", "geographyCountry", 33, "pcf.geographyCountry"),
    ("geographyCountry-name", "pcf", "geographyCountry", "Germany", "pcf.geographyCountry"),
    ("geographyRegionOrSubregion-array", "geo", "geographyRegionOrSubregion", ["Europe"],
     "pcf.geographyRegionOrSubregion"),
    ("geographyRegionOrSubregion-unknown", "geo", "geographyRegionOrSubregion", "Narnia",
     "pcf.geographyRegionOrSubregion"),
    ("geographyCountrySubdivision-object", "geo", "geographyCountrySubdivision",
     {"iso": "FR-IDF"}, "pcf.geographyCountrySubdivision"),
    ("geographyCountrySubdivision-name", "geo", "geographyCountrySubdivision",
     "Ile-de-France", "pcf.geographyCountrySubdivision"),
    ("boundaryProcessesDescription-array", "pcf", "boundaryProcessesDescription", ["a"],
     "pcf.boundaryProcessesDescription"),
    ("ccsTechnologicalCO2CaptureIncluded-string", "pcf",
     "ccsTechnologicalCO2CaptureIncluded", "yes", "pcf.ccsTechnologicalCO2CaptureIncluded"),
    ("ccuCalculationApproach-unknown", "pcf", "ccuCalculationApproach", "Offset",
     "pcf.ccuCalculationApproach"),
    ("biogenicCarbonContent-array", "pcf", "biogenicCarbonContent", ["0.2"],
     "pcf.biogenicCarbonContent"),
    ("verification-string", "pcf", "verification", "verified", "pcf.verification"),
    ("verification-coverage", "pcf", "verification", {"coverage": "everything"},
     "pcf.verification.coverage"),
    ("verification-completedAt", "pcf", "verification", {"completedAt": "last week"},
     "pcf.verification.completedAt"),
    ("secondaryEmissionFactorSources-version", "pcf", "secondaryEmissionFactorSources",
     [{"name": "ecoinvent", "version": 3.1}],
     "pcf.secondaryEmissionFactorSources[0].version"),
    ("productOrSectorSpecificRules-operator", "pcf", "productOrSectorSpecificRules",
     [{"operator": "ISO", "ruleNames": ["x"]}],
     "pcf.productOrSectorSpecificRules[0].operator"),
]

ACCEPTED = [
    ("companyName", "pf", "companyName", "Acme GmbH"),
    ("productDescription", "pf", "productDescription", "PP"),
    ("productNameCompany", "pf", "productNameCompany", "Widget"),
    ("comment", "pf", "comment", "for the 2026 tender"),
    ("validityPeriod", "pf", "validityPeriodStart", "2027-01-01T00:00:00Z"),
    ("validityPeriodEnd", "pf", "validityPeriodEnd", "2028-01-01T00:00:00Z"),
    ("productClassifications", "pf", "productClassifications",
     ["urn:pact:classification:cpc:34110"]),
    ("extensions", "pf", "extensions", [{"specVersion": "2.0.0",
                                         "dataSchema": "https://x.example/s.json",
                                         "data": {"v": "1"}}]),
    ("geographyCountry", "pcf", "geographyCountry", "FR"),
    ("geographyRegionOrSubregion", "geo", "geographyRegionOrSubregion", "Western Europe"),
    ("geographyCountrySubdivision", "geo", "geographyCountrySubdivision", "FR-IDF"),
    ("boundaryProcessesDescription", "pcf", "boundaryProcessesDescription",
     "cradle to gate"),
    ("ccsTechnologicalCO2CaptureIncluded", "pcf", "ccsTechnologicalCO2CaptureIncluded",
     True),
    ("ccuCalculationApproach", "pcf", "ccuCalculationApproach", "Cut-off"),
    ("biogenicCarbonContent", "pcf", "biogenicCarbonContent", "0.2"),
    ("verification", "pcf", "verification",
     {"coverage": "PCF program", "providerName": "Verifier GmbH",
      "completedAt": "2027-01-15T00:00:00Z", "standardName": "ISO 14064-3",
      "comments": "reviewed"}),
    ("secondaryEmissionFactorSources", "pcf", "secondaryEmissionFactorSources",
     [{"name": "ecoinvent", "version": "3.10"}]),
    ("productOrSectorSpecificRules", "pcf", "productOrSectorSpecificRules",
     [{"operator": "Other", "ruleNames": ["x"], "otherOperatorName": "a body"}]),
]


def _document(where, prop, value) -> dict:
    d = _doc()
    if where == "pf":
        d[prop] = value
    else:
        if where == "geo":
            d["pcf"].pop("geographyCountry")
        d["pcf"][prop] = value
    return d


def _send(client, hdr, doc):
    verdict = client.post("/pact/validate", headers=hdr, json=doc)
    imported = client.post("/pact/footprints/import", headers=hdr, json=doc)
    return verdict, imported


def _stored(path, pf_id) -> int:
    return _sql(path, "SELECT COUNT(*) FROM product_footprints WHERE pf_id = ?",
                pf_id)[0][0]


@pytest.mark.parametrize("where,prop,value,field",
                         [c[1:] for c in REFUSED], ids=[c[0] for c in REFUSED])
def test_a_property_of_the_wrong_type_is_refused_by_both_routes(shared, where, prop,
                                                                value, field):
    client, path = shared
    _, hdr = _org(client, "Buyer")
    doc = _document(where, prop, value)
    verdict, imported = _send(client, hdr, doc)
    assert verdict.status_code == 200, verdict.text
    body = verdict.json()
    assert body["valid"] is False, body
    assert field in [e["field"] for e in body["errors"]], body["errors"]
    # The importer refuses it with the validator's own errors, and stores nothing.
    assert imported.status_code == 422, imported.text
    assert imported.json()["errors"] == body["errors"]
    assert _stored(path, doc["id"]) == 0


@pytest.mark.parametrize("where,prop,value",
                         [c[1:] for c in ACCEPTED], ids=[c[0] for c in ACCEPTED])
def test_a_conforming_value_of_the_same_property_is_accepted(shared, where, prop, value):
    client, path = shared
    _, hdr = _org(client, "Buyer")
    doc = _document(where, prop, value)
    verdict, imported = _send(client, hdr, doc)
    assert verdict.status_code == 200 and verdict.json()["valid"] is True, verdict.text
    assert imported.status_code == 200 and imported.json()["stored"] is True, imported.text
    assert _stored(path, doc["id"]) == 1


def test_a_required_string_given_empty_is_reported_once(shared):
    """[] is refused as a missing SHALL; it is not reported a second time as a type."""
    client, _ = shared
    _, hdr = _org(client, "Buyer")
    body = client.post("/pact/validate", headers=hdr, json=_doc(companyName=[])).json()
    assert [e["field"] for e in body["errors"]] == ["companyName"], body["errors"]
