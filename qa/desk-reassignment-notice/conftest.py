"""Fail closed before the reused API fixtures can migrate or truncate."""

import os
from pathlib import Path

import psycopg
import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg import Error

pytest_plugins = ("tests.conftest",)
_CI_REF = "refs/heads/codex/voxera-ci-only-db-20261203"
_ROLES = {"voxera_owner": "owner-dev-only", "voxera_app": "app-dev-only"}  # Disposable CI fixture values only.
_ENV_ROLES = {"VOXERA_MIGRATION_DATABASE_URL": "voxera_owner", "VOXERA_DATABASE_URL": "voxera_app"}


def _stop():
    pytest.exit("Desk reassignment notice boundary acceptance requires a fresh isolated schema-0016 CI sidecar.", returncode=2)


def pytest_sessionstart(session):
    # No connection on static collection, even if CI variables happen to exist.
    if session.config.option.collectonly:
        return
    major = os.environ.get("PG_MAJOR")
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("GITHUB_EVENT_NAME") != "push"
        or os.environ.get("GITHUB_REF") != _CI_REF
        or os.environ.get("VOXERA_DESK_NOTICE_SIDECAR") != "fresh-0016"
        or os.environ.get("VOXERA_ENV") != "test"
        or major not in {"16", "18"}
        or any(
            name in os.environ
            for name in ("DATABASE_URL", "DIRECT_URL", "NEON_DATABASE_URL", "DATABASE_URL_UNPOOLED", "PGOPTIONS")
        )
    ):
        _stop()
    for name, role in _ENV_ROLES.items():
        matched_dsn = f"postgresql+psycopg://{role}:{_ROLES[role]}@127.0.0.1:5432/voxera_test"
        if os.environ.get(name) != matched_dsn:
            _stop()
    if not Path("alembic.ini").is_file() or ScriptDirectory.from_config(Config("alembic.ini")).get_heads() != ["0016"]:
        _stop()

    for role, password in _ROLES.items():
        # Positive read-only check on both exact identities *before* any
        # pytest fixture can migrate. These are not user/customer credentials.
        try:
            with psycopg.connect(
                host="127.0.0.1",
                port=5432,
                dbname="voxera_test",
                user=role,
                password=password,
                connect_timeout=4,
                autocommit=True,
            ) as conn:
                row = conn.execute(
                    """
                    SELECT current_database(), session_user, current_user,
                        current_setting('server_version_num')::int / 10000,
                        r.rolsuper, r.rolbypassrls,
                        pg_has_role(r.oid, d.datdba, 'MEMBER'),
                        NOT EXISTS (
                            SELECT 1 FROM pg_catalog.pg_class c
                            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                            WHERE n.nspname = 'public' AND c.relkind IN ('r','p','v','m','f')
                        )
                    FROM pg_catalog.pg_roles r
                    JOIN pg_catalog.pg_database d ON d.datname = current_database()
                    WHERE r.rolname = current_user
                    """
                ).fetchone()
        except Error:
            _stop()
        if row != ("voxera_test", role, role, int(major), False, False, role == "voxera_owner", True):
            _stop()
