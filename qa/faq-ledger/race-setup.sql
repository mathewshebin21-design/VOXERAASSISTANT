SET ROLE faq_fixture_owner;
CREATE TABLE public.faq_fixture_audit (
    organization_id uuid NOT NULL REFERENCES public.organizations ON DELETE CASCADE,
    operation_id uuid NOT NULL,
    revision bigint NOT NULL CHECK (revision > 0),
    action text NOT NULL CHECK (action = 'fixture_faq_revoked'),
    details jsonb NOT NULL CHECK (jsonb_typeof(details) = 'object'),
    PRIMARY KEY (organization_id, operation_id)
);
INSERT INTO public.organizations VALUES ('00000000-0000-0000-0000-000000000007');
INSERT INTO public.faq_publication_revisions
    (organization_id, version, status, source_epoch, source_fingerprint,
    actor_id, proposer_id, reviewed_at, expires_at, reviewed_digest, facts)
VALUES ('00000000-0000-0000-0000-000000000007', 1, 'published', 7, decode(repeat('ab',32),'hex'),
    '00000000-0000-0000-0000-000000000003', '00000000-0000-0000-0000-000000000004',
    clock_timestamp()-interval '2 seconds', clock_timestamp()+interval '1 hour',
    decode(repeat('cd',32),'hex'), '{"fixture":"synthetic_only"}');
INSERT INTO public.faq_publication_heads
    (organization_id, latest_version, source_epoch, source_fingerprint, reviewed_digest)
VALUES ('00000000-0000-0000-0000-000000000007', 1, 7,
    decode(repeat('ab',32),'hex'), decode(repeat('cd',32),'hex'));
INSERT INTO public.faq_publication_command_receipts
    (organization_id, operation_id, result_version, request_hmac, key_version)
VALUES ('00000000-0000-0000-0000-000000000007','00000000-0000-0000-0000-000000000008',
    1, decode(repeat('ef',32),'hex'), 1);
