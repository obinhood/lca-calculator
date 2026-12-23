"""A footprint the organisation PUBLISHED is not materialised: refused, naming why, before
anything is written.

A factor stands for a supplier standing behind its figure, and only a RECEIVED footprint is
that (`pact_factor.withdrawn_footprint`): a factor minted from one the organisation publishes
itself is refused by every binding and released from any line at the next run. Materialise
did not look at the direction, so it minted that factor with a 200, `materialised: true` and
the best pedigree there is, and the preview said it could.
"""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_mod
from app.database import Base
from app.models import EmissionFactor
from tests.test_pact_factor import _doc


@pytest.fixture
def api():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()
    main_mod.app.dependency_overrides[main_mod.get_db] = override
    client = TestClient(main_mod.app)
    hdr = {"X-API-Key": client.post("/organisations",
                                    params={"name": "Owner"}).json()["api_key"]}
    ids = {}
    for direction in ("published", "received"):          # the same document, but its id
        r = client.post("/pact/footprints/import", headers=hdr,
                        params={"direction": direction}, json=_doc())
        assert r.status_code == 200 and r.json()["stored"], r.text
        ids[direction] = r.json()["id"]
    try:
        yield client, hdr, ids, Session
    finally:
        main_mod.app.dependency_overrides.clear()


def _pact_factors(Session):
    s = Session()
    try:
        return s.query(EmissionFactor).filter(EmissionFactor.source == "PACT").count()
    finally:
        s.close()


def test_a_published_footprint_is_refused_naming_why_and_nothing_is_written(api):
    client, hdr, ids, Session = api
    r = client.post(f"/pact/footprints/{ids['published']}/materialise", headers=hdr)
    assert r.status_code == 422, f"HTTP {r.status_code} {r.text[:160]}"
    body = r.json()
    assert body["materialised"] is False and "factor_id" not in body, body
    (why,) = [p for p in body["problems"] if "published" in p]
    assert "received" in why and "supplier" in why, why
    assert why in body["reason"]
    assert _pact_factors(Session) == 0, "a factor was written"


def test_the_preview_says_so_too(api):
    client, hdr, ids, Session = api
    v = client.get(f"/pact/footprints/{ids['published']}/materialisation", headers=hdr).json()
    assert (v["can_materialise"], v["factor_preview"]) == (False, None), v
    assert any("published" in p for p in v["problems"]), v


def test_the_same_footprint_received_is_materialised(api):
    """The control varies the cause, the direction, and nothing else."""
    client, hdr, ids, Session = api
    v = client.get(f"/pact/footprints/{ids['received']}/materialisation", headers=hdr).json()
    assert v["can_materialise"] is True, v
    r = client.post(f"/pact/footprints/{ids['received']}/materialise", headers=hdr)
    assert r.status_code == 200 and r.json()["materialised"] is True, r.text
    assert _pact_factors(Session) == 1
