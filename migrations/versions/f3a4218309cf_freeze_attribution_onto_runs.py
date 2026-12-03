"""freeze who made each judgement onto the run; record raising, user creation, token issue

Revision ID: f3a4218309cf
Revises: 8d706b812e28
Create Date: 2026-12-01 19:00:00.000000

8d706b812e28 recorded the principal on every live judgement record, and the evidence
pack measured them LIVE. A review of that change reproduced, through the real endpoints,
four ways a live measurement misstates a filed run:

  * a person re-declaring an org-key Scope 3 screen turned an older run's verdict from
    OPEN to CLOSED — the live row's decider is replaced in place;
  * `POST /activities/scope?scope=unset` after a run removed that run's uncaptured
    declaration from its own verdict;
  * resolving a finding, entering the opinion ON THAT RUN, a later disposition and a
    Scope 3 screen for a DIFFERENT period each moved the run's content_hash — the stamp
    an assuror holds the run to;
  * the shared organisation key could create a user, mint that user a token, and act
    as them, with nothing recording that it had.

So:

  calculation_runs.attribution_statement   who made each judgement the run rests on,
                                           frozen when it is computed (JSON). The pack
                                           reads THIS, so it cannot move afterwards.
  run_scope3_declarations.declared_actor   the decider frozen with each screen, and
  run_entity_boundary.declared_actor       with each entity's control assertion.
  assurance_findings.raised_actor          a finding's severity gates an unqualified
                                           opinion, and a tenant credential enters it.
  users.created_by, api_tokens.issued_by   who vouched for an identity and who minted
                                           the credential that acts as it.

NULL IS AN ANSWER, NEVER BACK-FILLED. A run computed before this has no statement, and
the pack says NOT MEASURED for it rather than measuring it today and calling that the
run. A user or token created before this has no recorded issuer, which the pack reports
as UNKNOWN, never as clean. No `*_user_id` carries a ForeignKey, for the reasons given
in 8d706b812e28: calculation_runs and users are FK targets, and plain ADD COLUMN is the
only alteration this migration makes.
"""
from alembic import op
import sqlalchemy as sa


revision: str = 'f3a4218309cf'
down_revision: str = '8d706b812e28'
branch_labels = None
depends_on = None


_COLUMNS = (
    ("calculation_runs", (("attribution_statement", sa.Text()),)),
    ("run_scope3_declarations", (("declared_actor", sa.String()),
                                 ("declared_actor_user_id", sa.Integer()))),
    ("run_entity_boundary", (("declared_actor", sa.String()),
                             ("declared_actor_user_id", sa.Integer()))),
    ("assurance_findings", (("raised_actor", sa.String()),
                            ("raised_actor_user_id", sa.Integer()))),
    ("users", (("created_by", sa.String()),
               ("created_by_user_id", sa.Integer()))),
    ("api_tokens", (("issued_by", sa.String()),
                    ("issued_by_user_id", sa.Integer()))),
)


def upgrade() -> None:
    # Plain ADD COLUMN only, nullable, no server_default: calculation_runs and users are
    # FK targets, and a default would back-fill a claim about who decided.
    for table, cols in _COLUMNS:
        for name, type_ in cols:
            op.add_column(table, sa.Column(name, type_, nullable=True))


def downgrade() -> None:
    for table, cols in reversed(_COLUMNS):
        for name, _type in reversed(cols):
            op.drop_column(table, name)
