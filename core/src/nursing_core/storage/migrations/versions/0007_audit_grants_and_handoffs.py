"""The audit log, the grants MCP clients use, and handoff drafts.

- `audit_event`: append-only, each row linked to the one before by its hash. UPDATE, DELETE and
  TRUNCATE are refused by the same trigger as the signed record. `seq` has no database sequence:
  the append counts, so a rollback leaves no gap. The ids have no foreign keys, so an append never
  waits on another row.
- `mcp_grant`: one person's access to one encounter's chart for one shift, 12 hours at most. Only
  the token's hash is kept.
- `handoff`: a handoff draft and the job that writes it.

Only new tables, so it is safe on a live database. This file is a fixed record, like 0001: it
never imports `storage/tables.py`.

Revision ID: 0007
Revises: 0006
"""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

_SHIFT = """
            shift_code text NOT NULL,
            shift_label text NOT NULL,
            shift_starts_at timestamp with time zone NOT NULL,
            shift_ends_at timestamp with time zone NOT NULL,
            shift_date date NOT NULL,
            shift_timezone text NOT NULL,"""


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE audit_event (
            seq bigint NOT NULL,
            at timestamp with time zone NOT NULL,
            kind text NOT NULL,
            source text NOT NULL,
            actor_id uuid,
            encounter_id uuid,
            subject_id uuid,
            details jsonb NOT NULL,
            prev_hash text NOT NULL,
            hash text NOT NULL,
            CONSTRAINT pk_audit_event PRIMARY KEY (seq),
            CONSTRAINT ck_audit_event_kind_values CHECK (kind IN (
                'patient_list_viewed', 'patient_viewed', 'note_viewed', 'handoff_viewed',
                'rough_note_added', 'note_drafted', 'note_edited', 'note_signed',
                'note_discarded', 'handoff_drafted', 'pin_failed', 'pin_locked', 'pin_reset',
                'staff_invited', 'staff_revoked', 'grant_created', 'grant_revoked',
                'tool_called')),
            CONSTRAINT ck_audit_event_source_values
                CHECK (source IN ('api', 'mcp', 'agent', 'system')),
            CONSTRAINT ck_audit_event_seq_positive CHECK (seq > 0),
            CONSTRAINT ck_audit_event_prev_hash_is_hex CHECK (prev_hash ~ '^[0-9a-f]{64}$'),
            CONSTRAINT ck_audit_event_hash_is_hex CHECK (hash ~ '^[0-9a-f]{64}$')
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_audit_event_actor_id_kind_subject_id_at "
        "ON audit_event (actor_id, kind, subject_id, at)"
    )
    op.execute(
        "CREATE TRIGGER audit_event_append_only BEFORE UPDATE OR DELETE ON audit_event "
        "FOR EACH ROW EXECUTE FUNCTION refuse_change_of_record()"
    )
    op.execute(
        "CREATE TRIGGER audit_event_no_truncate BEFORE TRUNCATE ON audit_event "
        "FOR EACH STATEMENT EXECUTE FUNCTION refuse_change_of_record()"
    )
    op.execute(
        f"""
        CREATE TABLE mcp_grant (
            id uuid NOT NULL,
            token_hash text NOT NULL,
            user_id uuid NOT NULL,
            encounter_id uuid NOT NULL,{_SHIFT}
            created_at timestamp with time zone NOT NULL,
            expires_at timestamp with time zone NOT NULL,
            revoked_at timestamp with time zone,
            CONSTRAINT pk_mcp_grant PRIMARY KEY (id),
            CONSTRAINT fk_mcp_grant_user_id_app_user FOREIGN KEY (user_id) REFERENCES app_user (id),
            CONSTRAINT fk_mcp_grant_encounter_id_encounter
                FOREIGN KEY (encounter_id) REFERENCES encounter (id),
            CONSTRAINT uq_mcp_grant_token_hash UNIQUE (token_hash),
            CONSTRAINT ck_mcp_grant_token_hash_is_hex CHECK (token_hash ~ '^[0-9a-f]{{64}}$'),
            CONSTRAINT ck_mcp_grant_shift_has_a_length CHECK (shift_ends_at > shift_starts_at),
            CONSTRAINT ck_mcp_grant_lasts_at_most_12_hours CHECK (
                expires_at > created_at AND expires_at <= created_at + interval '12 hours')
        )
        """
    )
    op.execute("CREATE INDEX ix_mcp_grant_user_id ON mcp_grant (user_id)")
    op.execute(
        f"""
        CREATE TABLE handoff (
            id uuid NOT NULL,
            encounter_id uuid NOT NULL,
            requested_by uuid NOT NULL,{_SHIFT}
            idempotency_key text NOT NULL,
            mode text NOT NULL,
            status text NOT NULL,
            failure text,
            attempts integer DEFAULT 0 NOT NULL,
            claimed_at timestamp with time zone,
            sent_at timestamp with time zone,
            created_at timestamp with time zone NOT NULL,
            updated_at timestamp with time zone NOT NULL,
            draft jsonb,
            generation jsonb,
            CONSTRAINT pk_handoff PRIMARY KEY (id),
            CONSTRAINT fk_handoff_encounter_id_encounter
                FOREIGN KEY (encounter_id) REFERENCES encounter (id),
            CONSTRAINT fk_handoff_requested_by_app_user
                FOREIGN KEY (requested_by) REFERENCES app_user (id),
            CONSTRAINT uq_handoff_requested_by_idempotency_key
                UNIQUE (requested_by, idempotency_key),
            CONSTRAINT ck_handoff_mode_values CHECK (mode IN ('packed', 'agent')),
            CONSTRAINT ck_handoff_status_values
                CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
            CONSTRAINT ck_handoff_failure_values CHECK (failure IN (
                'ai_budget_reached', 'model_refused', 'invalid_output', 'provider_error',
                'replay_missing', 'note_unsendable')),
            CONSTRAINT ck_handoff_failure_only_when_failed
                CHECK ((status = 'failed') = (failure IS NOT NULL)),
            CONSTRAINT ck_handoff_draft_only_when_succeeded
                CHECK ((status = 'succeeded') = (draft IS NOT NULL)),
            CONSTRAINT ck_handoff_attempts_not_negative CHECK (attempts >= 0),
            CONSTRAINT ck_handoff_shift_has_a_length CHECK (shift_ends_at > shift_starts_at)
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_handoff_encounter_id_created_at ON handoff (encounter_id, created_at)"
    )
    op.execute("CREATE INDEX ix_handoff_status ON handoff (status)")


def downgrade() -> None:
    raise NotImplementedError("a live migration is undone by a new one, never by a downgrade")
