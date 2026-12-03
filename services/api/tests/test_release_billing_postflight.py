import pytest
from sqlalchemy import text

from scripts.verify_release import billing_checks


def test_billing_postflight_accepts_migrated_head(owner_engine):
    with owner_engine.connect() as conn:
        checks = billing_checks(conn, "0016", True)
        assert len(checks) >= 50
        failures = [name for name, ok, _ in checks if not ok]
        actual_check_expressions = conn.execute(
            text(
                "SELECT conname, pg_get_expr(conbin, conrelid, true) FROM pg_constraint "
                "WHERE conrelid = 'public.billing_quota_periods'::regclass AND contype = 'c'"
            )
        ).all()
        assert not failures, (failures, actual_check_expressions)


@pytest.mark.parametrize(
    ("ddl", "failure"),
    [
        (
            "ALTER TABLE billing_quota_reservations RENAME TO broken_quota_reservations",
            "billing_quota_reservations: required billing table exists",
        ),
        (
            "ALTER TABLE billing_quota_periods DISABLE ROW LEVEL SECURITY",
            "billing_quota_periods: row-level security enabled",
        ),
        (
            "CREATE POLICY broad_policy ON billing_usage_events USING (true)",
            "billing_usage_events: exact tenant read/write policy",
        ),
        ("GRANT DELETE ON billing_usage_events TO voxera_app", "billing_usage_events: runtime DELETE matches contract"),
        (
            "GRANT UPDATE (payload_sha256) ON billing_provider_inbox TO voxera_app",
            "billing_provider_inbox: exact column UPDATE grant",
        ),
        (
            "REVOKE UPDATE (status) ON billing_provider_inbox FROM voxera_app",
            "billing_provider_inbox: exact column UPDATE grant",
        ),
        (
            "ALTER TABLE billing_provider_inbox DROP CONSTRAINT ck_billing_provider_payload_digest, "
            "ADD CONSTRAINT ck_billing_provider_payload_digest CHECK (true)",
            "billing_provider_inbox: validated check expression 1",
        ),
        (
            "ALTER TABLE billing_quota_periods DROP CONSTRAINT ck_billing_quota_within_limit, "
            "ADD CONSTRAINT ck_billing_quota_within_limit CHECK (consumed_units + reserved_units <= limit_units) "
            "NOT VALID",
            "billing_quota_periods: validated check expression 2",
        ),
        (
            "ALTER TABLE billing_quota_reservations DROP CONSTRAINT uq_billing_quota_reservation_identity",
            "billing_quota_reservations: required unique keys",
        ),
    ],
)
def test_billing_postflight_rejects_catalog_drift(owner_engine, ddl, failure):
    with owner_engine.connect() as conn, conn.begin() as transaction:
        conn.execute(text(ddl))
        assert failure in {name for name, ok, _ in billing_checks(conn, "0016", True) if not ok}
        transaction.rollback()


def test_billing_postflight_rejects_unvalidated_tenant_fk(owner_engine):
    with owner_engine.connect() as conn, conn.begin() as transaction:
        name = conn.scalar(
            text(
                "SELECT conname FROM pg_constraint WHERE "
                "conrelid = 'public.billing_quota_reservations'::regclass AND contype = 'f'"
            )
        )
        quoted = conn.dialect.identifier_preparer.quote_identifier(name)
        conn.exec_driver_sql(
            f"ALTER TABLE public.billing_quota_reservations DROP CONSTRAINT {quoted}, "  # noqa: S608
            f"ADD CONSTRAINT {quoted} FOREIGN KEY (organization_id, period_key) "
            "REFERENCES public.billing_quota_periods (organization_id, period_key) ON DELETE CASCADE NOT VALID"
        )
        checks = billing_checks(conn, "0016", True)
        assert ("billing_quota_reservations: composite tenant foreign key", False, "") in checks
        transaction.rollback()


def test_billing_postflight_rejects_unenforced_quota_check_on_pg18(owner_engine):
    with owner_engine.connect() as conn, conn.begin() as transaction:
        if conn.dialect.server_version_info < (18,):
            pytest.skip("NOT ENFORCED constraints require PostgreSQL 18")
        conn.exec_driver_sql(
            "ALTER TABLE public.billing_quota_periods DROP CONSTRAINT ck_billing_quota_within_limit, "
            "ADD CONSTRAINT ck_billing_quota_within_limit "
            "CHECK (consumed_units + reserved_units <= limit_units) NOT ENFORCED"
        )
        checks = billing_checks(conn, "0016", True)
        assert ("billing_quota_periods: validated check expression 2", False, "") in checks
        transaction.rollback()
