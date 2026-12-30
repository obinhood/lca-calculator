"""an hourly load row's id and a finding's are never given to another on SQLite

Revision ID: b6e9d4c1f728
Revises: a4c7e92d5b18
Create Date: 2026-12-29 16:00:00

Both are deleted, and both are named by an id the API printed before. The hourly report lists
the rows it withholds by id, for DELETE /hourly/loads/{id}; a finding is decided by id, with
POST /activities/findings/{id}/dispose, and goes with its activity (DELETE /activities/{id},
or retention). SQLite gave the next row the highest id left plus one, so a request made from
the older list met another row. Measured: load row 2 was deleted, the next hour uploaded was
stored as 2, and the same DELETE sent again deleted it; a finding on an erased invoice had id
1, the next screen gave 1 to a finding on two other rows, and accepting the first accepted
that one, which nobody had looked at.

The tables are rebuilt AUTOINCREMENT, as f5c2e8a70b14 did for activities, in one transaction.
No column of the database holds either id, so each sequence starts at the highest its table
holds: an id given away before this is not known. PostgreSQL's sequences never go back, and
its tables are left as they are.

The other rows a request deletes are not named by id afterwards: a mapping event goes with its
activity and no request takes its id, and a PACT token's id is never shown.

DOWNGRADE rebuilds the tables as they were, and with them the old numbering.
"""
from typing import Sequence, Union

from alembic import op

from migrations.sqlite_rebuild import rebuild

# revision identifiers, used by Alembic.
revision: str = 'b6e9d4c1f728'
down_revision: Union[str, None] = 'a4c7e92d5b18'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# With the tab before it: `organisation_id INTEGER NOT NULL, ` ends in the same words.
PLAIN, KEY = "\tid INTEGER NOT NULL, ", "PRIMARY KEY (id), \n\t"
AUTOINCREMENT = "\tid INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, "
# Each table, and the constraint its key was written before.
TABLES = (("hourly_loads", "CONSTRAINT uq_hourly_load_point_hour "),
          ("activity_findings", "CONSTRAINT uq_finding_org_key "))


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        for table, _ in TABLES:
            rebuild(bind, table, (PLAIN, AUTOINCREMENT), (KEY, ""))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        for table, first in TABLES:
            rebuild(bind, table, (AUTOINCREMENT, PLAIN), (first, KEY + first))
