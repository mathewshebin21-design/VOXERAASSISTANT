"""Compose the pure FAQ decision with a disposable owner-only ledger fixture.

Not an application authorizer, key issuer, SQL migration, route or runtime
adapter. The proposal/bindings are exact server-owned fictional inputs. No
request body or outside service participates. Run only from the guarded CI job.
"""

import os
from dataclasses import replace
from datetime import timedelta
from uuid import UUID

import psycopg
from app.voice import phone_faq as faq
from app.voice import phone_faq_curated as curated
from app.voice import phone_faq_publication as publication
from app.voice import phone_faq_review as review
from app.voice import phone_faq_reviewer_grant as grants
from current_reader import decode_v1, read_fixture_turn
from psycopg.types.json import Jsonb

ORG, PROPOSER, REVIEWER, PREVIEW, OP, PM, PS, RM, RG, RS = (UUID(int=n) for n in range(9001, 9011))
FACTS = faq.PublishedFacts(timezone="Europe/London", phone="+440000000001")
OTHER_FACTS = replace(FACTS, phone="+440000000002")
PROPOSER_BINDING = curated.ProposerBinding(ORG, PROPOSER, PM, 1, PS, 1)
REVIEWER_BINDING = grants.ReviewerBinding(ORG, REVIEWER, RM, 1, RG, 1, RS, 1)


class FixtureFault(Exception):
    pass


def check(condition, label):
    if not condition:
        raise AssertionError(label)


def stamp(conn):
    return conn.execute("SELECT clock_timestamp()").fetchone()[0]


def encode(facts):
    assert facts is not None
    payload = publication.canonical_review_payload(facts)
    assert payload is not None
    return Jsonb(payload)


def setup(conn):
    with conn.transaction():
        conn.execute("""
            CREATE TABLE public.faq_fixture_composed_state (
                organization_id uuid PRIMARY KEY REFERENCES public.organizations ON DELETE CASCADE,
                source_epoch bigint NOT NULL CHECK (source_epoch > 0),
                facts jsonb,
                preview_id uuid NOT NULL,
                preview_revision bigint NOT NULL CHECK (preview_revision > 0),
                preview_digest text NOT NULL CHECK (length(preview_digest) = 64),
                consumed boolean NOT NULL DEFAULT false,
                proposer_active boolean NOT NULL DEFAULT true,
                reviewer_active boolean NOT NULL DEFAULT true,
                grant_active boolean NOT NULL DEFAULT true,
                grant_generation bigint NOT NULL DEFAULT 1 CHECK (grant_generation > 0)
            )""")
        conn.execute("INSERT INTO public.organizations VALUES (%s)", (ORG,))
        now = stamp(conn)
        draft = curated.replace_source(curated.CuratedDraft(ORG), organization_id=ORG, expected_epoch=0, facts=FACTS)
        pinned = curated.pin_preview(
            draft,
            organization_id=ORG,
            expected_epoch=1,
            expected_preview_revision=0,
            proposal_id=PREVIEW,
            proposer_binding=PROPOSER_BINDING,
            latest_version=0,
            created_at=now,
            decision_deadline=now + timedelta(minutes=5),
            expires_at=now + timedelta(hours=1),
        )
        check(pinned is not None and pinned.active is not None, "seed preview missing")
        pin = pinned.active
        conn.execute(
            """
            INSERT INTO public.faq_fixture_composed_state
                (organization_id, source_epoch, facts, preview_id, preview_revision, preview_digest)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (ORG, pin.source_epoch, encode(FACTS), pin.proposal_id, pin.proposal_revision, pin.content_digest),
        )
        conn.execute(
            """
            INSERT INTO public.faq_publication_heads (organization_id, source_epoch, source_fingerprint)
            VALUES (%s, %s, %s)
            """,
            (ORG, pin.source_epoch, bytes.fromhex(pin.source_fingerprint)),
        )
    return pinned


def apply(conn, pinned, decision, *, fault=None):
    pin = pinned.active
    with conn.transaction():
        # Single stable tenant fence; fixture source mutations use it too.
        head = conn.execute(
            """
            SELECT latest_version, source_epoch, source_fingerprint, reviewed_digest
              FROM public.faq_publication_heads WHERE organization_id = %s FOR UPDATE
            """,
            (ORG,),
        ).fetchone()
        row = conn.execute(
            """
            SELECT source_epoch, facts, preview_id, preview_revision, preview_digest,
                   consumed, proposer_active, reviewer_active, grant_active, grant_generation
            FROM public.faq_fixture_composed_state WHERE organization_id = %s FOR UPDATE
            """,
            (ORG,),
        ).fetchone()
        check(head is not None and row is not None, "fixture fence missing")
        prior, head_epoch, head_fingerprint, head_digest = head
        (
            epoch,
            payload,
            preview,
            revision,
            digest,
            consumed,
            proposer_active,
            reviewer_active,
            grant_active,
            grant_gen,
        ) = row
        if (
            consumed
            or payload is None
            or (preview, revision, digest) != (pin.proposal_id, pin.proposal_revision, pin.content_digest)
        ):
            return None
        facts = decode_v1(payload)
        source = curated.source_fingerprint(facts)
        if source is None or (head_epoch, head_fingerprint) != (epoch, bytes.fromhex(source)):
            return None
        current_state = replace(pinned, source_epoch=epoch, preview_revision=revision, facts=facts)
        result = curated.prepare_and_consume_preview(
            current_state,
            organization_id=ORG,
            proposal_id=preview,
            revision=revision,
            digest=digest,
            latest_version=prior if prior is not None else 0,
            proposer=review.ScopedActor(ORG, PROPOSER, proposer_active, True, False),
            current_proposer_binding=PROPOSER_BINDING,
            approver=review.ScopedActor(ORG, REVIEWER, reviewer_active, False, True),
            current_reviewer=grants.CurrentReviewer(
                replace(REVIEWER_BINDING, grant_generation=grant_gen),
                True,
                reviewer_active,
                True,
                grant_active,
            ),
            reviewer_decision=decision,
            now=stamp(conn),
        )
        if result is None:
            return None
        consumed_state, prepared = result
        check(consumed_state.active is None and consumed_state.pinned_proposer is None, "not a consumption")
        candidate = prepared.candidate
        fingerprint = bytes.fromhex(candidate.source_fingerprint)
        reviewed_digest = bytes.fromhex(candidate.reviewed_content_digest)
        conn.execute(
            """
            INSERT INTO public.faq_publication_revisions
            (organization_id, version, status, source_epoch, source_fingerprint,
             actor_id, proposer_id, reviewed_at, expires_at, reviewed_digest, facts)
            VALUES (%s, %s, 'published', %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                ORG,
                candidate.version,
                candidate.source_epoch,
                fingerprint,
                candidate.reviewed_by,
                pin.proposer_id,
                candidate.reviewed_at,
                candidate.expires_at,
                reviewed_digest,
                encode(candidate.facts),
            ),
        )
        if fault == "append":
            raise FixtureFault(fault)
        moved = conn.execute(
            """
            UPDATE public.faq_publication_heads
               SET latest_version = %s, reviewed_digest = %s
             WHERE organization_id = %s AND latest_version IS NOT DISTINCT FROM %s
               AND source_epoch = %s AND source_fingerprint = %s AND reviewed_digest IS NOT DISTINCT FROM %s
            """,
            (candidate.version, reviewed_digest, ORG, prior, epoch, fingerprint, head_digest),
        )
        check(moved.rowcount == 1, "head CAS missed")
        used = conn.execute(
            """
            UPDATE public.faq_fixture_composed_state SET consumed = true
             WHERE organization_id = %s AND consumed = false AND preview_id = %s AND preview_revision = %s
               AND preview_digest = %s AND source_epoch = %s
            """,
            (ORG, preview, revision, digest, epoch),
        )
        check(used.rowcount == 1, "proposal CAS missed")
        if fault == "consume":
            raise FixtureFault(fault)
        # Synthetic marker solely exercises receipt atomicity, not keyed idempotency.
        conn.execute(
            """
            INSERT INTO public.faq_publication_command_receipts
                (organization_id, operation_id, result_version, request_hmac, key_version)
            VALUES (%s, %s, %s, %s, 1)
            """,
            (ORG, OP, candidate.version, bytes(32)),
        )
        conn.execute(
            """
            INSERT INTO public.faq_fixture_composed_audit (organization_id, operation_id, version, action, details)
            VALUES (%s, %s, %s, 'fixture_publish', %s)
            """,
            (ORG, OP, candidate.version, Jsonb({"proposal_revision": revision, "source_epoch": epoch})),
        )
        if fault == "audit":
            raise FixtureFault(fault)
    return candidate


def invariants(conn, version):
    row = conn.execute(
        """
        SELECT head.latest_version, st.consumed, head.reviewed_digest,
            (SELECT count(*) FROM public.faq_publication_revisions WHERE organization_id = head.organization_id),
            (SELECT count(*) FROM public.faq_publication_command_receipts WHERE organization_id = head.organization_id),
            (SELECT count(*) FROM public.faq_fixture_composed_audit WHERE organization_id = head.organization_id)
        FROM public.faq_publication_heads head
        JOIN public.faq_fixture_composed_state st USING (organization_id)
        WHERE head.organization_id = %s
        """,
        (ORG,),
    ).fetchone()
    expected_digest = bytes.fromhex(publication.reviewed_content_digest(FACTS)) if version else None
    check(
        row == (version or None, bool(version), expected_digest, version, version, version),
        "partial or duplicate state",
    )


def patch_fixture(conn, *, kind):
    conn.execute("SELECT 1 FROM public.faq_publication_heads WHERE organization_id = %s FOR UPDATE", (ORG,))
    if kind in {"aba", "clear"}:
        values = (OTHER_FACTS, FACTS) if kind == "aba" else (None,)
        for facts in values:
            fingerprint = bytes.fromhex(curated.source_fingerprint(facts)) if facts else bytes(32)
            conn.execute(
                "UPDATE public.faq_fixture_composed_state SET source_epoch=source_epoch+1, facts=%s "
                "WHERE organization_id=%s",
                (encode(facts) if facts else None, ORG),
            )
            conn.execute(
                "UPDATE public.faq_publication_heads SET source_epoch=source_epoch+1, source_fingerprint=%s "
                "WHERE organization_id=%s",
                (fingerprint, ORG),
            )
        return

    assignments = {
        "grant_reissued": (1, False, False, 0),
        "reviewer_expired": (0, True, False, 0),
        "proposer_expired": (0, False, True, 0),
        "preview_superseded": (0, False, False, 1),
    }
    conn.execute(
        """
        UPDATE public.faq_fixture_composed_state
        SET grant_generation = grant_generation + %s, reviewer_active = NOT %s AND reviewer_active,
            proposer_active = NOT %s AND proposer_active, preview_revision = preview_revision + %s
        WHERE organization_id = %s
        """,
        (*assignments[kind], ORG),
    )


def current_public_facts(conn):
    """Fixture-only coherent read, with no fallback to older rows."""
    row = conn.execute(
        """
        SELECT h.latest_version, h.source_epoch, h.source_fingerprint, h.reviewed_digest,
               r.version, r.source_epoch, r.source_fingerprint, r.reviewed_digest,
               r.status, r.actor_id, r.reviewed_at, r.expires_at, r.facts, s.facts
          FROM public.faq_publication_heads h
          JOIN public.faq_fixture_composed_state s USING (organization_id)
          JOIN public.faq_publication_revisions r
            ON r.organization_id = h.organization_id AND r.version = h.latest_version
         WHERE h.organization_id = %s
        """,
        (ORG,),
    ).fetchone()
    if row is None or row[-1] is None or row[-2] is None or row[3] is None or row[7] is None:
        return None
    hv, he, hf, hd, rv, re, rf, rd, status, actor, reviewed, expiry, facts, raw_source = row
    actual = curated.source_fingerprint(decode_v1(raw_source))
    if actual != hf.hex():
        return None
    head = publication.PublicationHead(ORG, hv, he, hf.hex(), hd.hex())
    record = publication.Publication(
        ORG,
        rv,
        re,
        rf.hex(),
        rd.hex(),
        publication.PublicationStatus(status),
        actor,
        reviewed,
        expiry,
        decode_v1(facts),
    )
    return publication.verify_publication(record, expected=head, now=stamp(conn))


def restricted_view(conn):
    conn.execute("""
        CREATE VIEW public.fixture_current_faq WITH (security_barrier=true) AS
        SELECT h.organization_id AS head_org, h.latest_version,h.source_epoch AS head_epoch,
          h.source_fingerprint AS head_fingerprint,h.reviewed_digest AS head_digest,
          r.organization_id AS revision_org,r.version,r.status,r.source_epoch,
          r.source_fingerprint,r.actor_id,r.reviewed_at,r.expires_at,r.reviewed_digest,r.facts
        FROM public.faq_publication_heads h
        LEFT JOIN public.faq_publication_revisions r
          ON r.organization_id=h.organization_id AND r.version=h.latest_version
        WHERE session_user='faq_canonical_reader'
          AND h.organization_id='00000000-0000-0000-0000-000000002329'::uuid
    """)
    conn.execute("REVOKE ALL ON public.fixture_current_faq FROM PUBLIC, voxera_app")
    conn.execute("GRANT USAGE ON SCHEMA public TO faq_canonical_reader")
    conn.execute("GRANT SELECT ON public.fixture_current_faq TO faq_canonical_reader")


def render_from_peer(port, major):
    # New read transaction on a genuinely separate restricted backend, so
    # uncommitted writer changes and rolled-back data cannot leak to the reader.
    with psycopg.connect(
        dbname="voxera_faq_ledger_fixture",
        user="faq_canonical_reader",
        host="127.0.0.1",
        port=port,
        password=os.environ["FIXTURE_READER_PASSWORD"],
        connect_timeout=4,
    ) as reader:
        row = reader.execute(
            "SELECT current_database(),session_user,current_setting('server_version_num')::int/10000,"
            "rolsuper,rolbypassrls FROM pg_roles WHERE rolname=session_user"
        ).fetchone()
        check(row == ("voxera_faq_ledger_fixture", "faq_canonical_reader", major, False, False), "wrong reader role")
        for table in ("faq_publication_revisions", "faq_fixture_composed_state", "faq_publication_command_receipts"):
            permitted = reader.execute("SELECT has_table_privilege(session_user,%s,'SELECT')", (f"public.{table}",))
            check(permitted.fetchone() == (False,), "fixture reader could inspect private rows")
        check(
            read_fixture_turn(reader, trusted_tenant=UUID(int=2), utterance="phone number") == faq.UNKNOWN,
            "reader crossed tenant",
        )
        return read_fixture_turn(reader, trusted_tenant=ORG, utterance="phone number")


def main():
    if os.environ.get("FIXTURE_SCOPE") != "disposable-canonical-faq":
        raise SystemExit("This test requires the positively scoped disposable fixture")
    port = int(os.environ["SIDECAR_PORT"])
    major = int(os.environ["EXPECTED_MAJOR"])
    check(1 <= port <= 65535 and major in {16, 18}, "not a fixture port/major")
    with psycopg.connect(
        dbname="voxera_faq_ledger_fixture",
        user="postgres",
        host="127.0.0.1",
        port=port,
        password=os.environ["PGPASSWORD"],
        connect_timeout=4,
        autocommit=True,
    ) as conn:
        identity = conn.execute("""
            SELECT current_database(), session_user, current_user,
               current_setting('server_version_num')::int / 10000,
               to_regclass('public.faq_publication_heads') IS NOT NULL
            """).fetchone()
        check(
            identity == ("voxera_faq_ledger_fixture", "postgres", "postgres", major, True),
            "not isolated ledger fixture",
        )
        conn.execute("SET ROLE faq_fixture_owner")
        conn.execute("SET lock_timeout = '3s'")
        conn.execute("SET statement_timeout = '10s'")
        conn.execute("""
            CREATE TABLE public.faq_fixture_composed_audit (
                organization_id uuid NOT NULL REFERENCES public.organizations ON DELETE CASCADE,
                operation_id uuid NOT NULL,
                version bigint NOT NULL CHECK (version > 0),
                action text NOT NULL CHECK (action = 'fixture_publish'),
                details jsonb NOT NULL CHECK (jsonb_typeof(details) = 'object'),
                PRIMARY KEY (organization_id, operation_id)
            )""")
        pinned = setup(conn)
        restricted_view(conn)
        check(render_from_peer(port, major) == faq.UNKNOWN, "unapproved material leaked to reader")
        pin = pinned.active
        decision = grants.PinnedReviewerDecision(
            REVIEWER_BINDING, grants.ReviewScope(ORG, pin.proposal_id, pin.proposal_revision, pin.content_digest)
        )
        for kind in ("aba", "clear", "grant_reissued", "reviewer_expired", "proposer_expired", "preview_superseded"):
            with conn.transaction(force_rollback=True):
                patch_fixture(conn, kind=kind)
                check(apply(conn, pinned, decision) is None, f"accepted {kind}")
                invariants(conn, 0)
        for stage in ("append", "consume", "audit"):
            try:
                apply(conn, pinned, decision, fault=stage)
            except FixtureFault as exc:
                check(exc.args == (stage,), "unexpected fixture fault")
            else:
                raise AssertionError(f"fault not reached: {stage}")
            invariants(conn, 0)
        with conn.transaction(force_rollback=True):
            provisional = apply(conn, pinned, decision)
            check(provisional is not None, "expected provisional result")
            invariants(conn, 1)
            check(render_from_peer(port, major) == faq.UNKNOWN, "uncommitted publication escaped")
        invariants(conn, 0)
        check(render_from_peer(port, major) == faq.UNKNOWN, "rolled-back publication escaped")
        outcome = apply(conn, pinned, decision)
        check(
            outcome is not None and outcome.facts == FACTS and outcome.version == 1,
            "exact approved facts not committed",
        )
        invariants(conn, 1)
        check(current_public_facts(conn) == FACTS, "exact committed facts did not round-trip")
        check(
            render_from_peer(port, major) == f"The published business phone number is {FACTS.phone}.",
            "committed canonical answer missing at scoped reader",
        )
        for kind in ("aba", "clear"):
            with conn.transaction(force_rollback=True):
                patch_fixture(conn, kind=kind)
                check(current_public_facts(conn) is None, "stale facts remained answerable")
        check(apply(conn, pinned, decision) is None, "consumed preview replayed")
        invariants(conn, 1)
        audit = conn.execute(
            """
            SELECT version, action, details FROM public.faq_fixture_composed_audit 
            WHERE organization_id=%s AND operation_id=%s
            """,
            (ORG, OP),
        ).fetchone()
        check(audit == (1, "fixture_publish", {"proposal_revision": 1, "source_epoch": 1}), "non-allowlisted audit")
        with conn.transaction():
            patch_fixture(conn, kind="aba")
        check(render_from_peer(port, major) == faq.UNKNOWN, "committed source edit left stale answer accessible")
        print(
            "PASS: canonical FAQ commit rendered on scoped connection; rollback, stale and cross-tenant denied."
        )


if __name__ == "__main__":
    main()
