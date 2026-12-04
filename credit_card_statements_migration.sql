-- Credit-card statement amounts are stored separately from the live card outstanding.
-- Run in Supabase SQL Editor. Multiple statements per card are retained as history.
create table if not exists public.credit_card_statements (
    id bigserial primary key,
    user_id uuid not null references auth.users(id) on delete cascade,
    source_id integer not null references public.user_sources(id) on delete cascade,
    statement_date date not null,
    billed_amount numeric(14,2) not null check (billed_amount >= 0),
    paid_amount numeric(14,2) not null default 0 check (paid_amount >= 0),
    created_at timestamptz not null default now(),
    unique (source_id, statement_date),
    check (paid_amount <= billed_amount)
);

create index if not exists credit_card_statements_user_source_date_idx
    on public.credit_card_statements (user_id, source_id, statement_date desc);

alter table public.credit_card_statements enable row level security;

drop policy if exists credit_card_statements_select_own on public.credit_card_statements;
create policy credit_card_statements_select_own
    on public.credit_card_statements for select
    using (auth.uid() = user_id);

drop policy if exists credit_card_statements_insert_own on public.credit_card_statements;
create policy credit_card_statements_insert_own
    on public.credit_card_statements for insert
    with check (
        auth.uid() = user_id
        and exists (
            select 1 from public.user_sources s
            where s.id = source_id and s.user_id = auth.uid()
              and s.source_type = 'credit_card'
        )
    );

drop policy if exists credit_card_statements_update_own on public.credit_card_statements;
create policy credit_card_statements_update_own
    on public.credit_card_statements for update
    using (auth.uid() = user_id)
    with check (
        auth.uid() = user_id
        and exists (
            select 1 from public.user_sources s
            where s.id = source_id and s.user_id = auth.uid()
              and s.source_type = 'credit_card'
        )
    );

drop policy if exists credit_card_statements_delete_own on public.credit_card_statements;
create policy credit_card_statements_delete_own
    on public.credit_card_statements for delete
    using (auth.uid() = user_id);
