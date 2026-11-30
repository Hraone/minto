-- Hybrid realtime delivery for the in-app notification inbox and trip chat.
-- Apply in Supabase SQL Editor before deploying the matching application code.
begin;

-- Realtime clients may read only their own inbox rows. Writes remain server-only
-- through the Flask service-role client.
grant select on public.user_notifications to authenticated;
drop policy if exists "Users read own notifications" on public.user_notifications;
create policy "Users read own notifications"
    on public.user_notifications
    for select to authenticated
    using (user_id = auth.uid());

-- Postgres Changes must be enabled for both tables. Keep this migration
-- idempotent and tolerate projects where the default publication is absent.
do $$
begin
    if exists (select 1 from pg_publication where pubname = 'supabase_realtime') then
        if not exists (
            select 1 from pg_publication_tables
            where pubname = 'supabase_realtime'
              and schemaname = 'public'
              and tablename = 'user_notifications'
        ) then
            alter publication supabase_realtime add table public.user_notifications;
        end if;
        if not exists (
            select 1 from pg_publication_tables
            where pubname = 'supabase_realtime'
              and schemaname = 'public'
              and tablename = 'trip_chat_messages'
        ) then
            alter publication supabase_realtime add table public.trip_chat_messages;
        end if;
    else
        raise notice 'supabase_realtime publication is not present; enable Supabase Realtime and rerun this migration.';
    end if;
end
$$;

commit;
