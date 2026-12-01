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

alter table public.user_sources
    drop constraint if exists user_sources_user_id_name_key;

create unique index if not exists user_sources_user_name_without_identifier_idx
    on public.user_sources (user_id, name)
    where account_identifier is null;
create unique index if not exists user_sources_user_name_identifier_position_idx
    on public.user_sources (user_id, name, account_identifier_position, account_identifier)
    where account_identifier is not null;

commit;
