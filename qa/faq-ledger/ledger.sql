-- Declarative draft only, for a positively verified disposable PG16/PG18 test.
-- Not applied, not a deployment migration, no publisher or route. Do not run
-- on a shared or hosted database. The later wrapper must validate app_role.
CREATE TABLE public.faq_publication_revisions (
    organization_id uuid NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    version bigint NOT NULL CHECK (version > 0),
    status text NOT NULL CHECK (status IN ('published', 'revoked')),
    source_epoch bigint NOT NULL CHECK (source_epoch >= 0),
    source_fingerprint bytea NOT NULL CHECK (octet_length(source_fingerprint) = 32),
    actor_id uuid NOT NULL CHECK (actor_id <> '00000000-0000-0000-0000-000000000000'),
    proposer_id uuid,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp() CHECK (isfinite(recorded_at)),
    reviewed_at timestamptz,
    expires_at timestamptz,
    reviewed_digest bytea,
    facts jsonb,
    target_version bigint,
    PRIMARY KEY (organization_id, version),
    FOREIGN KEY (organization_id, target_version)
        REFERENCES public.faq_publication_revisions(organization_id, version)
        DEFERRABLE INITIALLY DEFERRED,
    CHECK (
        (status = 'published' AND target_version IS NULL
         AND proposer_id IS NOT NULL AND proposer_id <> actor_id
         AND proposer_id <> '00000000-0000-0000-0000-000000000000'
         AND reviewed_at IS NOT NULL AND expires_at IS NOT NULL
         AND isfinite(reviewed_at) AND isfinite(expires_at)
         AND reviewed_at <= recorded_at AND expires_at > reviewed_at
         AND expires_at - reviewed_at <= INTERVAL '720 hours'
         AND reviewed_digest IS NOT NULL AND octet_length(reviewed_digest) = 32
         AND facts IS NOT NULL AND jsonb_typeof(facts) = 'object'
         AND octet_length(facts::text) <= 16384)
        OR
        (status = 'revoked' AND target_version IS NOT NULL AND target_version > 0 AND target_version = version - 1
         AND proposer_id IS NULL AND reviewed_at IS NULL AND expires_at IS NULL
         AND reviewed_digest IS NULL AND facts IS NULL)
    )
);

CREATE TABLE public.faq_publication_heads (
    organization_id uuid PRIMARY KEY REFERENCES public.organizations(id) ON DELETE CASCADE,
    latest_version bigint CHECK (latest_version > 0),
    source_epoch bigint NOT NULL CHECK (source_epoch >= 0),
    source_fingerprint bytea NOT NULL CHECK (octet_length(source_fingerprint) = 32),
    reviewed_digest bytea CHECK (octet_length(reviewed_digest) = 32),
    CHECK (latest_version IS NOT NULL OR reviewed_digest IS NULL),
    FOREIGN KEY (organization_id, latest_version)
        REFERENCES public.faq_publication_revisions(organization_id, version)
        DEFERRABLE INITIALLY DEFERRED
);

CREATE TABLE public.faq_publication_command_receipts (
    organization_id uuid NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    operation_id uuid NOT NULL CHECK (operation_id <> '00000000-0000-0000-0000-000000000000'),
    result_version bigint NOT NULL CHECK (result_version > 0),
    request_hmac bytea NOT NULL CHECK (octet_length(request_hmac) = 32),
    key_version smallint NOT NULL CHECK (key_version > 0),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp() CHECK (isfinite(recorded_at)),
    PRIMARY KEY (organization_id, operation_id),
    UNIQUE (organization_id, result_version),
    FOREIGN KEY (organization_id, result_version)
        REFERENCES public.faq_publication_revisions(organization_id, version)
        DEFERRABLE INITIALLY DEFERRED
);

CREATE FUNCTION public.reject_dormant_faq_ledger_update()
RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    RAISE EXCEPTION 'FAQ ledger rows are immutable' USING ERRCODE = '55000';
END;
$$;

CREATE TRIGGER faq_publication_revision_immutable
    BEFORE UPDATE ON public.faq_publication_revisions
    FOR EACH ROW EXECUTE FUNCTION public.reject_dormant_faq_ledger_update();
CREATE TRIGGER faq_publication_receipt_immutable
    BEFORE UPDATE ON public.faq_publication_command_receipts
    FOR EACH ROW EXECUTE FUNCTION public.reject_dormant_faq_ledger_update();

ALTER TABLE public.faq_publication_revisions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.faq_publication_heads ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.faq_publication_command_receipts ENABLE ROW LEVEL SECURITY;

-- No RLS policies or grants to regular runtime or any reviewer. Replace
-- voxera_app via a validated wrapper before disposable project-specific use.
REVOKE ALL ON TABLE public.faq_publication_revisions, public.faq_publication_heads,
    public.faq_publication_command_receipts FROM PUBLIC, voxera_app;
REVOKE ALL ON FUNCTION public.reject_dormant_faq_ledger_update() FROM PUBLIC, voxera_app;

-- TODO before any accepted schema artifact: owner-only fixture test, inherited
-- grant-denial (including column privileges), scoped FK/cascade, precise
-- compare-and-swap, outer rollback and populated downgrade guard. Review live
-- retention separately; the dormant DDL does not authorize data retention.
