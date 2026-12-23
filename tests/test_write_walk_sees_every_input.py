"""The guard on the guard of tests/test_tenant_ids_on_writes.py, by the cause itself.

`test_every_id_a_write_takes_is_walked` fails when a write takes an id the walk has no case
or reason for, and when a write reads a body the OpenAPI document does not describe. Each
case here adds such a write to the app (tests/write_inputs_util.temporary_write) and asks
the walk again, which must fail and name it: an id one level down a body, in a map's
values, in an item of a tuple body (`prefixItems`), in a body documented inline, in a
header (which the document writes `entity-id`) or under a query alias (`ENTITY_ID`); a body
the document does not describe, read undecoded by the handler or by a dependency of one of
its dependencies; and a write the document leaves out altogether. Writes holding no id, or
describing their body, leave it passing: the walk refuses ids, not new routes.
"""
from typing import Dict, List, Tuple

from fastapi import Depends, Header, Query
from pydantic import BaseModel

from app import main as main_mod
from tests import test_tenant_ids_on_writes as walk
from tests.write_inputs_util import body_names, get, is_id, put, temporary_write


class _Line(BaseModel):
    activity_id: int


class _Lines(BaseModel):
    lines: List[_Line]
    by_key: Dict[str, _Line] = {}


class _Amounts(BaseModel):                       # the same shape, holding no id
    lines: List[Dict[str, float]]


def _parses(model):
    def parsed(body: model):                     # pragma: no cover - never called
        return {}
    return parsed


def _unparsed(raw: bytes = Depends(main_mod._request_body)):    # pragma: no cover
    return {}


def _reads_raw(raw: bytes = Depends(main_mod._request_body)):   # pragma: no cover
    return raw


def _unparsed_deeper(read: bytes = Depends(_reads_raw)):        # pragma: no cover
    return {}


def _headed(entity_id: int = Header(...)):                      # pragma: no cover
    return {}


def _aliased(entity: int = Query(..., alias="ENTITY_ID")):      # pragma: no cover
    return {}


def _said(path, endpoint, **extra):
    """What the walk says once `endpoint` is a POST at `path`."""
    with temporary_write(path, endpoint, **extra):
        try:
            walk.test_every_id_a_write_takes_is_walked()
        except AssertionError as exc:
            return str(exc)
    return "the walk passed"


def test_the_walk_sees_an_id_however_a_write_takes_it():
    inline = {"openapi_extra": main_mod._documented_body(_Lines)}
    for path, endpoint, extra, named in (
            ("/_test/nested", _parses(_Lines), {}, "lines[].activity_id"),
            ("/_test/mapped", _parses(_Lines), {}, "by_key{}.activity_id"),
            ("/_test/tuple", _parses(Tuple[_Line, int]), {}, "[].activity_id"),
            ("/_test/inline", _unparsed, inline, "lines[].activity_id"),
            ("/_test/inline_map", _unparsed, inline, "by_key{}.activity_id"),
            ("/_test/header", _headed, {}, "entity-id"),
            ("/_test/alias", _aliased, {}, "ENTITY_ID")):
        assert repr(("POST", path, named)) in _said(path, endpoint, **extra), path
    for path, endpoint, extra in (
            ("/_test/raw", _unparsed, {}),
            ("/_test/raw_deeper", _unparsed_deeper, {}),
            ("/_test/hidden", _parses(_Lines), {"include_in_schema": False})):
        assert repr(("POST", path)) in _said(path, endpoint, **extra), path
    assert _said("/_test/no_id", _parses(_Amounts)) == "the walk passed"
    assert _said("/_test/described", _unparsed, openapi_extra=main_mod._documented_body(
        _Amounts)) == "the walk passed"


def test_a_case_for_such_an_id_can_be_asked():
    """The harness names, reads and sets an input at any depth, and calls a name an id
    whatever its case and however its words are joined."""
    sent = {"lines": [{"activity_id": 1}, {"activity_id": 2}], "note": "n"}
    assert body_names(sent) == ["lines", "lines[].activity_id", "note"]
    assert get(sent, "lines[].activity_id") == 1 and get([sent], "[].note") == "n"
    assert put(sent, "lines[].activity_id", 9)["lines"] == [{"activity_id": 9}] * 2
    assert put([sent], "[].note", "m") == [{**sent, "note": "m"}]
    names = {"lines[].activity_id": True, "pfIds": True, "id": True, "entity-id": True,
             "ENTITY_ID": True, "X-Entity-IDs": True, "valid": False, "uuid": False,
             "paid": False, "x-api-key": False}
    assert {n: is_id(n) for n in names} == names
