-- Optional RPCs that batch current user's unread trip-chat counts and direct-friend resolution.
-- Apply after trip_chat_migration.sql, trip_chat_unread_migration.sql, and
-- migrations/direct_friend_messages_migration.sql.

begin;

create or replace function public.current_trip_chat_unread_counts()
returns table (trip_id integer, unread_count bigint)
language sql
stable
security definer
set search_path = public, pg_temp
as $function$
    with viewer as (
        select auth.uid() as user_id
    ),
    accessible_trip_ids as (
        select t.id as trip_id
        from public.trips t
        cross join viewer v
        where v.user_id is not null
          and t.user_id = v.user_id

        union

        select tm.trip_id
        from public.trip_members tm
        cross join viewer v
        where v.user_id is not null
          and tm.user_id = v.user_id
          and tm.active = true
    )
    select trip_scope.trip_id, count(message.id)::bigint
    from accessible_trip_ids trip_scope
    cross join viewer v
    left join public.trip_chat_reads read_marker
      on read_marker.trip_id = trip_scope.trip_id
     and read_marker.user_id = v.user_id
    left join public.trip_chat_messages message
      on message.trip_id = trip_scope.trip_id
     and message.sender_user_id <> v.user_id
     and (
         read_marker.last_read_at is null
         or message.created_at > read_marker.last_read_at
     )
    group by trip_scope.trip_id;
$function$;

revoke all on function public.current_trip_chat_unread_counts() from public;
grant execute on function public.current_trip_chat_unread_counts() to authenticated;

create or replace function public.resolve_minto_direct_chat_friend(p_username text)
returns table (
    id uuid,
    username text,
    display_name text,
    profile_emoji text
)
language sql
stable
security definer
set search_path = public, pg_temp
as $function$
    select p.id, p.username, p.display_name, p.profile_emoji
    from public.profiles p
    where auth.uid() is not null
      and p.id <> auth.uid()
      and p.username = lower(btrim(coalesce(p_username, '')))
      and public.are_minto_friends(auth.uid(), p.id)
    limit 1;
$function$;

revoke all on function public.resolve_minto_direct_chat_friend(text) from public;
grant execute on function public.resolve_minto_direct_chat_friend(text) to authenticated;

commit;
