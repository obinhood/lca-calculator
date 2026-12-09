"""Shared set-up for the meter register tests: a fresh in-memory database behind the API,
three reporting periods, and the calls the tests make."""
import io

D1 = [f"2027-01-01T{h:02d}:00:00" for h in range(24)]
D2 = [f"2027-01-02T{h:02d}:00:00" for h in range(24)]
PART = D1 + D2 + [f"2027-01-03T{h:02d}:00:00" for h in range(24)]


def api():
    """{client, hdr, Session, org_id, d1, d2, part} on a fresh database."""
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app import main as main_mod
    from app.database import Base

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
    made = client.post("/organisations", params={"name": "Meters"}).json()
    hdr = {"X-API-Key": made["api_key"]}

    def period(label, start, end):
        r = client.post("/reporting_periods", headers=hdr, params={
            "label": label, "start_date": start, "end_date": end})
        assert r.status_code == 200, r.text
        return r.json()["id"]

    yield {"client": client, "hdr": hdr, "Session": Session, "org_id": made["id"],
           "d1": period("D1", "2027-01-01", "2027-01-01"),
           "d2": period("D2", "2027-01-02", "2027-01-02"),
           "part": period("P3", "2027-01-01", "2027-01-03")}
    main_mod.app.dependency_overrides.clear()


def rows_for(point, hours, kwh):
    return [f"{h},{kwh},GB,{point}" for h in hours]


def csv_upload(env, rows):
    body = "\n".join(["hour_start,kwh,grid_region,metering_point"] + rows).encode()
    r = env["client"].post("/hourly/loads", headers=env["hdr"],
                           files={"file": ("l.csv", io.BytesIO(body), "text/csv")})
    assert r.status_code == 200 and r.json()["rejected"] == 0, r.text
    return r.json()


def register(env, point, *, label=None, hdr=None, expect=200, **params):
    r = env["client"].post("/hourly/meters", headers=hdr or env["hdr"],
                           params={"metering_point": point, **params},
                           json={"label": label} if label is not None else None)
    assert r.status_code == expect, r.text
    return r.json()


def retire(env, meter_id, active_to, *, hdr=None, expect=200):
    r = env["client"].post(f"/hourly/meters/{meter_id}/retire", headers=hdr or env["hdr"],
                           params={"active_to": active_to})
    assert r.status_code == expect, r.text
    return r.json()


def report(env, period_id):
    r = env["client"].get("/reports/hourly_scope2", headers=env["hdr"],
                          params={"reporting_period_id": period_id})
    assert r.status_code == 200, r.text
    return r.json()


def blocks_stating_completeness(body):
    """Every block in which #128 states whether the figures cover the period."""
    return [("cfe", body["cfe"]), ("emissions", body["emissions"]),
            ("emissions.hours_with_load_data", body["emissions"]["hours_with_load_data"]),
            ("hour_coverage", body["hour_coverage"]),
            ("deliverability", body["deliverability"]),
            ("certificates", body["certificates"])]
