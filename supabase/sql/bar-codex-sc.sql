-- House Index v2.4: Opt-in Cocktail Codex & Smuggler's Cove Bar Frameworks.
-- Run once in the Supabase SQL Editor BEFORE deploying the v2.4 frontend and
-- Edge Functions. Safe to run twice.
--
--   1. profiles.bar_prefs        — per-user toggles ({ cocktailCodex, smugglersCove })
--   2. recipes.codex_family      — 6 Cocktail Codex root families (bar recipes only)
--   3. spirit_products.rum_sc_category  — shared catalog Smuggler's Cove rum style (1-8 + specialty)
--   4. inventory_items.rum_sc_category  — personal override / unlinked rum bottle SC style
--   5. spirit_consensus          — rebuilt with rum_sc_category + partial rum index

begin;

-- 1. User preference toggles (default empty {} -> both false in the app)
alter table public.profiles
  add column if not exists bar_prefs jsonb not null default '{}'::jsonb;

-- 2. Cocktail Codex root family on recipes (always null for kitchen)
alter table public.recipes
  add column if not exists codex_family text;

alter table public.recipes
  drop constraint if exists recipes_codex_family_check;
alter table public.recipes
  add constraint recipes_codex_family_check
  check (codex_family is null or codex_family = any (array[
    'old-fashioned'::text,
    'martini'::text,
    'daiquiri'::text,
    'sidecar'::text,
    'highball'::text,
    'flip'::text
  ]));

-- 3. Smuggler's Cove rum style on shared catalog bottles
alter table public.spirit_products
  add column if not exists rum_sc_category text;

alter table public.spirit_products
  drop constraint if exists spirit_products_rum_sc_check;
alter table public.spirit_products
  add constraint spirit_products_rum_sc_check
  check (rum_sc_category is null or rum_sc_category = any (array[
    '1'::text, '2'::text, '3'::text, '4'::text,
    '5'::text, '6'::text, '7'::text, '8'::text,
    'pot_unaged'::text, 'pot_aged'::text, 'column_lightly_aged'::text,
    'black_pot'::text, 'cane_other'::text, 'flavored'::text
  ]));

-- 4. Smuggler's Cove rum style on personal bar inventory (fallback / override)
alter table public.inventory_items
  add column if not exists rum_sc_category text;

alter table public.inventory_items
  drop constraint if exists inventory_items_rum_sc_check;
alter table public.inventory_items
  add constraint inventory_items_rum_sc_check
  check (rum_sc_category is null or rum_sc_category = any (array[
    '1'::text, '2'::text, '3'::text, '4'::text,
    '5'::text, '6'::text, '7'::text, '8'::text,
    'pot_unaged'::text, 'pot_aged'::text, 'column_lightly_aged'::text,
    'black_pot'::text, 'cane_other'::text, 'flavored'::text
  ]));

-- 5. Rebuild spirit_consensus materialized view to expose rum_sc_category
drop materialized view if exists public.spirit_consensus;

create materialized view public.spirit_consensus as
with w as (
  select r.product_id,
         r.source_id,
         r.score_10,
         s.kind,
         ((r.weight *
           case when r.verified then (1)::numeric else 0.75 end)
          * power(0.5, ((greatest(0, ((extract(year from now()))::integer - coalesce(r.review_year, (extract(year from now()))::integer))))::numeric / 10.0))) as w
  from (public.spirit_reviews r
    join public.rating_sources s on ((s.id = r.source_id)))
  where ((r.product_id is not null)
     and (r.score_10 is not null)
     and (r.match_status = any (array['auto'::text, 'confirmed'::text])))
)
select p.id as product_id,
       p.canonical_name,
       p.category,
       p.rum_sc_category,
       count(*) as n_reviews,
       count(distinct w.source_id) as n_sources,
       round((sum((w.w * w.score_10)) / sum(w.w)), 2) as score_exact,
       (floor((((sum((w.w * w.score_10)) / sum(w.w)) * (2)::numeric) + 0.5)) / (2)::numeric) as score_10,
       case
         when ((sum(w.w) >= 2.5) and (count(distinct w.source_id) >= 2) and bool_or((w.kind = any (array['critic'::text, 'panel'::text])))) then 'high'::text
         when (count(*) >= 2) then 'medium'::text
         else 'low'::text
       end as confidence,
       round(((sum((w.w * w.score_10)) + 7.0) / (sum(w.w) + (1)::numeric)), 2) as rank_score
from (w
  join public.spirit_products p on ((p.id = w.product_id)))
group by p.id, p.canonical_name, p.category, p.rum_sc_category;

create unique index if not exists spirit_consensus_product
  on public.spirit_consensus using btree (product_id);

create index if not exists spirit_consensus_best
  on public.spirit_consensus using btree (confidence, category, rank_score desc);

create index if not exists spirit_consensus_rum_sc
  on public.spirit_consensus using btree (confidence, rum_sc_category, rank_score desc)
  where (category = 'rum'::text);

revoke all on public.spirit_consensus from public, anon;
grant select on public.spirit_consensus to authenticated, service_role;

commit;

notify pgrst, 'reload schema';

-- Verification checks
select
  (select count(*) from information_schema.columns where table_schema = 'public' and table_name = 'profiles' and column_name = 'bar_prefs') as profiles_bar_prefs,
  (select count(*) from information_schema.columns where table_schema = 'public' and table_name = 'recipes' and column_name = 'codex_family') as recipes_codex_family,
  (select count(*) from information_schema.columns where table_schema = 'public' and table_name = 'spirit_products' and column_name = 'rum_sc_category') as spirit_products_rum_sc,
  (select count(*) from information_schema.columns where table_schema = 'public' and table_name = 'inventory_items' and column_name = 'rum_sc_category') as inventory_items_rum_sc,
  (select count(*) from pg_attribute a join pg_class c on c.oid = a.attrelid join pg_namespace n on n.oid = c.relnamespace
    where n.nspname = 'public' and c.relname = 'spirit_consensus' and a.attname = 'rum_sc_category' and not a.attisdropped) as consensus_rum_sc,
  has_table_privilege('anon', 'public.spirit_consensus', 'select') as anon_can_read_consensus,
  has_table_privilege('authenticated', 'public.spirit_consensus', 'select') as auth_can_read_consensus;
