"""Builds Green Button (NAESB ESPI) Atom feeds for tests, in the shape utilities export.

Each feed carries the full linkage a real export has — UsagePoint -> MeterReading ->
ReadingType / IntervalBlock by URL — so the importer is exercised on resolution, not
handed pre-joined data. Two hand-written fixture files under fixtures/green_button/
cover the same ground independently of this builder, so the builder and the parser
cannot quietly agree on a structure no utility emits.

Expected kWh in tests are worked by hand from the literal values passed in here.
"""
import zlib

T0 = 1798761600            # 2027-01-01T00:00:00Z, UTC epoch seconds
BASE = "https://utility.example/DataCustodian/espi/1_1/resource"
CUSTOMER = f"{BASE}/RetailCustomer/9B6C7066"

RT_DEFAULTS = {
    "accumulationBehaviour": 4, "commodity": 1, "currency": 840, "dataQualifier": 12,
    "flowDirection": 1, "intervalLength": 3600, "kind": 12, "phase": 769,
    "powerOfTenMultiplier": 0, "timeAttribute": 0, "uom": 72,
}


def hourly(values, start=T0, step=3600, quality=None):
    """[(start, duration, value, qualities)] for consecutive intervals of `step` seconds."""
    return [(start + i * step, step, v, quality or []) for i, v in enumerate(values)]


def reading(mr_id, intervals=None, *, blocks=None, link_reading_type=True,
            link_block=True, **rt):
    """One MeterReading. `rt` overrides ReadingType fields; a value of None drops one."""
    fields = {k: v for k, v in {**RT_DEFAULTS, **rt}.items() if v is not None}
    return {"mr": mr_id, "rt": fields, "blocks": blocks or [intervals or []],
            "link_rt": link_reading_type, "link_block": link_block}


def usage_point(up_id, readings, kind=0, entry_id=None):
    """A UsagePoint; kind is ServiceCategory (0 electricity, 1 gas), None to omit it.
    `entry_id` is its atom id (an mRID in a real export); by default derived from href,
    False to omit it."""
    return {"up": up_id, "kind": kind, "readings": readings, "entry_id": entry_id}


def _entry(self_href, up_href, body, related=(), title="", atom_id=None):
    links = [f'<link href="{self_href}" rel="self"/>'] if self_href else []
    if up_href:
        links.append(f'<link href="{up_href}" rel="up"/>')
    links += [f'<link href="{h}" rel="related"/>' for h in related]
    if atom_id is None:
        atom_id = f"urn:uuid:{zlib.crc32((self_href or body).encode()):012d}"
    id_el = f"<id>{atom_id}</id>" if atom_id is not False else ""     # False: no atom id
    return (f"<entry>{id_el}"
            f"{''.join(links)}<title>{title}</title><content>{body}</content>"
            f"<published>2027-01-02T08:00:00Z</published></entry>")


def _interval(start, duration, value, qualities=()):
    q = "".join(f"<ReadingQuality><quality>{c}</quality></ReadingQuality>"
                for c in qualities)
    return (f"<IntervalReading>{q}<timePeriod><duration>{duration}</duration>"
            f"<start>{start}</start></timePeriod><value>{value}</value></IntervalReading>")


URL = "/hourly/loads/green_button"
RESIDENTIAL = "tests/fixtures/green_button/hourly_residential_solar.xml"
COMMERCIAL = "tests/fixtures/green_button/fifteen_minute_commercial.xml"
# The metering point each fixture's UsagePoint is stored under by default: its self href
# with the host kept (residential, absolute) or as given (commercial, host-relative).
RESIDENTIAL_METER = ("utility.example/DataCustodian/espi/1_1/resource/RetailCustomer/"
                     "9B6C7066/UsagePoint/5446AF3F")
COMMERCIAL_METER = "espi/1_1/resource/RetailCustomer/A41F0C2B/UsagePoint/7C2E91D4"


def read_fixture(path):
    with open(path, "rb") as fh:
        return fh.read()


def post(client, hdr, raw, name="usage.xml", **params):
    params.setdefault("grid_region", "CAISO")
    return client.post(URL, headers=hdr, params=params,
                       files={"file": (name, raw, "application/atom+xml")})


def api_env():
    """(client, headers, period id, rows()) on a fresh in-memory database; rows() reads
    the stored HourlyLoad rows back as {(metering_point, hour_start): row}."""
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app import main as main_mod
    from app.database import Base
    from app.models import HourlyLoad

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override_get_db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override_get_db
    client = TestClient(main_mod.app)
    hdr = {"X-API-Key": client.post("/organisations", params={"name": "GB"}).json()["api_key"]}
    period = client.post("/reporting_periods", headers=hdr, params={
        "label": "D1", "start_date": "2027-01-01", "end_date": "2027-01-01"}).json()["id"]

    def rows():
        with Session() as s:
            return {(r.metering_point, r.hour_start): r for r in s.query(HourlyLoad).all()}

    yield client, hdr, period, rows
    main_mod.app.dependency_overrides.clear()


def feed(*usage_points, prolog="", customer=None) -> bytes:
    """`customer` overrides the RetailCustomer base — absolute, or host-relative like
    "/espi/1_1/resource/RetailCustomer/1" as some utilities emit."""
    customer = customer or CUSTOMER
    espi = 'xmlns="http://naesb.org/espi"'
    entries = []
    for up in usage_points:
        up_href = f"{customer}/UsagePoint/{up['up']}"
        kind = (f"<ServiceCategory><kind>{up['kind']}</kind></ServiceCategory>"
                if up["kind"] is not None else "")
        entries.append(_entry(up_href, f"{customer}/UsagePoint",
                              f"<UsagePoint {espi}>{kind}</UsagePoint>",
                              [f"{up_href}/MeterReading"], "Electric Meter",
                              atom_id=up.get("entry_id")))
        for r in up["readings"]:
            mr_href = f"{up_href}/MeterReading/{r['mr']}"
            rt_href = f"{BASE}/ReadingType/{up['up']}-{r['mr']}"
            related = [f"{mr_href}/IntervalBlock"] + ([rt_href] if r["link_rt"] else [])
            entries.append(_entry(mr_href, f"{up_href}/MeterReading",
                                  f"<MeterReading {espi}/>", related))
            fields = "".join(f"<{k}>{v}</{k}>" for k, v in r["rt"].items())
            entries.append(_entry(rt_href, f"{BASE}/ReadingType",
                                  f"<ReadingType {espi}>{fields}</ReadingType>"))
            for n, block in enumerate(r["blocks"]):
                body = (f"<IntervalBlock {espi}>"
                        + "".join(_interval(*iv) for iv in block) + "</IntervalBlock>")
                if r["link_block"]:
                    entries.append(_entry(f"{mr_href}/IntervalBlock/{n + 1}",
                                          f"{mr_href}/IntervalBlock", body))
                else:
                    entries.append(_entry(f"{BASE}/IntervalBlock/{n + 1}", "", body))
    return (f'<?xml version="1.0" encoding="UTF-8"?>{prolog}'
            f'<feed xmlns="http://www.w3.org/2005/Atom"><id>urn:uuid:feed</id>'
            f'<title>Green Button Usage Feed</title>'
            f'<link href="{customer}/UsagePoint" rel="self"/>'
            + "".join(entries) + "</feed>").encode()
