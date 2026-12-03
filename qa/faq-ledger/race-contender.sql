SET ROLE faq_fixture_owner;
SET application_name = 'voxera_faq_fixture_contender';
BEGIN ISOLATION LEVEL READ COMMITTED;
SET LOCAL lock_timeout = '12s';
SET LOCAL statement_timeout = '18s';
DO $$
DECLARE
    tenant constant uuid := '00000000-0000-0000-0000-000000000007';
    changed integer;
BEGIN
    UPDATE public.faq_publication_heads SET reviewed_digest = NULL
        WHERE organization_id = tenant AND latest_version = 1 AND source_epoch = 7
          AND source_fingerprint = decode(repeat('ab',32),'hex')
          AND reviewed_digest = decode(repeat('cd',32),'hex');
    GET DIAGNOSTICS changed = ROW_COUNT;
    IF changed <> 0 THEN RAISE EXCEPTION 'stale contender changed head'; END IF;
    IF NOT EXISTS (SELECT FROM public.faq_publication_heads
      WHERE organization_id = tenant AND latest_version = 2 AND reviewed_digest IS NULL) THEN
        RAISE EXCEPTION 'contender did not read the committed tombstone';
    END IF;
END $$;
ROLLBACK;
