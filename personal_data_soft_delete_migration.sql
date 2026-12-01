-- Recoverable soft deletion for signed-in users' personal data.
-- Shared trips/chats and the account/profile identity are intentionally preserved.
-- Apply this once in the Supabase SQL editor.

begin;

create table if not exists public.personal_data_soft_delete_archives (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null references auth.users(id) on delete cascade,
    data_type text not null check (data_type in ('personal_finance', 'net_worth')),
    deleted_at timestamptz not null default now(),
    restored_at timestamptz,
    row_counts jsonb not null default '{}'::jsonb,
    payload jsonb not null,
    constraint personal_data_soft_delete_archives_payload_object
        check (jsonb_typeof(payload) = 'object')
);

create index if not exists personal_data_soft_delete_archives_user_deleted_idx
    on public.personal_data_soft_delete_archives (user_id, data_type, deleted_at desc);

alter table public.personal_data_soft_delete_archives
    add column if not exists data_type text not null default 'personal_finance'
    check (data_type in ('personal_finance', 'net_worth'));
alter table public.personal_data_soft_delete_archives alter column data_type drop default;

alter table public.personal_data_soft_delete_archives enable row level security;
revoke all on table public.personal_data_soft_delete_archives from public, anon, authenticated;

create or replace function public._minto_personal_data_payload(p_user_id uuid, p_data_type text)
returns jsonb
language plpgsql
security definer
set search_path = public, pg_temp
as $function$
declare
    v_table text;
    v_rows jsonb;
    v_profile_settings jsonb;
    v_payload jsonb := '{}'::jsonb;
    v_tables text[];
begin
    if p_user_id is null then
        raise exception 'A user is required to snapshot personal data.';
    end if;
    if p_data_type = 'personal_finance' then
        v_tables := array['user_sources','entries','transactions','user_categories','fixed_expenses','fixed_expense_payments','fixed_incomes','fixed_income_payments','monthly_report_sends','report_history','credit_card_loans','credit_card_loan_payments','category_budgets','monthly_finance_audits','monthly_finance_audit_reminders','daily_expense_push_subscriptions','daily_expense_notification_sends','trip_chat_push_subscriptions','user_notifications','user_feedback','wishlists'];
    elsif p_data_type = 'net_worth' then
        v_tables := array['net_worth_items','net_worth_snapshots'];
    else
        raise exception 'Unknown personal data type.';
    end if;

    foreach v_table in array v_tables loop
        if to_regclass(format('public.%I', v_table)) is not null then
            execute format(
                'select coalesce(jsonb_agg(to_jsonb(row_data)), ''[]''::jsonb)
                   from public.%I as row_data
                  where user_id = $1',
                v_table
            )
            into v_rows
            using p_user_id;
            v_payload := v_payload || jsonb_build_object(v_table, coalesce(v_rows, '[]'::jsonb));
        end if;
    end loop;

    if p_data_type = 'personal_finance' and to_regclass('public.profiles') is not null then
        execute $sql$
            select jsonb_build_object(
                'monthly_salary', to_jsonb(profile_row)->'monthly_salary',
                'salary_day', to_jsonb(profile_row)->'salary_day',
                'credit_card_setup_completed', to_jsonb(profile_row)->'credit_card_setup_completed'
            )
              from public.profiles as profile_row
             where profile_row.id = $1
        $sql$
        into v_profile_settings
        using p_user_id;

        if v_profile_settings is not null then
            v_payload := v_payload || jsonb_build_object(
                'profile_financial_settings',
                v_profile_settings
            );
        end if;
    end if;

    return v_payload;
end;
$function$;

create or replace function public._minto_personal_data_counts(p_payload jsonb, p_data_type text)
returns jsonb
language plpgsql
immutable
set search_path = public, pg_temp
as $function$
declare
    v_table text;
    v_rows jsonb;
    v_count integer;
    v_profile_settings jsonb;
    v_counts jsonb := '{}'::jsonb;
    v_tables text[];
begin
    if p_data_type = 'personal_finance' then
        v_tables := array['user_sources','entries','transactions','user_categories','fixed_expenses','fixed_expense_payments','fixed_incomes','fixed_income_payments','monthly_report_sends','report_history','credit_card_loans','credit_card_loan_payments','category_budgets','monthly_finance_audits','monthly_finance_audit_reminders','daily_expense_push_subscriptions','daily_expense_notification_sends','trip_chat_push_subscriptions','user_notifications','user_feedback','wishlists'];
    elsif p_data_type = 'net_worth' then
        v_tables := array['net_worth_items','net_worth_snapshots'];
    else
        raise exception 'Unknown personal data type.';
    end if;

    foreach v_table in array v_tables loop
        v_rows := coalesce(p_payload -> v_table, '[]'::jsonb);
        v_count := jsonb_array_length(v_rows);
        if v_count > 0 then
            v_counts := v_counts || jsonb_build_object(v_table, v_count);
        end if;
    end loop;

    v_profile_settings := p_payload -> 'profile_financial_settings';
    if p_data_type = 'personal_finance' and v_profile_settings is not null
       and (
           nullif(v_profile_settings ->> 'monthly_salary', '') is not null
           or nullif(v_profile_settings ->> 'salary_day', '') is not null
           or coalesce(v_profile_settings ->> 'credit_card_setup_completed', 'false') = 'true'
       ) then
        v_counts := v_counts || jsonb_build_object('profile_financial_settings', 1);
    end if;

    return v_counts;
end;
$function$;

create or replace function public._minto_clear_personal_data(p_user_id uuid, p_data_type text)
returns void
language plpgsql
security definer
set search_path = public, pg_temp
as $function$
declare
    v_table text;
    v_delete_order text[];
begin
    if p_data_type = 'personal_finance' then
        v_delete_order := array['monthly_finance_audits','fixed_expense_payments','fixed_income_payments','credit_card_loan_payments','transactions','entries','fixed_expenses','fixed_incomes','credit_card_loans','user_sources','user_categories','category_budgets','monthly_report_sends','report_history','monthly_finance_audit_reminders','daily_expense_notification_sends','daily_expense_push_subscriptions','trip_chat_push_subscriptions','user_notifications','user_feedback','wishlists'];
    elsif p_data_type = 'net_worth' then
        v_delete_order := array['net_worth_items','net_worth_snapshots'];
    else
        raise exception 'Unknown personal data type.';
    end if;

    foreach v_table in array v_delete_order loop
        if to_regclass(format('public.%I', v_table)) is not null then
            execute format('delete from public.%I where user_id = $1', v_table)
            using p_user_id;
        end if;
    end loop;

    if p_data_type = 'personal_finance' and to_regclass('public.profiles') is not null then
        execute
            'update public.profiles
                set monthly_salary = null,
                    salary_day = null,
                    credit_card_setup_completed = false
              where id = $1'
        using p_user_id;
    end if;
end;
$function$;

create or replace function public._minto_restore_personal_data(
    p_user_id uuid,
    p_payload jsonb,
    p_data_type text
)
returns void
language plpgsql
security definer
set search_path = public, pg_temp
as $function$
declare
    v_table text;
    v_rows jsonb;
    v_sequence text;
    v_profile_settings jsonb;
    v_restore_order text[];
begin
    if p_data_type = 'personal_finance' then
        v_restore_order := array['user_sources','entries','transactions','fixed_expenses','fixed_expense_payments','fixed_incomes','fixed_income_payments','credit_card_loans','credit_card_loan_payments','user_categories','category_budgets','monthly_finance_audits','monthly_finance_audit_reminders','monthly_report_sends','report_history','daily_expense_notification_sends','daily_expense_push_subscriptions','trip_chat_push_subscriptions','user_notifications','user_feedback','wishlists'];
    elsif p_data_type = 'net_worth' then
        v_restore_order := array['net_worth_items','net_worth_snapshots'];
    else
        raise exception 'Unknown personal data type.';
    end if;

    foreach v_table in array v_restore_order loop
        v_rows := coalesce(p_payload -> v_table, '[]'::jsonb);
        if jsonb_array_length(v_rows) > 0
           and to_regclass(format('public.%I', v_table)) is not null then
            execute format(
                'insert into public.%I
                 select * from jsonb_populate_recordset(null::public.%I, $1)',
                v_table,
                v_table
            )
            using v_rows;

            if exists (
                select 1
                  from information_schema.columns
                 where table_schema = 'public'
                   and table_name = v_table
                   and column_name = 'id'
            ) then
                v_sequence := pg_get_serial_sequence(format('public.%I', v_table), 'id');
                if v_sequence is not null then
                    execute format(
                        'select setval($1::regclass, coalesce(max(id), 1), max(id) is not null)
                           from public.%I',
                        v_table
                    )
                    using v_sequence;
                end if;
            end if;
        end if;
    end loop;

    v_profile_settings := p_payload -> 'profile_financial_settings';
    if p_data_type = 'personal_finance' and v_profile_settings is not null and to_regclass('public.profiles') is not null then
        execute $sql$
            update public.profiles
               set monthly_salary = nullif($2->>'monthly_salary', '')::numeric,
                   salary_day = nullif($2->>'salary_day', '')::integer,
                   credit_card_setup_completed =
                       coalesce(($2->>'credit_card_setup_completed')::boolean, false)
             where id = $1
        $sql$
        using p_user_id, v_profile_settings;
    end if;
end;
$function$;

create or replace function public.soft_delete_my_personal_data(p_data_type text)
returns jsonb
language plpgsql
security definer
set search_path = public, pg_temp
as $function$
declare
    v_user_id uuid := auth.uid();
    v_payload jsonb;
    v_counts jsonb;
    v_archive_id uuid;
begin
    if v_user_id is null then
        raise exception 'Sign in to soft-delete personal data.';
    end if;
    if p_data_type not in ('personal_finance', 'net_worth') then
        raise exception 'Unknown personal data type.';
    end if;

    perform pg_advisory_xact_lock(73421, hashtext(v_user_id::text));

    v_payload := public._minto_personal_data_payload(v_user_id, p_data_type);
    v_counts := public._minto_personal_data_counts(v_payload, p_data_type);
    if v_counts = '{}'::jsonb then
        return jsonb_build_object('archived', false, 'counts', v_counts);
    end if;

    insert into public.personal_data_soft_delete_archives (user_id, data_type, row_counts, payload)
    values (v_user_id, p_data_type, v_counts, v_payload)
    returning id into v_archive_id;

    perform public._minto_clear_personal_data(v_user_id, p_data_type);

    return jsonb_build_object(
        'archived', true,
        'archive_id', v_archive_id,
        'counts', v_counts
    );
end;
$function$;

create or replace function public.restore_my_personal_data(p_data_type text)
returns jsonb
language plpgsql
security definer
set search_path = public, pg_temp
as $function$
declare
    v_user_id uuid := auth.uid();
    v_archive_id uuid;
    v_payload jsonb;
    v_current_payload jsonb;
    v_counts jsonb;
    v_current_counts jsonb;
    v_current_archive_id uuid;
begin
    if v_user_id is null then
        raise exception 'Sign in to restore personal data.';
    end if;
    if p_data_type not in ('personal_finance', 'net_worth') then
        raise exception 'Unknown personal data type.';
    end if;

    perform pg_advisory_xact_lock(73421, hashtext(v_user_id::text));

    select archive.id, archive.payload
      into v_archive_id, v_payload
      from public.personal_data_soft_delete_archives as archive
     where archive.user_id = v_user_id
       and archive.restored_at is null
       and archive.data_type = p_data_type
     order by archive.deleted_at desc, archive.id desc
     limit 1
     for update;

    if v_archive_id is null then
        return jsonb_build_object('restored', false);
    end if;

    v_current_payload := public._minto_personal_data_payload(v_user_id, p_data_type);
    v_current_counts := public._minto_personal_data_counts(v_current_payload, p_data_type);
    if v_current_counts <> '{}'::jsonb then
        insert into public.personal_data_soft_delete_archives (user_id, data_type, row_counts, payload)
        values (v_user_id, p_data_type, v_current_counts, v_current_payload)
        returning id into v_current_archive_id;
    end if;

    perform public._minto_clear_personal_data(v_user_id, p_data_type);
    perform public._minto_restore_personal_data(v_user_id, v_payload, p_data_type);

    update public.personal_data_soft_delete_archives
       set restored_at = now()
     where id = v_archive_id
       and user_id = v_user_id;

    return jsonb_build_object(
        'restored', true,
        'archive_id', v_archive_id,
        'previous_active_data_archived', v_current_archive_id is not null
    );
end;
$function$;

revoke all on function public._minto_personal_data_payload(uuid, text) from public, anon, authenticated;
revoke all on function public._minto_personal_data_counts(jsonb, text) from public, anon, authenticated;
revoke all on function public._minto_clear_personal_data(uuid, text) from public, anon, authenticated;
revoke all on function public._minto_restore_personal_data(uuid, jsonb, text) from public, anon, authenticated;

revoke all on function public.soft_delete_my_personal_data(text) from public, anon;
revoke all on function public.restore_my_personal_data(text) from public, anon;
grant execute on function public.soft_delete_my_personal_data(text) to authenticated;
grant execute on function public.restore_my_personal_data(text) to authenticated;

commit;
