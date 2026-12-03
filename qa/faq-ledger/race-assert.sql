SET ROLE faq_fixture_owner;
DO $$
DECLARE
    tenant constant uuid := '00000000-0000-0000-0000-000000000007';
BEGIN
    IF (SELECT count(*) FROM public.faq_fixture_audit) <> 1
       OR NOT EXISTS (SELECT FROM public.faq_fixture_audit
         WHERE organization_id = tenant AND revision = 2 AND action = 'fixture_faq_revoked'
           AND details = '{"target_version":1,"source_epoch":7}'::jsonb
           AND operation_id = '00000000-0000-0000-0000-000000000009')
       OR (SELECT count(*) FROM public.faq_publication_revisions WHERE organization_id = tenant) <> 2
       OR (SELECT count(*) FROM public.faq_publication_command_receipts WHERE organization_id = tenant) <> 2
       OR NOT EXISTS (SELECT FROM public.faq_publication_revisions WHERE organization_id = tenant
         AND version = 2 AND status = 'revoked' AND target_version = 1 AND facts IS NULL)
       OR NOT EXISTS (SELECT FROM public.faq_publication_heads WHERE organization_id = tenant
          AND source_epoch = 7 AND latest_version = 2 AND reviewed_digest IS NULL)
       OR NOT EXISTS (SELECT FROM public.faq_publication_command_receipts WHERE organization_id = tenant
          AND operation_id = '00000000-0000-0000-0000-000000000008' AND result_version = 1)
       OR NOT EXISTS (SELECT FROM public.faq_publication_command_receipts WHERE organization_id = tenant
          AND operation_id = '00000000-0000-0000-0000-000000000009' AND result_version = 2)
       OR NOT EXISTS (SELECT FROM public.faq_publication_heads
          WHERE organization_id = '00000000-0000-0000-0000-000000000002' AND latest_version IS NULL) THEN
        RAISE EXCEPTION 'concurrency fixture final invariant failed';
    END IF;
END $$;
SELECT 'Observed same-head lock wait; exactly one tombstone, receipt and synthetic audit committed' AS result;
