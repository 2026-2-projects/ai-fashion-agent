-- Apply to a verified 003 database in one transaction.
CREATE TABLE public.google_calendar_oauth_states (
    user_id bigint PRIMARY KEY REFERENCES public.users(id) ON DELETE CASCADE,
    session_digest bytea NOT NULL,
    state_digest bytea NOT NULL,
    verifier_encrypted text NOT NULL,
    expires_at timestamptz NOT NULL,
    claimed boolean NOT NULL DEFAULT false
);

CREATE INDEX google_calendar_oauth_states_expiry_idx
    ON public.google_calendar_oauth_states (expires_at);

-- Historical scope text did not distinguish a provider grant from a local default.
ALTER TABLE public.google_calendar_connections
    ADD COLUMN verified_token_pair_sha256 bytea;
