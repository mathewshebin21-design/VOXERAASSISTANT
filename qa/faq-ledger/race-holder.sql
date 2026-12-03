SET ROLE faq_fixture_owner;
SET application_name = 'voxera_faq_fixture_holder';
BEGIN ISOLATION LEVEL READ COMMITTED;
SET LOCAL idle_in_transaction_session_timeout = '24s';
SET LOCAL statement_timeout = '18s';
DO $$
DECLARE
    tenant constant uuid := '00000000-0000-0000-0000-000000000007';
    cmd constant uuid := '00000000-0000-0000-0000-000000000009';
    changed integer;
BEGIN
    PERFORM FROM public.faq_publication_heads
        WHERE organization_id = tenant AND latest_version = 1 AND source_epoch = 7
          AND source_fingerprint = decode(repeat('ab',32),'hex')
          AND reviewed_digest = decode(repeat('cd',32),'hex')
        FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'fixture holder did not lock the expected head'; END IF;
    FOR trial IN 1..2 LOOP
        BEGIN
            INSERT INTO public.faq_publication_revisions
                (organization_id, version, status, source_epoch, source_fingerprint, actor_id, target_version)
            SELECT organization_id, 2, 'revoked', source_epoch, source_fingerprint, actor_id, 1
                FROM public.faq_publication_revisions
                WHERE organization_id = tenant AND version = 1 AND status = 'published';
            GET DIAGNOSTICS changed = ROW_COUNT;
            IF changed <> 1 THEN RAISE EXCEPTION 'fixture holder did not create a matching tombstone'; END IF;
            UPDATE public.faq_publication_heads SET latest_version = 2, reviewed_digest = NULL
                WHERE organization_id = tenant AND latest_version = 1 AND source_epoch = 7
                  AND source_fingerprint = decode(repeat('ab',32),'hex')
                  AND reviewed_digest = decode(repeat('cd',32),'hex');
            GET DIAGNOSTICS changed = ROW_COUNT;
            IF changed <> 1 THEN RAISE EXCEPTION 'fixture holder CAS missed'; END IF;
            INSERT INTO public.faq_publication_command_receipts
                (organization_id, operation_id, result_version, request_hmac, key_version)
            VALUES(tenant, cmd, 2, decode(repeat('ef',32),'hex'), 1);
            INSERT INTO public.faq_fixture_audit VALUES
                (tenant, cmd, 2, 'fixture_faq_revoked', '{"target_version":1,"source_epoch":7}');
            IF trial = 1 THEN
                RAISE EXCEPTION 'synthetic failure after audit' USING ERRCODE = 'P8002';
            END IF;
        EXCEPTION WHEN SQLSTATE 'P8002' THEN
            IF trial <> 1 THEN RAISE; END IF;
        END;
        IF trial = 1 AND (
            EXISTS (SELECT FROM public.faq_fixture_audit WHERE organization_id = tenant)
            OR EXISTS (SELECT FROM public.faq_publication_revisions WHERE organization_id = tenant AND version = 2)
            OR EXISTS (SELECT FROM public.faq_publication_command_receipts WHERE organization_id = tenant AND operation_id = cmd)
            OR NOT EXISTS (SELECT FROM public.faq_publication_heads WHERE organization_id = tenant AND latest_version = 1)
        ) THEN RAISE EXCEPTION 'rollback after fixture audit had partial effects'; END IF;
    END LOOP;
END $$;
\echo VOXERA_FIXTURE_LOCK_HELD
