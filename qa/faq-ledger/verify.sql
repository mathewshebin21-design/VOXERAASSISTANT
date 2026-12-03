-- Intentionally standalone: no product schema or credentials, no migration.
\set ON_ERROR_STOP on
SET lock_timeout = '3s';
SET statement_timeout = '10s';
SET ROLE faq_fixture_owner;
DO $$
BEGIN
    IF current_database() <> 'voxera_faq_ledger_fixture'
       OR current_user <> 'faq_fixture_owner'
       OR inet_server_addr() IS NULL
       OR to_regclass('public.organizations') IS NOT NULL THEN
        RAISE EXCEPTION 'not the fresh FAQ fixture';
    END IF;
END $$;
CREATE TABLE public.organizations(id uuid PRIMARY KEY);
\ir ledger.sql

INSERT INTO public.organizations VALUES
 ('00000000-0000-0000-0000-000000000001'),
 ('00000000-0000-0000-0000-000000000002');

BEGIN;
DO $$
DECLARE
    a constant uuid := '00000000-0000-0000-0000-000000000001';
    b constant uuid := '00000000-0000-0000-0000-000000000002';
    approver constant uuid := '00000000-0000-0000-0000-000000000003';
    proposer constant uuid := '00000000-0000-0000-0000-000000000004';
    first_cmd constant uuid := '00000000-0000-0000-0000-000000000005';
    revoke_cmd constant uuid := '00000000-0000-0000-0000-000000000006';
    fingerprint constant bytea := decode(repeat('ab', 32), 'hex');
    digest constant bytea := decode(repeat('cd', 32), 'hex');
    mac constant bytea := decode(repeat('ef', 32), 'hex');
    changed integer;
    reviewed timestamptz := clock_timestamp() - interval '1 second';
BEGIN
    INSERT INTO public.faq_publication_heads(organization_id, source_epoch, source_fingerprint)
        VALUES(a, 7, fingerprint), (b, 7, fingerprint);
    INSERT INTO public.faq_publication_revisions
        (organization_id, version, status, source_epoch, source_fingerprint,
         actor_id, proposer_id, reviewed_at, expires_at, reviewed_digest, facts)
        VALUES(a, 1, 'published', 7, fingerprint, approver, proposer,
               reviewed, reviewed + interval '1 hour', digest, '{"fixture":true}');
    UPDATE public.faq_publication_heads SET latest_version = 1, reviewed_digest = digest
        WHERE organization_id = a AND latest_version IS NULL AND source_epoch = 7
          AND source_fingerprint = fingerprint;
    GET DIAGNOSTICS changed = ROW_COUNT;
    IF changed <> 1 THEN RAISE EXCEPTION 'first CAS did not change exactly one head'; END IF;
    INSERT INTO public.faq_publication_command_receipts
        (organization_id, operation_id, result_version, request_hmac, key_version)
        VALUES(a, first_cmd, 1, mac, 1);

    BEGIN
        UPDATE public.faq_publication_heads SET latest_version = 1 WHERE organization_id = b;
        SET CONSTRAINTS ALL IMMEDIATE;
        RAISE EXCEPTION 'foreign head allowed';
    EXCEPTION WHEN foreign_key_violation THEN NULL;
    END;
    BEGIN
        INSERT INTO public.faq_publication_command_receipts
            (organization_id, operation_id, result_version, request_hmac, key_version)
            VALUES(b, first_cmd, 1, mac, 1);
        SET CONSTRAINTS ALL IMMEDIATE;
        RAISE EXCEPTION 'foreign result allowed';
    EXCEPTION WHEN foreign_key_violation THEN NULL;
    END;
    BEGIN
        INSERT INTO public.faq_publication_revisions
            (organization_id, version, status, source_epoch, source_fingerprint, actor_id, target_version)
            VALUES(b, 2, 'revoked', 7, fingerprint, approver, 1);
        SET CONSTRAINTS ALL IMMEDIATE;
        RAISE EXCEPTION 'foreign revoke target allowed';
    EXCEPTION WHEN foreign_key_violation THEN NULL;
    END;
    BEGIN
        INSERT INTO public.faq_publication_revisions
            (organization_id, version, status, source_epoch, source_fingerprint, actor_id, target_version, facts)
            VALUES(a, 2, 'revoked', 7, fingerprint, approver, 1, '{"fixture":true}');
        RAISE EXCEPTION 'tombstone payload allowed';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    BEGIN
        INSERT INTO public.faq_publication_revisions
            (organization_id, version, status, source_epoch, source_fingerprint, actor_id, target_version)
            VALUES(a, 3, 'revoked', 7, fingerprint, approver, 1);
        RAISE EXCEPTION 'nonpreceding revoke target allowed';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    BEGIN
        UPDATE public.faq_publication_revisions SET source_epoch = 8
            WHERE organization_id = a AND version = 1;
        RAISE EXCEPTION 'mutable revision';
    EXCEPTION WHEN SQLSTATE '55000' THEN NULL;
    END;
    BEGIN
        UPDATE public.faq_publication_command_receipts SET key_version = 2
            WHERE organization_id = a AND operation_id = first_cmd;
        RAISE EXCEPTION 'mutable receipt';
    EXCEPTION WHEN SQLSTATE '55000' THEN NULL;
    END;
    BEGIN
        -- Simulate abandoning an approved write after head and receipt changes.
        INSERT INTO public.faq_publication_revisions
            (organization_id, version, status, source_epoch, source_fingerprint, actor_id, target_version)
            VALUES(a, 2, 'revoked', 7, fingerprint, approver, 1);
        UPDATE public.faq_publication_heads SET latest_version = 2, reviewed_digest = NULL
            WHERE organization_id = a AND latest_version = 1 AND source_epoch = 7
              AND source_fingerprint = fingerprint;
        GET DIAGNOSTICS changed = ROW_COUNT;
        IF changed <> 1 THEN RAISE EXCEPTION 'revoke CAS missed'; END IF;
        INSERT INTO public.faq_publication_command_receipts
            (organization_id, operation_id, result_version, request_hmac, key_version)
            VALUES(a, revoke_cmd, 2, mac, 1);
        RAISE EXCEPTION 'abort fixture save' USING ERRCODE = 'P8001';
    EXCEPTION WHEN SQLSTATE 'P8001' THEN NULL;
    END;
    IF EXISTS (SELECT FROM public.faq_publication_revisions WHERE organization_id = a AND version = 2)
       OR EXISTS (SELECT FROM public.faq_publication_command_receipts WHERE organization_id = a AND result_version = 2)
       OR NOT EXISTS (
           SELECT FROM public.faq_publication_heads
              WHERE organization_id = a AND latest_version = 1 AND reviewed_digest = digest
       ) THEN RAISE EXCEPTION 'aborted write left durable effects'; END IF;

    UPDATE public.faq_publication_heads SET reviewed_digest = NULL
        WHERE organization_id = a AND latest_version = 1 AND source_epoch = 6;
    GET DIAGNOSTICS changed = ROW_COUNT;
    IF changed <> 0 THEN RAISE EXCEPTION 'stale source CAS changed head'; END IF;

    INSERT INTO public.faq_publication_revisions
        (organization_id, version, status, source_epoch, source_fingerprint, actor_id, target_version)
        VALUES(a, 2, 'revoked', 7, fingerprint, approver, 1);
    UPDATE public.faq_publication_heads SET latest_version = 2, reviewed_digest = NULL
        WHERE organization_id = a AND latest_version = 1 AND source_epoch = 7 AND source_fingerprint = fingerprint;
    GET DIAGNOSTICS changed = ROW_COUNT;
    IF changed <> 1 THEN RAISE EXCEPTION 'committed revoke head CAS missed'; END IF;
    INSERT INTO public.faq_publication_command_receipts
        (organization_id, operation_id, result_version, request_hmac, key_version)
        VALUES(a, revoke_cmd, 2, mac, 1);
    UPDATE public.faq_publication_heads SET latest_version = 1
        WHERE organization_id = a AND latest_version = 1;
    GET DIAGNOSTICS changed = ROW_COUNT;
    IF changed <> 0 THEN RAISE EXCEPTION 'stale target CAS changed head'; END IF;
    IF (SELECT result_version FROM public.faq_publication_command_receipts
        WHERE organization_id = a AND operation_id = first_cmd) IS DISTINCT FROM 1::bigint
        OR NOT EXISTS (SELECT FROM public.faq_publication_heads
          WHERE organization_id = a AND latest_version = 2 AND reviewed_digest IS NULL) THEN
        RAISE EXCEPTION 'historical result or revoked head missing';
    END IF;
END $$;
COMMIT;

BEGIN;
UPDATE public.faq_publication_heads SET source_epoch = 8
    WHERE organization_id = '00000000-0000-0000-0000-000000000001';
ROLLBACK;
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM public.faq_publication_heads
        WHERE organization_id = '00000000-0000-0000-0000-000000000001'
          AND source_epoch = 7 AND latest_version = 2 AND reviewed_digest IS NULL) THEN
        RAISE EXCEPTION 'outer rollback did not preserve the committed tombstone';
    END IF;
END $$;

RESET ROLE;
SET ROLE voxera_app;
SELECT set_config('app.org_id', '00000000-0000-0000-0000-000000000001', false);
DO $$
DECLARE
    rel regclass;
    privilege text;
BEGIN
    IF current_user <> 'voxera_app' OR EXISTS (
        SELECT FROM pg_roles WHERE rolname = current_user AND (rolsuper OR rolbypassrls)
    ) THEN RAISE EXCEPTION 'not a restricted role'; END IF;
    FOREACH rel IN ARRAY ARRAY[
        'public.faq_publication_heads'::regclass,
        'public.faq_publication_revisions'::regclass,
        'public.faq_publication_command_receipts'::regclass
    ] LOOP
        IF NOT row_security_active(rel) THEN RAISE EXCEPTION 'RLS inactive: %', rel; END IF;
        FOREACH privilege IN ARRAY ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER'] LOOP
            IF has_table_privilege(current_user, rel, privilege) THEN
                RAISE EXCEPTION 'unexpected privilege on %: %', rel, privilege;
            END IF;
        END LOOP;
        FOREACH privilege IN ARRAY ARRAY['SELECT','INSERT','UPDATE','REFERENCES'] LOOP
            IF has_any_column_privilege(current_user, rel, privilege) THEN
                RAISE EXCEPTION 'unexpected column privilege on %: %', rel, privilege;
            END IF;
        END LOOP;
        BEGIN
            EXECUTE format('SELECT 1 FROM %s LIMIT 1', rel);
            RAISE EXCEPTION 'runtime could read %', rel;
        EXCEPTION WHEN insufficient_privilege THEN NULL;
        END;
        BEGIN
            EXECUTE format('TRUNCATE %s', rel);
            RAISE EXCEPTION 'runtime could truncate %', rel;
        EXCEPTION WHEN insufficient_privilege THEN NULL;
        END;
    END LOOP;
END $$;
RESET ROLE;
RESET app.org_id;
SET ROLE faq_fixture_owner;

BEGIN;
DELETE FROM public.organizations WHERE id = '00000000-0000-0000-0000-000000000001';
COMMIT;
DO $$
BEGIN
    IF EXISTS (SELECT FROM public.faq_publication_revisions)
        OR EXISTS (SELECT FROM public.faq_publication_command_receipts)
        OR (SELECT count(*) FROM public.faq_publication_heads) <> 1
        OR NOT EXISTS (
            SELECT FROM public.faq_publication_heads
            WHERE organization_id = '00000000-0000-0000-0000-000000000002' AND latest_version IS NULL
        ) THEN RAISE EXCEPTION 'committed cleanup crossed tenant boundary or left history'; END IF;
END $$;
