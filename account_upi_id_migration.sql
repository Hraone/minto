-- Store an optional UPI ID against each bank account.
-- The existing profiles.upi_id remains the user's personal/default UPI ID.
begin;
alter table public.user_sources add column if not exists upi_id text;
alter table public.user_sources drop constraint if exists user_sources_upi_id_check;
alter table public.user_sources add constraint user_sources_upi_id_check
check (upi_id is null or upi_id ~* '^[a-z0-9._-]{2,64}@[a-z0-9.-]{2,64}$');
commit;
