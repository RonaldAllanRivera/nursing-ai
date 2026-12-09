"""A draft job can fail because its note can't be sent: `note_unsendable`.

- `draft_job.failure` may now be `note_unsendable`: the note holds a tag prompt v2 uses to mark
  it as data ("</rough_note>"), so no provider is called, and drafting the same note again would
  fail the same way. Until now such a job failed as `provider_error`.

Only the failure check is replaced, by one that allows every value it allowed before and this
one, so it is safe on a live database. This file is a fixed record, like 0001: it never imports
`storage/tables.py`.

Revision ID: 0006
Revises: 0005
"""

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

_FAILURES = [
    "ai_budget_reached",
    "model_refused",
    "invalid_output",
    "provider_error",
    "replay_missing",
    "note_unsendable",
]


def upgrade() -> None:
    op.drop_constraint(op.f("ck_draft_job_failure_values"), "draft_job", type_="check")
    listed = ", ".join(f"'{v}'" for v in _FAILURES)
    op.create_check_constraint(
        op.f("ck_draft_job_failure_values"), "draft_job", f"failure IN ({listed})"
    )


def downgrade() -> None:
    raise NotImplementedError("a live migration is undone by a new one, never by a downgrade")
