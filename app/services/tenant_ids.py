"""The record a write names by id must be the calling organisation's own.

Another organisation's id and an id that exists nowhere get one answer, the same 404, and
get it before anything is written. `POST /removals` stored the three ids it takes without
looking at them: another tenant's reporting period, or removal record, was a 200 and a row
naming it, where an id that exists nowhere was a 500 from the foreign key, so the answer
told a caller which ids exist for someone else; any entity id at all was stored. `POST
/calculate/run` answered both kinds of period id with 400, where every read says 404.

Free of HTTP, like the rest of services/: `NotFoundForThisOrganisation` carries the
sentence, and the app answers it with 404 (`main._on_not_found_for_this_organisation`).
tests/test_tenant_ids_on_writes.py walks every write that takes an id, so a new one is
asked the day it is added.
"""
from sqlalchemy.orm import Session

from ..models import CarbonCredit, RemovalRecord, ReportingEntity, ReportingPeriod

# What a refusal calls each record: the words the routes that already checked one use.
_NAMES = {ReportingPeriod: "reporting period", ReportingEntity: "entity",
          RemovalRecord: "removal record", CarbonCredit: "credit"}

# The widest integer SQLite stores. An id past it exists nowhere, but the driver will not
# bind it (OverflowError, a 500) where any other id that exists nowhere is a miss.
_MAX_ID = 2 ** 63 - 1


class NotFoundForThisOrganisation(LookupError):
    """An id naming no record of this organisation's: another organisation's, or none."""


def own(db: Session, organisation_id: int, *named) -> None:
    """Pass when each (model, id) of `named` is this organisation's own row; None names
    none, and passes.

    Any other id, another organisation's or one that exists nowhere, raises
    NotFoundForThisOrganisation, with the same sentence for both."""
    for model, record_id in named:
        if record_id is not None and own_row(db, organisation_id, model, record_id) is None:
            raise NotFoundForThisOrganisation(f"{_NAMES[model]} not found for this organisation")


def own_row(db: Session, organisation_id: int, model, record_id: int):
    """This organisation's row of `model` with this id, or None: another organisation's
    row, an id that exists nowhere and one past the widest key alike."""
    row = db.get(model, record_id) if 0 < record_id <= _MAX_ID else None
    return row if row is not None and row.organisation_id == organisation_id else None
