"""Unwired durable callback challenge; do not add to a deployable release.

Revision ID: 0018
Revises: 0017

One current challenge per call. This is not media evidence or consent. A future
reviewed writer must lock Call -> Challenge, validate current authority and
expiry, and atomically save the case and 0017 receipt before consumption.
Its conditional update must match tenant, call, exact challenge ID, generation,
armed status and unexpired window. The receipt must bind the verified challenge
ID and generation; the trigger below only checks a receipt exists for the call,
not that it proves this generation. Expiry denies use but does not scrub on its
own. A reviewed invalidation-on-expiry routine must lock and match the same
generation before scrubbing, never invalidate a replacement row.
Pseudonymous IDs and clocks remain subject to an approved retention policy.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _role() -> str:
    role = context.get_x_argument(as_dictionary=True).get("app_role", "voxera_app")
    if not role.replace("_", "").isascii() or not role.replace("_", "").isalnum():
        raise ValueError("invalid app_role")
    return '"' + role + '"'


def upgrade() -> None:
    op.create_table(
        "phone_callback_challenges",
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("call_id", sa.UUID(), nullable=False),
        sa.Column("challenge_id", sa.UUID(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("prompt_attempt_id", sa.UUID(), nullable=False),
        sa.Column("draft_id", sa.UUID(), nullable=False),
        sa.Column("draft_version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(12), nullable=False, server_default="armed"),
        sa.Column("armed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("terminal_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("media_clock_id", sa.UUID(), nullable=False),
        sa.Column("armed_media_sequence", sa.BigInteger(), nullable=False),
        sa.Column("armed_media_at_ms", sa.BigInteger(), nullable=False),
        sa.Column("media_expires_at_ms", sa.BigInteger(), nullable=False),
        sa.Column("draft_hmac", sa.LargeBinary(), nullable=True),
        sa.Column("media_binding_hmac", sa.LargeBinary(), nullable=True),
        sa.Column("digest_key_version", sa.SmallInteger(), nullable=True),
        sa.PrimaryKeyConstraint("organization_id", "call_id", name="pk_phone_callback_challenge"),
        sa.UniqueConstraint("organization_id", "challenge_id", name="uq_phone_callback_current_challenge_id"),
        sa.ForeignKeyConstraint(
            ["call_id", "organization_id"],
            ["public.calls.id", "public.calls.organization_id"],
            name="fk_phone_callback_challenge_call",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("generation > 0 AND draft_version > 0", name="ck_phone_callback_challenge_versions"),
        sa.CheckConstraint(
            "challenge_id <> '00000000-0000-0000-0000-000000000000'::uuid "
            "AND prompt_attempt_id <> '00000000-0000-0000-0000-000000000000'::uuid "
            "AND draft_id <> '00000000-0000-0000-0000-000000000000'::uuid "
            "AND media_clock_id <> '00000000-0000-0000-0000-000000000000'::uuid",
            name="ck_phone_callback_challenge_ids",
        ),
        sa.CheckConstraint("status IN ('armed', 'invalidated', 'consumed')", name="ck_phone_callback_challenge_status"),
        sa.CheckConstraint(
            "isfinite(armed_at) AND isfinite(expires_at) AND expires_at > armed_at "
            "AND expires_at <= armed_at + interval '120 seconds' "
            "AND ((status = 'armed' AND terminal_at IS NULL) OR "
            "(status <> 'armed' AND terminal_at IS NOT NULL AND isfinite(terminal_at) AND terminal_at >= armed_at))",
            name="ck_phone_callback_challenge_wall_window",
        ),
        sa.CheckConstraint(
            "armed_media_sequence >= 0 AND armed_media_at_ms >= 0 "
            "AND media_expires_at_ms > armed_media_at_ms "
            "AND media_expires_at_ms::numeric - armed_media_at_ms <= 30000",
            name="ck_phone_callback_challenge_media_window",
        ),
        sa.CheckConstraint(
            "(status = 'armed' AND draft_hmac IS NOT NULL AND octet_length(draft_hmac) = 32 "
            "AND media_binding_hmac IS NOT NULL AND octet_length(media_binding_hmac) = 32 "
            "AND digest_key_version IS NOT NULL AND digest_key_version > 0) OR "
            "(status <> 'armed' AND draft_hmac IS NULL AND media_binding_hmac IS NULL AND digest_key_version IS NULL)",
            name="ck_phone_callback_challenge_digest_state",
        ),
        schema="public",
    )
    op.execute("""
        CREATE FUNCTION public.enforce_phone_callback_challenge_state()
        RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            ts timestamptz := clock_timestamp();
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.status <> 'armed' OR NEW.generation <> 1 THEN
                    RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'Invalid initial callback challenge';
                END IF;
                NEW.armed_at := ts;
                NEW.terminal_at := NULL;
                RETURN NEW;
            END IF;

            -- This prototype pins one monotonic clock domain per call. A clock
            -- reset/reconnect cannot re-arm it; require fresh call authority.
            IF (NEW.organization_id, NEW.call_id, NEW.media_clock_id)
                    IS DISTINCT FROM (OLD.organization_id, OLD.call_id, OLD.media_clock_id)
                    OR OLD.status = 'consumed' THEN
                RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'Immutable callback challenge';
            END IF;

            IF NEW.status = 'armed' AND NEW.generation::bigint = OLD.generation::bigint + 1
                   AND NEW.challenge_id <> OLD.challenge_id AND NEW.prompt_attempt_id <> OLD.prompt_attempt_id
                   AND NEW.armed_media_sequence > OLD.armed_media_sequence
                   AND NEW.armed_media_at_ms > OLD.armed_media_at_ms THEN
                NEW.armed_at := ts;
                NEW.terminal_at := NULL;
                RETURN NEW;
            END IF;

            IF OLD.status = 'armed' AND NEW.status IN ('invalidated', 'consumed')
                   AND (NEW.generation, NEW.challenge_id, NEW.prompt_attempt_id, NEW.draft_id,
                        NEW.draft_version, NEW.expires_at, NEW.armed_media_sequence, NEW.armed_media_at_ms,
                        NEW.media_expires_at_ms)
                       IS NOT DISTINCT FROM
                       (OLD.generation, OLD.challenge_id, OLD.prompt_attempt_id, OLD.draft_id,
                        OLD.draft_version, OLD.expires_at, OLD.armed_media_sequence, OLD.armed_media_at_ms,
                        OLD.media_expires_at_ms) THEN
                IF NEW.status = 'consumed' AND (ts < OLD.armed_at OR ts >= OLD.expires_at) THEN
                    RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'Callback challenge is outside its wall window';
                END IF;
                IF NEW.status = 'consumed' AND NOT EXISTS (
                    SELECT 1 FROM public.phone_callback_receipts
                    WHERE organization_id = OLD.organization_id AND call_id = OLD.call_id AND case_id IS NOT NULL
                ) THEN
                    RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'Callback receipt is required for consumption';
                END IF;
                NEW.armed_at := OLD.armed_at;
                NEW.terminal_at := greatest(ts, OLD.armed_at);
                NEW.draft_hmac := NULL;
                NEW.media_binding_hmac := NULL;
                NEW.digest_key_version := NULL;
                RETURN NEW;
            END IF;

            RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'Invalid callback challenge transition';
        END;
        $$;
        REVOKE ALL ON FUNCTION public.enforce_phone_callback_challenge_state() FROM PUBLIC;
        CREATE TRIGGER enforce_phone_callback_challenge_state
            BEFORE INSERT OR UPDATE ON public.phone_callback_challenges
            FOR EACH ROW EXECUTE FUNCTION public.enforce_phone_callback_challenge_state();
    """)
    role = _role()
    op.execute(f"""
        ALTER TABLE public.phone_callback_challenges ENABLE ROW LEVEL SECURITY;
        CREATE POLICY phone_callback_challenge_read ON public.phone_callback_challenges FOR SELECT TO {role}
            USING (organization_id = public.app_org());
        CREATE POLICY phone_callback_challenge_insert ON public.phone_callback_challenges FOR INSERT TO {role}
            WITH CHECK (organization_id = public.app_org());
        CREATE POLICY phone_callback_challenge_update ON public.phone_callback_challenges FOR UPDATE TO {role}
            USING (organization_id = public.app_org()) WITH CHECK (organization_id = public.app_org());
        REVOKE ALL ON public.phone_callback_challenges FROM PUBLIC;
        REVOKE ALL ON public.phone_callback_challenges FROM {role};
        GRANT SELECT ON public.phone_callback_challenges TO {role};
        GRANT INSERT (organization_id, call_id, challenge_id, prompt_attempt_id, draft_id, draft_version,
                      expires_at, media_clock_id, armed_media_sequence, armed_media_at_ms, media_expires_at_ms,
                      draft_hmac, media_binding_hmac, digest_key_version)
            ON public.phone_callback_challenges TO {role};
        GRANT UPDATE (challenge_id, generation, prompt_attempt_id, draft_id, draft_version, status,
                      expires_at, armed_media_sequence, armed_media_at_ms, media_expires_at_ms,
                      draft_hmac, media_binding_hmac, digest_key_version)
            ON public.phone_callback_challenges TO {role};
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE public.phone_callback_challenges IN ACCESS EXCLUSIVE MODE;
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.phone_callback_challenges) THEN
                RAISE EXCEPTION '0018 downgrade blocked: phone callback challenges exist';
            END IF;
        END;
        $$;
    """)
    op.drop_table("phone_callback_challenges", schema="public")
    op.execute("DROP FUNCTION public.enforce_phone_callback_challenge_state()")
