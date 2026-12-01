-- Optional masked identifiers for distinguishing accounts at the same bank.
-- Stores exactly four digits only; never store the complete account number here.
begin;

alter table public.user_sources
    add column if not exists account_identifier text;

alter table public.user_sources
    drop constraint if exists user_sources_account_identifier_check;

alter table public.user_sources
    add constraint user_sources_account_identifier_check
    check (account_identifier is null or (account_identifier ~ '^[0-9]{4}' and length(account_identifier) = 4));

alter table public.user_sources
    add column if not exists account_identifier_position text not null default 'last';
alter table public.user_sources
    drop constraint if exists user_sources_account_identifier_position_check;
alter table public.user_sources
    add constraint user_sources_account_identifier_position_check
    check (account_identifier_position in ('first', 'last'));

commit;
