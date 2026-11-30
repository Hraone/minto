-- Private one-to-one messages between accepted Minto friends.
-- Apply this migration in the Supabase SQL editor before deploying the app change.

begin;

create table if not exists public.direct_messages (
    id bigserial primary key,
    sender_user_id uuid not null references auth.users(id) on delete cascade,
    recipient_user_id uuid not null references auth.users(id) on delete cascade,
    body text not null check (char_length(btrim(body)) between 1 and 4000),
    created_at timestamptz not null default now(),
    read_at timestamptz,
    constraint direct_messages_no_self_message check (sender_user_id <> recipient_user_id)
);

create index if not exists direct_messages_sender_recipient_created_idx
    on public.direct_messages (sender_user_id, recipient_user_id, created_at desc, id desc);
create index if not exists direct_messages_recipient_sender_created_idx
    on public.direct_messages (recipient_user_id, sender_user_id, created_at desc, id desc);
create index if not exists direct_messages_unread_recipient_idx
    on public.direct_messages (recipient_user_id, created_at desc)
    where read_at is null;

alter table public.direct_messages enable row level security;
grant select, insert on public.direct_messages to authenticated;
grant usage, select on sequence public.direct_messages_id_seq to authenticated;

-- Recipients may update only the read marker, never rewrite message content
-- or change either participant.
revoke update on public.direct_messages from authenticated;
grant update (read_at) on public.direct_messages to authenticated;

create or replace function public.are_minto_friends(
    p_user_one uuid,
    p_user_two uuid
)
returns boolean
language sql
stable
security definer
set search_path = public, pg_temp
as $function$
    select exists (
        select 1
        from public.friends f
        where f.user_a = least(p_user_one, p_user_two)
          and f.user_b = greatest(p_user_one, p_user_two)
    );
$function$;
revoke all on function public.are_minto_friends(uuid, uuid) from public;
grant execute on function public.are_minto_friends(uuid, uuid) to authenticated;

drop policy if exists "friends can read direct messages" on public.direct_messages;
create policy "friends can read direct messages"
    on public.direct_messages for select to authenticated
    using (
        (sender_user_id = auth.uid() or recipient_user_id = auth.uid())
        and public.are_minto_friends(sender_user_id, recipient_user_id)
    );

drop policy if exists "accepted friends can send direct messages" on public.direct_messages;
create policy "accepted friends can send direct messages"
    on public.direct_messages for insert to authenticated
    with check (
        sender_user_id = auth.uid()
        and sender_user_id <> recipient_user_id
        and public.are_minto_friends(sender_user_id, recipient_user_id)
    );

drop policy if exists "recipients can mark direct messages read" on public.direct_messages;
create policy "recipients can mark direct messages read"
    on public.direct_messages for update to authenticated
    using (recipient_user_id = auth.uid())
    with check (recipient_user_id = auth.uid());

do $$
begin
    if exists (select 1 from pg_publication where pubname = 'supabase_realtime')
       and not exists (
           select 1 from pg_publication_tables
            where pubname = 'supabase_realtime'
              and schemaname = 'public'
              and tablename = 'direct_messages'
       ) then
        alter publication supabase_realtime add table public.direct_messages;
    end if;
end;
$$;

commit;
