"""Read-only release verification for a VOXERA database (a production clone, or production itself).

    python scripts/verify_release.py --env production --expect 0011 \
        --expected-host <approved-direct-host> --expected-database <approved-db> --save baseline.json
    python scripts/verify_release.py --env production --expect 0016 \
        --expected-host <approved-direct-host> --expected-database <approved-db> --baseline baseline.json

It never writes: every connection runs with default_transaction_read_only=on. It prints table
names, counts and pass/fail lines only, never a host, user name, password or row content.

Checks:
  - the database is claimed for --env and its schema revision is --expect;
  - the runtime role is restricted (not superuser, no BYPASSRLS, owns no tables);
  - every tenant table (has organization_id) has row-level security and a policy;
  - connected AS the runtime role with no tenant set, every tenant table returns no rows;
  - Agent Studio's published versions are append-only for the runtime role (from 0008);
  - the design columns and check constraints exist, with no NULL or invalid values (from 0009);
  - the shared rate-limit store exists and the runtime role can only call its function (from 0010);
  - call records exist, call events are append-only for the runtime role, audio is never stored (from 0011);
  - voice policies and phone numbers exist; numbers are read-only for the runtime role (from 0012);
  - outbox tables bind parent and tenant and restrict attempt history to append-only (from 0013);
  - billing catalog, tenant policies and exact runtime grants match migrations 0014–0016;
  - with --baseline: no table in the baseline has fewer rows (nothing was lost or dropped).

Connections come from the same variables as migrate.py: DATABASE_URL_UNPOOLED (owner) and
DATABASE_URL (pooled; the runtime role's password is derived from the owner's). For a local
rehearsal, VERIFY_APP_DATABASE_URL may name the runtime-role connection explicitly.
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, inspect, pool, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.exc import ArgumentError  # noqa: E402

from app import deploy_env  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.platform import APP_ROLE, hosted_overrides, migration_owner_url  # noqa: E402

READ_ONLY = {"options": "-c default_transaction_read_only=on"}
DESIGNS = ("command", "atelier", "flow")
QUOTA_CHECKS = {
    "billing_quota_periods": (
        "limit_units >= 0 AND consumed_units >= 0 AND reserved_units >= 0",
        "consumed_units + reserved_units <= limit_units",
    ),
    "billing_quota_reservations": (
        "units > 0",
        "consumed_units IS NULL OR consumed_units >= 0 AND consumed_units <= units",
    ),
}
DIGEST_CHECK = "payload_sha256 IS NULL OR payload_sha256::text ~ '^[0-9a-f]{64}$'::text"


def _pg_expression_tokens(source: str) -> tuple[str, ...]:
    # pg_get_expr(..., true) omits redundant grouping. Preserve quotes (the digest pattern is data).
    return tuple(re.findall(r"'(?:''|[^'])*'|[a-zA-Z_][a-zA-Z_0-9]*|[0-9]+|::|>=|<=|[^\s]", source))


def _billing_constraint_matches(source: str, expected: str) -> bool:
    if _pg_expression_tokens(source) == _pg_expression_tokens(expected):
        return True
    if expected == QUOTA_CHECKS["billing_quota_periods"][1]:
        return _pg_expression_tokens(source) == _pg_expression_tokens(
            "(consumed_units + reserved_units) <= limit_units"
        )
    # Accept explicit parentheses around just the AND clause, never around an altered OR grouping.
    if expected == QUOTA_CHECKS["billing_quota_reservations"][1]:
        return _pg_expression_tokens(source) == _pg_expression_tokens(
            "consumed_units IS NULL OR (consumed_units >= 0 AND consumed_units <= units)"
        )
    return False


def _engine(url: str):
    return create_engine(url, poolclass=pool.NullPool, connect_args=READ_ONLY)


def _rev_at_least(rev: str | None, want: str) -> bool:
    return rev is not None and rev.isdigit() and int(rev) >= int(want)


def billing_checks(c, rev: str | None, role_exists: bool) -> list[tuple[str, bool, str]]:
    """Verify billing tables, tenant policy, runtime grants and idempotency keys."""
    if not _rev_at_least(rev, "0014"):
        return []
    tables = {
        "billing_subscriptions": {"SELECT", "INSERT", "UPDATE"},
        "billing_usage_events": {"SELECT", "INSERT"},
        "billing_provider_inbox": {"SELECT", "INSERT"},
    }
    if _rev_at_least(rev, "0016"):
        tables.update(
            {
                "billing_quota_periods": {"SELECT", "INSERT", "UPDATE"},
                "billing_quota_reservations": {"SELECT", "INSERT", "UPDATE"},
            }
        )
    unique_keys = {
        "billing_subscriptions": {("organization_id",), ("id", "organization_id")},
        "billing_usage_events": {("organization_id", "provider", "source_event_id")},
        "billing_provider_inbox": {("organization_id", "provider", "provider_event_id")},
        "billing_quota_reservations": {("organization_id", "period_key", "reservation_id")},
    }
    digest_required = _rev_at_least(rev, "0015")
    schema = inspect(c)
    out: list[tuple[str, bool, str]] = []
    for table, allowed in tables.items():
        args = {"table": table, "qualified": f"public.{table}", "role": APP_ROLE}
        rel = c.execute(
            text("SELECT relkind, relrowsecurity, relowner FROM pg_class WHERE oid = to_regclass(:qualified)"), args
        ).one_or_none()
        exists = rel is not None and rel[0] == "r"
        out.append((f"{table}: required billing table exists", exists, ""))
        if not exists:
            continue
        out.append((f"{table}: row-level security enabled", bool(rel[1]), ""))
        policies = c.execute(
            text(
                "SELECT policyname, permissive, roles = ARRAY['public']::name[], cmd, qual, with_check "
                "FROM pg_policies WHERE schemaname = 'public' AND tablename = :table"
            ),
            args,
        ).all()
        conditions = {"organization_id=app_org()", "(organization_id=app_org())"}
        valid = len(policies) == 1 and tuple(policies[0][:4]) == ("tenant_isolation", "PERMISSIVE", True, "ALL")
        valid = valid and all(
            "".join((expr or "").split()).replace("public.app_org", "app_org") in conditions for expr in policies[0][4:]
        )
        out.append((f"{table}: exact tenant read/write policy", valid, ""))
        uniques = {tuple(u["column_names"]) for u in schema.get_unique_constraints(table, schema="public")}
        out.append((f"{table}: required unique keys", unique_keys.get(table, set()) <= uniques, ""))
        if role_exists:
            reaches_owner = c.execute(
                text("SELECT pg_has_role(:role, :owner, 'MEMBER')"), {"role": APP_ROLE, "owner": rel[2]}
            ).scalar_one()
            out.append((f"{table}: runtime role cannot act as table owner", not reaches_owner, ""))
            for priv in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                actual = c.execute(
                    text("SELECT has_table_privilege(:role, :qualified, :priv)"), {**args, "priv": priv}
                ).scalar_one()
                out.append((f"{table}: runtime {priv} matches contract", actual == (priv in allowed), ""))
            if "UPDATE" not in allowed:
                updates = set(
                    c.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_schema = 'public' AND table_name = :table "
                            "AND has_column_privilege(:role, :qualified, column_name, 'UPDATE')"
                        ),
                        args,
                    ).scalars()
                )
                expected = {"status"} if table == "billing_provider_inbox" and digest_required else set()
                out.append((f"{table}: exact column UPDATE grant", updates == expected, ""))
        expected_checks = QUOTA_CHECKS.get(table, ())
        if table == "billing_provider_inbox" and digest_required:
            columns = {col["name"]: col for col in schema.get_columns(table, schema="public")}
            digest = columns.get("payload_sha256", {})
            ok = bool(digest.get("nullable")) and getattr(digest.get("type"), "length", None) == 64
            out.append((f"{table}: optional provider payload digest column", ok, ""))
            expected_checks += (DIGEST_CHECK,)
        if expected_checks:
            actual = (
                c.execute(
                    text(
                        "SELECT pg_get_expr(conbin, conrelid, true) FROM pg_constraint AS constraint_row "
                        "WHERE conrelid = to_regclass(:qualified) AND contype = 'c' AND convalidated "
                        "AND coalesce((to_jsonb(constraint_row)->>'conenforced')::boolean, true)"
                    ),
                    args,
                )
                .scalars()
                .all()
            )
            for index, expected in enumerate(expected_checks, 1):
                ok = any(_billing_constraint_matches(expression, expected) for expression in actual)
                out.append((f"{table}: validated check expression {index}", ok, ""))
        if table == "billing_quota_periods":
            keys = schema.get_pk_constraint(table, schema="public")["constrained_columns"]
            out.append((f"{table}: composite primary key", keys == ["organization_id", "period_key"], ""))
        if table == "billing_quota_reservations":
            key = ["organization_id", "period_key"]
            enforced = set(
                c.execute(
                    text(
                        "SELECT conname FROM pg_constraint AS constraint_row "
                        "WHERE conrelid = to_regclass(:qualified) AND contype = 'f' AND convalidated "
                        "AND coalesce((to_jsonb(constraint_row)->>'conenforced')::boolean, true)"
                    ),
                    args,
                ).scalars()
            )
            ok = any(
                fk["name"] in enforced
                and fk["constrained_columns"] == key
                and fk["referred_table"] == "billing_quota_periods"
                and fk["referred_columns"] == key
                and fk["referred_schema"] in (None, "public")
                and fk.get("options", {}).get("ondelete") == "CASCADE"
                for fk in schema.get_foreign_keys(table, schema="public")
            )
            out.append((f"{table}: composite tenant foreign key", ok, ""))
    return out


def owner_checks(c, env: str, expect: str) -> tuple[list[tuple[str, bool, str]], dict[str, int], list[str]]:
    out: list[tuple[str, bool, str]] = []
    have = deploy_env.claimed(c)
    out.append(("database claimed for the expected environment", have == env, f"claimed for {have}"))
    rev = c.execute(text("SELECT version_num FROM alembic_version")).scalar()
    out.append(("schema revision", rev == expect, f"at {rev}, expected {expect}"))

    role = c.execute(
        text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = :r"), {"r": APP_ROLE}
    ).one_or_none()
    out.append(("runtime role exists", role is not None, ""))
    if role is not None:
        out.append(("runtime role is not a superuser", not role.rolsuper, ""))
        out.append(("runtime role cannot bypass row-level security", not role.rolbypassrls, ""))
        owned = c.execute(
            text("SELECT count(*) FROM pg_tables WHERE schemaname = 'public' AND tableowner = :r"), {"r": APP_ROLE}
        ).scalar()
        out.append(("runtime role owns no tables (policies always apply to it)", owned == 0, f"owns {owned}"))
        elevated = c.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE (rolsuper OR rolbypassrls) "
                "AND pg_has_role(:r, oid, 'MEMBER'))"
            ),
            {"r": APP_ROLE},
        ).scalar_one()
        out.append(("runtime role cannot act as a superuser or bypass-RLS role", not elevated, ""))

    tenant = [
        r[0]
        for r in c.execute(
            text(
                "SELECT table_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND column_name = 'organization_id' ORDER BY table_name"
            )
        )
    ]
    for t in tenant:
        rls, policies = c.execute(
            text(
                "SELECT c.relrowsecurity, (SELECT count(*) FROM pg_policies p WHERE p.schemaname = 'public' "
                "AND p.tablename = c.relname) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relname = :t"
            ),
            {"t": t},
        ).one()
        out.append((f"row-level security on {t}", bool(rls) and policies > 0, f"rls={rls}, policies={policies}"))

    if _rev_at_least(rev, "0008"):
        for t in ("agent_flows", "agent_flow_versions", "flow_sessions", "flow_tests"):
            exists = c.execute(text("SELECT to_regclass(:t) IS NOT NULL"), {"t": f"public.{t}"}).scalar()
            out.append((f"0008 table {t} exists", bool(exists), ""))
        if role is not None:
            for priv in ("UPDATE", "DELETE"):
                ok = not c.execute(
                    text("SELECT has_table_privilege(:r, 'public.agent_flow_versions', :p)"), {"r": APP_ROLE, "p": priv}
                ).scalar()
                out.append((f"published flow versions: runtime role has no {priv}", ok, ""))

    if _rev_at_least(rev, "0009"):
        for table, nullable in (("workspace_settings", False), ("memberships", True)):
            col = c.execute(
                text(
                    "SELECT is_nullable, column_default FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = :t AND column_name = 'ui_design'"
                ),
                {"t": table},
            ).one_or_none()
            out.append((f"0009 column {table}.ui_design exists", col is not None, ""))
            if col is not None:
                out.append((f"{table}.ui_design nullability", (col.is_nullable == "YES") == nullable, col.is_nullable))
            valid = ", ".join(f"'{d}'" for d in DESIGNS)
            bad = c.execute(
                text(f"SELECT count(*) FROM {table} WHERE ui_design IS NOT NULL AND ui_design NOT IN ({valid})")  # noqa: S608 (fixed names)
            ).scalar()
            out.append((f"{table}.ui_design has no invalid values", bad == 0, f"{bad} invalid"))
        nulls = c.execute(text("SELECT count(*) FROM workspace_settings WHERE ui_design IS NULL")).scalar()
        out.append(("every workspace has a default design", nulls == 0, f"{nulls} without"))
        for name in ("ck_settings_ui_design", "ck_membership_ui_design"):
            n = c.execute(text("SELECT count(*) FROM pg_constraint WHERE conname = :n"), {"n": name}).scalar()
            out.append((f"check constraint {name}", n == 1, ""))

    if _rev_at_least(rev, "0010"):
        exists = c.execute(text("SELECT to_regclass('public.rate_limit_hits') IS NOT NULL")).scalar()
        out.append(("0010 table rate_limit_hits exists", bool(exists), ""))
        definer = c.execute(
            text(
                "SELECT prosecdef FROM pg_proc "
                "WHERE proname = 'rate_limit_hit' AND pronamespace = 'public'::regnamespace"
            )
        ).scalar()
        out.append(("0010 function rate_limit_hit is security definer", definer is True, f"{definer}"))
        if role is not None and exists and definer is not None:
            can_call = c.execute(
                text("SELECT has_function_privilege(:r, 'public.rate_limit_hit(text, integer)', 'EXECUTE')"),
                {"r": APP_ROLE},
            ).scalar()
            out.append(("runtime role may call rate_limit_hit", bool(can_call), ""))
            for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                ok = not c.execute(
                    text("SELECT has_table_privilege(:r, 'public.rate_limit_hits', :p)"), {"r": APP_ROLE, "p": priv}
                ).scalar()
                out.append((f"rate_limit_hits: runtime role has no {priv}", ok, ""))

    if _rev_at_least(rev, "0011"):
        for t in ("calls", "call_events"):
            exists = c.execute(text("SELECT to_regclass(:t) IS NOT NULL"), {"t": f"public.{t}"}).scalar()
            out.append((f"0011 table {t} exists", bool(exists), ""))
        n = c.execute(text("SELECT count(*) FROM pg_constraint WHERE conname = 'ck_call_no_audio'")).scalar()
        out.append(("check constraint ck_call_no_audio", n == 1, ""))
        if role is not None:
            for priv in ("UPDATE", "DELETE"):
                ok = not c.execute(
                    text("SELECT has_table_privilege(:r, 'public.call_events', :p)"), {"r": APP_ROLE, "p": priv}
                ).scalar()
                out.append((f"call events: runtime role has no {priv}", ok, ""))

    if _rev_at_least(rev, "0012"):
        for t in ("voice_policies", "phone_numbers"):
            exists = c.execute(text("SELECT to_regclass(:t) IS NOT NULL"), {"t": f"public.{t}"}).scalar()
            out.append((f"0012 table {t} exists", bool(exists), ""))
        n = c.execute(text("SELECT count(*) FROM pg_constraint WHERE conname = 'uq_phone_number_e164'")).scalar()
        out.append(("unique constraint uq_phone_number_e164", n == 1, ""))
        if role is not None:
            for priv in ("INSERT", "UPDATE", "DELETE"):
                ok = not c.execute(
                    text("SELECT has_table_privilege(:r, 'public.phone_numbers', :p)"), {"r": APP_ROLE, "p": priv}
                ).scalar()
                out.append((f"phone numbers: runtime role has no {priv}", ok, ""))

    if _rev_at_least(rev, "0013"):
        schema = inspect(c)
        for table, parent, parent_id, foreign_id, allowed in (
            ("staff_notification_outbox", "caller_messages", "id", "case_id", {"SELECT", "INSERT", "UPDATE"}),
            ("staff_notification_attempts", "staff_notification_outbox", "id", "notification_id", {"SELECT", "INSERT"}),
        ):
            exists = schema.has_table(table, schema="public")
            out.append((f"0013 table {table} exists", exists, ""))
            if not exists:
                continue
            scoped = any(
                fk["constrained_columns"] == [foreign_id, "organization_id"]
                and fk["referred_table"] == parent
                and fk["referred_columns"] == [parent_id, "organization_id"]
                and fk["referred_schema"] in (None, "public")
                for fk in schema.get_foreign_keys(table, schema="public")
            )
            out.append((f"{table}: foreign key binds parent and tenant", scoped, ""))
            if role is not None:
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                    granted = c.execute(
                        text("SELECT has_table_privilege(:r, :t, :p)"),
                        {"r": APP_ROLE, "t": f"public.{table}", "p": privilege},
                    ).scalar()
                    required = privilege in allowed
                    out.append(
                        (
                            f"{table}: runtime {privilege} {'required' if required else 'denied'}",
                            granted == required,
                            "",
                        )
                    )
        if schema.has_table("staff_notification_outbox", schema="public"):
            unique = schema.get_unique_constraints("staff_notification_outbox", schema="public")
            out.append(
                (
                    "staff_notification_outbox: unique case and channel",
                    any(set(u["column_names"]) == {"case_id", "channel"} for u in unique),
                    "",
                )
            )

    out.extend(billing_checks(c, rev, role is not None))

    counts = {
        t: c.execute(text(f'SELECT count(*) FROM "{t}"')).scalar()  # noqa: S608 (names from the catalog)
        for (t,) in c.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"))
    }
    return out, counts, tenant


def _allow_production_url(url) -> bool:
    if url.drivername != "postgresql+psycopg" or not url.username or not url.password:
        return False
    options = url.query
    if options.keys() - {"sslmode", "channel_binding", "connect_timeout", "sslrootcert"}:
        return False
    tls = options.get("sslmode")
    timeout = options.get("connect_timeout", "10")
    return (
        tls in ("require", "verify-full")
        and options.get("channel_binding", "prefer") in ("require", "prefer")
        and isinstance(timeout, str)
        and timeout.isascii()
        and timeout.isdecimal()
        and len(timeout) <= 2
        and 1 <= int(timeout) <= 60
        and ("sslrootcert" not in options or (tls == "verify-full" and options["sslrootcert"] == "system"))
    )


def same_release_target(
    owner_url: str, app_url: str, *, env: str, expected_host: str | None, expected_database: str | None
) -> bool:
    """Bind the two roles to one endpoint, and production to a separately supplied identity."""
    try:
        owner, runtime = make_url(owner_url), make_url(app_url)
        for url in (owner, runtime):
            if not url.drivername.startswith("postgresql") or not url.host or not url.database:
                return False
            # libpq options that can replace the authority or source connection details.
            if {"host", "hostaddr", "port", "dbname", "service", "servicefile", "options"} & url.query.keys():
                return False
        owner_host, runtime_host = owner.host.lower(), runtime.host.lower()
        label, dot, suffix = runtime_host.partition(".")
        if dot and suffix.endswith(".neon.tech") and label.startswith("ep-") and label.endswith("-pooler"):
            runtime_host = f"{label.removesuffix('-pooler')}.{suffix}"
        same = (owner_host, owner.port or 5432, owner.database) == (
            runtime_host,
            runtime.port or 5432,
            runtime.database,
        )
        owner_pooled = owner_host.partition(".")[0].endswith("-pooler")
        if env == "production":
            return bool(
                same
                and _allow_production_url(owner)
                and _allow_production_url(runtime)
                and owner.username != APP_ROLE
                and runtime.username == APP_ROLE
                and not owner_pooled
                and expected_host
                and expected_database
                and owner_host == expected_host.lower()
                and owner.database == expected_database
                and (owner.port or 5432) == 5432
            )
        if expected_host and owner_host != expected_host.lower():
            return False
        if expected_database and owner.database != expected_database:
            return False
        return same
    except (ArgumentError, TypeError, ValueError):
        return False


def _server_confirms_target(connection, url: str) -> bool:
    expected = make_url(url)
    actual = connection.execute(
        text("SELECT current_user, current_database(), current_setting('transaction_read_only')")
    ).one()
    return tuple(actual) == (expected.username, expected.database, "on")


def runtime_checks(app_url: str, tenant: list[str]) -> list[tuple[str, bool, str]]:
    out: list[tuple[str, bool, str]] = []
    with _engine(app_url).connect() as c:
        if not _server_confirms_target(c, app_url):
            return [("runtime database, user and read-only mode match", False, "")]
        me = c.execute(text("SELECT current_user")).scalar()
        out.append(("runtime connection uses the runtime role", me == APP_ROLE, ""))
        usg = c.execute(text("SELECT has_schema_privilege(current_user, 'public', 'USAGE')")).scalar_one()
        out.append(("runtime role can access the public schema", bool(usg), ""))
        for t in tenant:
            try:
                n = c.execute(text(f'SELECT count(*) FROM "{t}"')).scalar()  # noqa: S608
                out.append((f"no tenant set: {t} returns no rows to the runtime role", n == 0, f"{n} visible"))
            except Exception as e:  # noqa: BLE001 — unknown failures must fail verification
                c.rollback()
                # Only PostgreSQL insufficient_privilege proves access was denied.
                # Missing tables, query cancellation, connection errors and programming
                # faults provide no evidence of isolation and must never pass.
                denied = getattr(getattr(e, "orig", None), "sqlstate", None) == "42501"
                name = f"no tenant set: {t} access denied" if denied else f"runtime query failed for {t}"
                optional_denial = denied and not t.startswith("billing_")
                out.append((name, optional_denial, type(e).__name__))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--env", required=True, choices=deploy_env.ENVIRONMENTS)
    ap.add_argument("--expect", required=True, help="the schema revision the database must be at")
    ap.add_argument("--expected-host", help="independently verified direct PostgreSQL host; required in production")
    ap.add_argument("--expected-database", help="independently verified PostgreSQL database; required in production")
    ap.add_argument("--save", help="write table row counts to this file (the baseline)")
    ap.add_argument("--baseline", help="compare table row counts with a saved baseline")
    a = ap.parse_args(argv)

    try:
        owner_url = migration_owner_url()
        if a.env == "production":
            unsafe_pg = {
                "PGHOST",
                "PGHOSTADDR",
                "PGPORT",
                "PGDATABASE",
                "PGUSER",
                "PGSERVICE",
                "PGSERVICEFILE",
                "PGOPTIONS",
                "PGSSLMODE",
                "PGSSLROOTCERT",
                "PGCHANNELBINDING",
            }
            if unsafe_pg & os.environ.keys() or os.environ.get("VERIFY_APP_DATABASE_URL") is not None:
                print("FAIL  production forbids alternate runtime or libpq connection overrides")
                return 2
            settings = get_settings()
            if settings.env != "production":
                print("FAIL  the effective application configuration is not production")
                return 2
            app_url = settings.database_url
        else:
            app_url = os.environ.get("VERIFY_APP_DATABASE_URL") or hosted_overrides().get("database_url")
    except (ArgumentError, ValueError, RuntimeError):
        print("FAIL  database configuration could not be resolved safely")
        return 2
    if not owner_url:
        print("no database connection (DATABASE_URL_UNPOOLED / DATABASE_URL) in the environment")
        return 2
    if not app_url or not same_release_target(
        owner_url, app_url, env=a.env, expected_host=a.expected_host, expected_database=a.expected_database
    ):
        print("FAIL  owner and runtime connections must match the independently verified release target")
        return 2
    with _engine(owner_url).connect() as c:
        if not _server_confirms_target(c, owner_url):
            print("FAIL  owner database, user and read-only mode must match the release target")
            return 2
        results, counts, tenant = owner_checks(c, a.env, a.expect)
    results += runtime_checks(app_url, tenant)

    if a.baseline:
        base = json.loads(Path(a.baseline).read_text())
        for t, n in sorted(base.items()):
            # Live traffic keeps adding rows during a release, so the rule is: nothing was lost.
            results.append((f"no rows lost in {t}", counts.get(t, -1) >= n, f"{n} -> {counts.get(t)}"))

    failed = [r for r in results if not r[1]]
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name}{'  (' + detail + ')' if detail and not ok else ''}")
    print("row counts: " + ", ".join(f"{t}={n}" for t, n in counts.items() if n))
    if a.save:
        Path(a.save).write_text(json.dumps(counts, indent=1, sort_keys=True))
        print(f"baseline written to {a.save}")
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
