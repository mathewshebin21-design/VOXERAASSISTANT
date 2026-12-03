"""Schema prototype only: no callback route, queue, provider, or activation.

Revision ID: 0017
Revises: 0016

A receipt means a case was saved, not delivered, acknowledged, or called
back. Case removal leaves a pseudonymous call ID and recorded-at tombstone until
call removal. That mechanism is not an approved retention or erasure policy. Do not apply to
shared environments or production without explicit review and authorization.
Downgrading a populated receipt table is blocked; plan approved retention and
recovery rather than discarding receipts as part of an application rollback.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _role() -> str:
    role = context.get_x_argument(as_dictionary=True).get("app_role", "voxera_app")
    if not role.replace("_", "").isascii() or not role.replace("_", "").isalnum():
        raise ValueError("invalid app_role")
    return '"' + role + '"'


def upgrade() -> None:
    op.create_table(
        "phone_callback_receipts",
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("call_id", sa.UUID(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=True),
        sa.Column("proof_hmac", sa.LargeBinary(), nullable=True),
        sa.Column("digest_key_version", sa.SmallInteger(), nullable=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("organization_id", "call_id", name="pk_phone_callback_receipt"),
        sa.UniqueConstraint("organization_id", "case_id", name="uq_phone_callback_receipt_case"),
        sa.ForeignKeyConstraint(
            ["call_id", "organization_id"],
            ["calls.id", "calls.organization_id"],
            name="fk_phone_callback_receipt_call",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "(case_id IS NULL AND proof_hmac IS NULL AND digest_key_version IS NULL) OR "
            "(case_id IS NOT NULL AND proof_hmac IS NOT NULL AND octet_length(proof_hmac) = 32 "
            "AND digest_key_version IS NOT NULL AND digest_key_version > 0)",
            name="ck_phone_callback_receipt_proof",
        ),
    )
    # PostgreSQL 16/18 supports a partial SET NULL column list. A second
    # trigger clears the keyed proof along with the actual case link.
    op.execute("""
        ALTER TABLE public.phone_callback_receipts ADD CONSTRAINT fk_phone_callback_receipt_case
        FOREIGN KEY (case_id, organization_id)
        REFERENCES public.caller_messages (id, organization_id)
        ON DELETE SET NULL (case_id)
    """)
    op.execute("""
        CREATE FUNCTION public.clear_phone_callback_receipt_proof()
        RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NEW.case_id IS NULL THEN
                NEW.proof_hmac := NULL;
                NEW.digest_key_version := NULL;
            END IF;
            RETURN NEW;
        END;
        $$;
        REVOKE ALL ON FUNCTION public.clear_phone_callback_receipt_proof() FROM PUBLIC;
        CREATE TRIGGER clear_phone_callback_receipt_proof
            BEFORE UPDATE OF case_id ON public.phone_callback_receipts
            FOR EACH ROW EXECUTE FUNCTION public.clear_phone_callback_receipt_proof();
    """)
    role = _role()
    op.execute(f"""
        ALTER TABLE public.phone_callback_receipts ENABLE ROW LEVEL SECURITY;
        CREATE POLICY phone_callback_receipt_read ON public.phone_callback_receipts FOR SELECT TO {role}
            USING (organization_id = public.app_org());
        CREATE POLICY phone_callback_receipt_insert ON public.phone_callback_receipts FOR INSERT TO {role}
            WITH CHECK (organization_id = public.app_org() AND case_id IS NOT NULL);
        REVOKE ALL ON public.phone_callback_receipts FROM PUBLIC;
        REVOKE ALL ON public.phone_callback_receipts FROM {role};
        GRANT SELECT ON public.phone_callback_receipts TO {role};
        GRANT INSERT (organization_id, call_id, case_id, proof_hmac, digest_key_version)
            ON public.phone_callback_receipts TO {role};
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE public.phone_callback_receipts IN ACCESS EXCLUSIVE MODE;
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.phone_callback_receipts) THEN
                RAISE EXCEPTION '0017 downgrade blocked: phone callback receipts exist';
            END IF;
        END;
        $$;
    """)
    op.drop_table("phone_callback_receipts", schema="public")
    op.execute("DROP FUNCTION public.clear_phone_callback_receipt_proof()")
