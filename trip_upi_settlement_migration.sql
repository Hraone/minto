-- Opt-in UPI details for trip settlements.
-- Profile rows remain protected by the existing own-profile RLS policy.
-- The Flask backend uses its server-only service role after confirming trip access.
ALTER TABLE public.profiles
    ADD COLUMN IF NOT EXISTS upi_id text;

ALTER TABLE public.profiles
    ADD COLUMN IF NOT EXISTS share_upi_with_trip_members boolean NOT NULL DEFAULT false;

ALTER TABLE public.profiles
    DROP CONSTRAINT IF EXISTS profiles_upi_id_format_check;

ALTER TABLE public.profiles
    ADD CONSTRAINT profiles_upi_id_format_check
    CHECK (
        upi_id IS NULL
        OR upi_id ~ '^[A-Za-z0-9._-]{2,64}@[A-Za-z0-9.-]{2,64}$'
    );
