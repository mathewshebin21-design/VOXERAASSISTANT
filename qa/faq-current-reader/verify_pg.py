"""Execute only against the positively identified disposable GitHub sidecar."""

import os
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import psycopg
from app.voice import phone_faq as faq
from app.voice import phone_faq_publication as pub
from current_reader import read_fixture_turn
from psycopg import sql
from psycopg.errors import InsufficientPrivilege, ObjectNotInPrerequisiteState
from psycopg.types.json import Jsonb

if os.environ.get("FIXTURE_SCOPE") != "disposable-faq-current-reader":
    raise SystemExit("Fixture scope missing; no connection opened")

PORT = int(os.environ["SIDECAR_PORT"])
MAJOR = int(os.environ["EXPECTED_MAJOR"])
DB = "voxera_faq_reader_fixture"
ONE, TWO, OWNER, REVIEWER = (UUID(int=i) for i in range(7101, 7105))
FP = bytes.fromhex("b1" * 32)
OTHER = bytes.fromhex("e7" * 32)


def connect(name, password):
    conn = psycopg.connect(host="127.0.0.1", port=PORT, dbname=DB, user=name, password=password, connect_timeout=5)
    assert conn.execute(
        "SELECT current_database(),session_user,current_setting('server_version_num')::int/10000"
    ).fetchone() == (DB, name, MAJOR)
    conn.commit()
    return conn


def schema(admin):
    admin.execute("SET ROLE faq_fixture_owner")
    assert admin.execute("SELECT to_regclass('public.organizations'),current_user").fetchone() == (
        None,
        "faq_fixture_owner",
    )
    admin.execute("CREATE TABLE public.organizations(id uuid PRIMARY KEY)")
    admin.execute(Path("qa/faq-ledger/ledger.sql").read_text())
    admin.execute("CREATE TABLE public.fixture_reader_identity(role_name name PRIMARY KEY, tenant uuid NOT NULL)")
    admin.execute(
        "INSERT INTO public.fixture_reader_identity VALUES ('faq_reader_one',%s), ('faq_reader_two',%s)", (ONE, TWO)
    )
    admin.execute("""
        CREATE VIEW public.fixture_current_faq WITH (security_barrier=true) AS
        SELECT h.organization_id AS head_org, h.latest_version, h.source_epoch AS head_epoch,
               h.source_fingerprint AS head_fingerprint,h.reviewed_digest AS head_digest,
               r.organization_id AS revision_org,r.version,r.status,r.source_epoch,
               r.source_fingerprint,r.actor_id,r.reviewed_at,r.expires_at,r.reviewed_digest,r.facts
        FROM public.faq_publication_heads h
        JOIN public.fixture_reader_identity i ON i.role_name=session_user AND h.organization_id=i.tenant
        LEFT JOIN public.faq_publication_revisions r
          ON r.organization_id=h.organization_id AND r.version=h.latest_version
    """)
    admin.execute("REVOKE ALL ON public.fixture_reader_identity,public.fixture_current_faq FROM PUBLIC,voxera_app")
    admin.execute("GRANT USAGE ON SCHEMA public TO faq_reader_one,faq_reader_two")
    admin.execute("GRANT SELECT ON public.fixture_current_faq TO faq_reader_one,faq_reader_two")
    for org in (ONE, TWO):
        admin.execute("INSERT INTO public.organizations VALUES (%s)", (org,))
        admin.execute(
            "INSERT INTO public.faq_publication_heads "
            "(organization_id,source_epoch,source_fingerprint) VALUES (%s,1,%s)",
            (org, FP),
        )
    admin.commit()


def seed_reviewed(admin, *, org, version, epoch, fingerprint, label, expires_in, corrupt=False):
    payload = {
        "kind": "voxera.phone-faq.reviewed-content",
        "schema_version": 1,
        "timezone": "Europe/London",
        "address": None,
        "phone": None,
        "regular_hours": [],
        "services": [{"label": label, "price": None}],
    }
    current = admin.execute("SELECT clock_timestamp()").fetchone()[0]
    reviewed = current - timedelta(minutes=2)
    digest = bytes.fromhex(
        pub.reviewed_content_digest(
            faq.PublishedFacts(
                "Europe/London",
                services=(faq.PublishedService(label),),
            )
        )
    )
    if corrupt:
        payload["services"][0]["label"] = "Not the reviewed phrase"
    admin.execute(
        """
        INSERT INTO public.faq_publication_revisions
        (organization_id,version,status,source_epoch,source_fingerprint,actor_id,proposer_id,
         reviewed_at,expires_at,reviewed_digest,facts)
        VALUES (%s,%s,'published',%s,%s,%s,%s,%s,%s,%s,%s)
    """,
        (org, version, epoch, fingerprint, REVIEWER, OWNER, reviewed, current + expires_in, digest, Jsonb(payload)),
    )
    admin.execute(
        """
        UPDATE public.faq_publication_heads
          SET latest_version=%s,source_epoch=%s,source_fingerprint=%s,reviewed_digest=%s
        WHERE organization_id=%s
    """,
        (version, epoch, fingerprint, digest, org),
    )
    admin.commit()


def read(conn, tenant):
    result = read_fixture_turn(conn, trusted_tenant=tenant, utterance="services")
    conn.commit()
    return result


def denied(conn, sql):
    try:
        with conn.transaction():
            conn.execute(sql)
        raise AssertionError("reader fixture role has excess privilege")
    except InsufficientPrivilege:
        pass


def main():
    with connect("postgres", "postgres-ci-only") as admin:
        schema(admin)
        seed_reviewed(
            admin, org=ONE, version=1, epoch=1, fingerprint=FP, label="Clinic One", expires_in=timedelta(minutes=1)
        )
        seed_reviewed(
            admin, org=TWO, version=1, epoch=1, fingerprint=FP, label="Clinic Two", expires_in=timedelta(minutes=1)
        )
        with (
            connect("faq_reader_one", "reader-one-fixture-only") as a,
            connect("faq_reader_two", "reader-two-fixture-only") as b,
        ):
            for conn in (a, b):
                rights = conn.execute(
                    "SELECT rolsuper,rolbypassrls,rolcreaterole,rolcreatedb FROM pg_roles WHERE rolname=session_user"
                ).fetchone()
                assert rights == (False, False, False, False)
                assert conn.execute("SELECT count(*) FROM public.fixture_current_faq").fetchone() == (1,)
                for t in (
                    "faq_publication_heads",
                    "faq_publication_revisions",
                    "faq_publication_command_receipts",
                    "fixture_reader_identity",
                ):
                    denied(conn, sql.SQL("SELECT 1 FROM public.{}").format(sql.Identifier(t)))
                assert conn.execute(
                    "SELECT has_table_privilege(session_user, 'public.fixture_current_faq', 'DELETE')"
                ).fetchone() == (False,)
                # PostgreSQL may reject this non-updatable view before its grant check.
                with suppress(ObjectNotInPrerequisiteState):
                    denied(conn, "DELETE FROM public.fixture_current_faq")
                conn.commit()
            assert read(a, ONE) == "The published services include Clinic One."
            assert read(b, TWO) == "The published services include Clinic Two."
            assert read(a, TWO) == read(b, ONE) == faq.UNKNOWN
            denied(a, "SET ROLE faq_reader_two")
            a.execute("SELECT set_config('app.org_id',%s,false)", (str(TWO),))
            a.commit()
            assert read(a, TWO) == faq.UNKNOWN
            assert read(a, ONE) == "The published services include Clinic One."
            # Source epoch ABA cannot resurrect old data even with the original hash.
            for epoch, fp in ((2, OTHER), (3, FP)):
                admin.execute(
                    """
                    UPDATE public.faq_publication_heads SET source_epoch=%s,source_fingerprint=%s
                     WHERE organization_id=%s
                """,
                    (epoch, fp, ONE),
                )
                admin.commit()
                assert read(a, ONE) == faq.UNKNOWN
            seed_reviewed(
                admin,
                org=ONE,
                version=2,
                epoch=3,
                fingerprint=FP,
                label="Fresh Clinic",
                expires_in=timedelta(minutes=1),
            )
            assert read(a, ONE) == "The published services include Fresh Clinic."
            admin.execute(
                """
                INSERT INTO public.faq_publication_revisions
                (organization_id,version,status,source_epoch,source_fingerprint,actor_id,target_version)
                VALUES (%s,3,'revoked',3,%s,%s,2)
            """,
                (ONE, FP, OWNER),
            )
            admin.execute(
                "UPDATE public.faq_publication_heads SET latest_version=3,reviewed_digest=NULL "
                "WHERE organization_id=%s",
                (ONE,),
            )
            admin.commit()
            assert read(a, ONE) == faq.UNKNOWN
            seed_reviewed(
                admin,
                org=ONE,
                version=4,
                epoch=3,
                fingerprint=FP,
                label="Expired Clinic",
                expires_in=timedelta(seconds=-1),
            )
            assert read(a, ONE) == faq.UNKNOWN
            seed_reviewed(
                admin,
                org=ONE,
                version=5,
                epoch=3,
                fingerprint=FP,
                label="Reviewed Clinic",
                expires_in=timedelta(minutes=1),
                corrupt=True,
            )
            assert read(a, ONE) == faq.UNKNOWN
            assert read(b, TWO) == "The published services include Clinic Two."
        admin.execute("SET ROLE voxera_app")
        denied(admin, "SELECT 1 FROM public.fixture_current_faq")
        admin.execute("SET ROLE faq_fixture_owner")
        admin.execute("DELETE FROM public.organizations")
        for table in ("faq_publication_heads", "faq_publication_revisions", "faq_publication_command_receipts"):
            assert admin.execute(
                sql.SQL("SELECT count(*) FROM public.{}").format(sql.Identifier(table))
            ).fetchone() == (0,)
    print(f"PASS: PostgreSQL {MAJOR} scoped current FAQ, stale/revoked/expired/tampered deny, exact renderer, cleanup.")


if __name__ == "__main__":
    main()
