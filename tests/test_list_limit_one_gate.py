"""`limit` means 1..1000 on every paginated endpoint.

`main._page_args` is "one gate for every paginated endpoint, so `limit` means the same
thing (1..1000, never clamped) wherever a caller meets it", and `services.pagination`
validates 1..1000 (MAX_LIMIT). The 23 read-back lists built by `_list_page` kept a gate
of their own, LIST_PAGE_MAX = 500: GET /activities?limit=600 answered 400 "limit must be
1..500" while GET /runs?limit=600 answered 200.
"""
from fastapi.routing import APIRoute

from app import main as main_mod
from tests.finite_util import fenv, finite_migrated  # noqa: F401  (fixtures)


def _read_back_lists():
    """Every GET built by `_register_list_endpoints`, read from the route table."""
    return sorted(r.path for r in main_mod.app.routes
                  if isinstance(r, APIRoute) and "GET" in r.methods
                  and "_register_list_endpoints" in r.endpoint.__qualname__)


def test_every_read_back_list_takes_the_limit_every_other_list_takes(fenv):
    paths = _read_back_lists()
    assert len(paths) >= 23, paths          # the 23 there were; a list added since is held too
    # The reference: a paginated endpoint that already goes through the one gate.
    runs_over = fenv.c.get("/runs", headers=fenv.hdr, params={"limit": 1001})
    assert runs_over.status_code == 400
    assert runs_over.json()["detail"] == "limit must be 1..1000"
    assert fenv.c.get("/runs", headers=fenv.hdr, params={"limit": 600}).status_code == 200

    answered = {}
    for path in paths:
        mid = fenv.c.get(path, headers=fenv.hdr, params={"limit": 600})
        top = fenv.c.get(path, headers=fenv.hdr, params={"limit": 1000})
        over = fenv.c.get(path, headers=fenv.hdr, params={"limit": 1001})
        zero = fenv.c.get(path, headers=fenv.hdr, params={"limit": 0})
        answered[path] = (mid.status_code, top.status_code, over.status_code,
                          over.json().get("detail"), zero.status_code)
    # 600 and 1000 are inside the contract; 1001 and 0 are outside it, refused with the
    # message the one gate gives, never clamped.
    wrong = {p: a for p, a in answered.items()
             if a != (200, 200, 400, "limit must be 1..1000", 400)}
    assert not wrong, wrong


def test_a_read_back_page_of_1000_returns_up_to_1000_rows_with_the_page_block(fenv):
    """Accepted means served: the window asked for, not a silent 500 of it."""
    for i in range(3):
        r = fenv.c.post("/reporting_periods", headers=fenv.hdr, params={
            "label": f"FY{2020 + i}", "start_date": f"{2020 + i}-01-01",
            "end_date": f"{2020 + i}-12-31"})
        assert r.status_code == 200, r.text
    body = fenv.c.get("/reporting_periods", headers=fenv.hdr, params={"limit": 1000}).json()
    assert (len(body.get("items", [])), body.get("limit"), body.get("has_more")) == (
        3, 1000, False)
