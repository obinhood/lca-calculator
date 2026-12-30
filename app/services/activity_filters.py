"""The part of the activity list a request asks for (GET /activities).

The list read no parameter but its page: asked for one entity's rows it answered 200 with
the organisation's, and a count of them all. Each filter here narrows the list to the rows
it names, given together they narrow each other, and the page and `total_matched` are
those of what is left. A value that cannot be read is refused, never passed over.

THE DATES are the rule a run's activities are chosen by, `calc.covered_by`, asked and not
written again: a row whose declared window meets the days asked for is listed whatever its
own date says, one whose window does not is left out, and a row with no readable date is
listed under every date, because every run reads it (and reports it as a data error). That
rule reads stored text no database comparison reads alike, so it is asked over the dates
alone, in memory, and only the page's rows are read whole. Every other filter is the
database's.

A voided row is listed under a filter as it is without one: the list shows what is stored.
"""
from types import SimpleNamespace
from typing import List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Query

from ..models import ActivityRecord
from .calc import covered_by
from .carbon_register import RegisterRefused
from .dates import DateRefused, canonical_day
from .entity_withdrawal import attributed_to
from .pagination import page_of, page_of_query

# What an activity's match with a factor can be (models.ActivityRecord.mapping_status). A
# row stored with none is unmapped, as the evidence pack reads it.
MAPPING_STATUSES = ("unmapped", "auto", "needs_review", "approved", "overridden")

# Ids a query names at a time: under SQLite's oldest variable limit.
_BATCH = 500


def of_category(category: str):
    """The condition that an activity is of `category`, for the list and for every declaration
    made on the activities of one. An upload stores a category trimmed and in lower case, so
    that is how one asked for is read: matched as typed, `Electricity` picked no row and the
    declaration answered 200 with `updated: 0`. A blank one names the rows that state none."""
    return func.coalesce(ActivityRecord.category, "") == category.strip().lower()


def narrowed(query: Query, organisation_id: int, *, entity_id: Optional[int] = None,
             to_organisation: Optional[bool] = None, category: Optional[str] = None,
             source_file: Optional[str] = None, mapping_status: Optional[str] = None) -> Query:
    """`query`, over the organisation's activities, narrowed by each of these that is given.
    RegisterRefused: 404 for an entity that is not this organisation's, 400 for a status
    there is none of and for an entity asked for together with the organisation itself."""
    if to_organisation and entity_id is not None:
        raise RegisterRefused(400, (
            "an activity is attributed to an entity or to the organisation itself, never both: "
            "send entity_id or to_organisation=true"))
    if entity_id is not None:
        query = query.filter(attributed_to(query.session, organisation_id, entity_id))
    if to_organisation is not None:
        itself = ActivityRecord.entity_id.is_(None)
        query = query.filter(itself if to_organisation else ~itself)
    if category is not None:
        query = query.filter(of_category(category))
    if source_file is not None:
        query = query.filter(func.coalesce(ActivityRecord.source_file, "") == source_file)
    if mapping_status is not None:
        if mapping_status not in MAPPING_STATUSES:
            raise RegisterRefused(
                400, f"mapping_status must be one of {list(MAPPING_STATUSES)}")
        query = query.filter(
            func.coalesce(ActivityRecord.mapping_status, "unmapped") == mapping_status)
    return query


def page(query: Query, limit: int, offset: int, *, date_from: Optional[str] = None,
         date_to: Optional[str] = None) -> dict:
    """One page of `query`, which is in its order, over the days from `date_from` to
    `date_to`, both inclusive and either of them open. DateRefused (400) for a value that is
    no date written YYYY-MM-DD, or an end before the start."""
    start, end = canonical_day(date_from, "date_from"), canonical_day(date_to, "date_to")
    if start is not None and end is not None and end < start:
        raise DateRefused("date_from must be on or before date_to")
    if start is None and end is None:
        return page_of_query(query, limit, offset)
    dated = query.with_entities(ActivityRecord.id, ActivityRecord.date,
                                ActivityRecord.coverage_start, ActivityRecord.coverage_end)
    asked = page_of(covered_by(dated.all(), SimpleNamespace(start_date=start, end_date=end)),
                    limit, offset)
    return {**asked, "rows": _whole(query, [r.id for r in asked["rows"]])}


def _whole(query: Query, ids: List[int]) -> list:
    """The activities of `ids`, which are in the query's order, and so are these. One erased
    since it was named is left out."""
    rows = []
    for i in range(0, len(ids), _BATCH):
        rows += query.filter(ActivityRecord.id.in_(ids[i:i + _BATCH]))
    return rows
