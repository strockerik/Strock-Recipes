-- Who's using The House Index, and how much. Run this file once in the Supabase
-- SQL editor to create the function, then any time:
--
--   select * from private.user_usage();      -- last 7 days
--   select * from private.user_usage(30);    -- last 30 days
--
-- One row per account, most recently active first:
--   name, email, approved   from member_requests (v2.3)
--   joined, last_sign_in    from Supabase Auth
--   last_ai_call            the latest AI feature use, ever
--   ai_calls, failed_calls  AI calls in the window, and how many didn't produce a result
--   by_feature              those calls by feature, busiest first
--   tokens_in, tokens_out, web_searches   totals in the window (cost drivers)
--   today_*                 today's count against each daily limit (UTC day,
--                           the same day the limits reset on)
--   recipes, cocktails      how many each person has saved
--
-- It lives in the private schema and only the database owner can run it: the
-- app's API never exposes this schema, and every other role's EXECUTE is revoked.
create schema if not exists private;

create or replace function private.user_usage(p_days integer default 7)
returns table (
  name text, email text, approved boolean, joined date, last_sign_in timestamptz,
  last_ai_call timestamptz, ai_calls bigint, failed_calls bigint, by_feature text,
  tokens_in bigint, tokens_out bigint, web_searches bigint,
  today_generations integer, today_imports integer, today_coach integer,
  today_pairings integer, today_ideas integer, today_cocktail_options integer,
  today_label_scans integer, today_bottle_lookups integer,
  recipes bigint, cocktails bigint
)
language sql stable
set search_path = ''
as $$
  with since as (select now() - make_interval(days => greatest(p_days, 1)) as t),
  today as (select (now() at time zone 'utc')::date as d),
  calls as (
    select a.user_id, count(*) as n, count(*) filter (where not a.valid) as failed,
           sum(coalesce(a.input_tokens, 0) + coalesce(a.cache_read_tokens, 0)) as tin,
           sum(coalesce(a.output_tokens, 0)) as tout, sum(coalesce(a.web_searches, 0)) as ws
    from public.ai_calls a, since where a.created_at >= since.t
    group by a.user_id
  ),
  features as (
    select f.user_id, string_agg(f.task || ' ×' || f.n, ', ' order by f.n desc, f.task) as list
    from (select a.user_id, a.task, count(*) as n from public.ai_calls a, since
          where a.created_at >= since.t group by a.user_id, a.task) f
    group by f.user_id
  ),
  last_call as (select a.user_id, max(a.created_at) as at from public.ai_calls a group by a.user_id),
  books as (
    select r.user_id, count(*) filter (where r.section = 'kitchen') as k, count(*) filter (where r.section = 'bar') as b
    from public.recipes r group by r.user_id
  )
  select coalesce(m.display_name, split_part(u.email, '@', 1)), u.email, coalesce(m.approved, false),
         u.created_at::date, u.last_sign_in_at,
         lc.at, coalesce(c.n, 0), coalesce(c.failed, 0), f.list,
         coalesce(c.tin, 0), coalesce(c.tout, 0), coalesce(c.ws, 0),
         coalesce((select g.count from public.generation_usage g, today where g.user_id = u.id and g.usage_date = today.d), 0),
         coalesce((select e.count from public.extraction_usage e, today where e.user_id = u.id and e.usage_date = today.d), 0),
         coalesce((select x.count from public.coach_usage x, today where x.user_id = u.id and x.usage_date = today.d), 0),
         coalesce((select p.count from public.pairing_usage p, today where p.user_id = u.id and p.usage_date = today.d), 0),
         coalesce((select i.count from public.ai_usage i, today where i.user_id = u.id and i.usage_date = today.d and i.kind = 'ideas'), 0),
         coalesce((select i.count from public.ai_usage i, today where i.user_id = u.id and i.usage_date = today.d and i.kind = 'pair_options'), 0),
         coalesce((select s.count from public.bottle_usage s, today where s.user_id = u.id and s.usage_date = today.d and s.kind = 'scan'), 0),
         coalesce((select s.count from public.bottle_usage s, today where s.user_id = u.id and s.usage_date = today.d and s.kind = 'lookup'), 0),
         coalesce(bk.k, 0), coalesce(bk.b, 0)
  from auth.users u
  left join public.member_requests m on m.user_id = u.id
  left join calls c on c.user_id = u.id
  left join features f on f.user_id = u.id
  left join last_call lc on lc.user_id = u.id
  left join books bk on bk.user_id = u.id
  order by greatest(lc.at, u.last_sign_in_at, u.created_at) desc nulls last;
$$;

revoke all on function private.user_usage(integer) from public, anon, authenticated;

select * from private.user_usage();
