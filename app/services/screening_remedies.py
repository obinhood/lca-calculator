"""The calls that clear the refusals of the screening gate (`screening.completeness`)."""
import json
from functools import cached_property
from typing import Callable, Optional

from sqlalchemy.orm import Session

from .declared_again import UPLOAD, VOID, declared_again
from .remedies import BIND, SCREEN, _counted, _first, named


class Register:
    """The screening register as it stands now, read once for the remedies of one gate, about
    one run.

    A finding stands until the next screen, so it is no sign that something is left to do: a
    row is bound to a factor and its finding still says it cannot be priced. What the next run
    is refused for is the ledger, read as that run's freeze reads it (screening.summary)."""

    def __init__(self, db: Session, run):
        self.db, self.run = db, run

    @cached_property
    def _data(self) -> tuple:
        """(the latest pass, the fingerprint of the activities as they are stored now)."""
        from . import screening_pass
        org = self.run.organisation_id
        return screening_pass.latest(self.db, org), screening_pass.fingerprint(self.db, org)[2]

    @cached_property
    def current(self) -> bool:
        last, now = self._data
        return last is not None and last.activities_fingerprint == now

    @cached_property
    def ledger(self) -> dict:
        from .screening import summary
        last, now = self._data
        s = summary(self.db, self.run.organisation_id, data_digest=now, judged_against=last)
        return {**s["misstatement_ledger"], "open_blocking": s["open_blocking"]}

    def screen(self) -> Optional[str]:
        """The latest pass must have read the data the next run is computed from."""
        return None if self.current else SCREEN

    def _rows(self, wanted: Callable) -> tuple:
        """(activities, finding ids) of the live findings `wanted` accepts. One marked
        corrected counts while the data is what the screen found it in, and not after."""
        from ..models import ActivityFinding
        acts, found = set(), []
        for f in self.db.query(ActivityFinding).filter(
                ActivityFinding.organisation_id == self.run.organisation_id,
                ActivityFinding.status != "superseded"):
            if wanted(f) and (f.status != "corrected" or self.current):
                found.append(f.id)
                acts.update(json.loads(f.related_activity_ids or "[]") or [f.activity_id])
        return _counted(self.db, acts), found

    def fix_rows(self, refused: Callable, wanted: Callable, *, dispose: bool = False,
                 unpriced: bool = False) -> Optional[str]:
        """Take the wrong rows out and screen what is left, while the ledger is still one a
        run is `refused` for. `dispose`: accepting the finding clears the refusal too;
        `unpriced`: so does a factor, for the rows that cannot be priced now."""
        if not refused(self.ledger):
            return self.screen()
        rows, found = self._rows(wanted)
        if unpriced:
            from .screening import _effect_kg
            rows = [a for a in rows if _effect_kg(self.db, a) is None]
        if not rows:
            return SCREEN
        ways = []
        if unpriced:
            ways.append(BIND)
        if dispose:
            ways.append(f"accept what was found (POST /activities/findings/{{finding_id}}"
                        f"/dispose?status=accepted&reason_code=, with JSON note, for findings "
                        f"{named(found)})")
        shown = _first(sorted(a.id for a in rows))[0]
        declared = declared_again(_counted(self.db, map(int, shown), whole=True))
        ways.append(f"void {'a row that cannot be priced' if unpriced else 'each wrong row'} "
                    f"({VOID}) and upload the right one, unless it is there already ({UPLOAD})"
                    + (f", then {declared}" if declared else ""))
        return (f"for activities {named(a.id for a in rows)} (GET /activities/findings says "
                f"what was found), {', or '.join(ways)}; {SCREEN}")
