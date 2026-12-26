-- 0001_initial_schema.sql
-- Faithful port of the SQLite schema in web/db.py (main as of 2026-12-04).
-- Same column names and types of data: boolean flags stay 0/1 smallints and
-- timestamps and *_json columns stay text, so the application code ports without
-- changing how values are read. Tightening those types is a later migration.
-- Idempotent: safe to apply twice.

create schema if not exists extensions;
create extension if not exists citext with schema extensions;

-- ---------------------------------------------------------------- tables
create table if not exists public.users (
    id            bigint generated always as identity primary key,
    email         extensions.citext not null unique,
    name          text not null,
    password_hash text,                       -- null for Google sign-in users
    google_sub    text unique,                -- Google account id from the OIDC token
    is_admin      smallint not null default 0 check (is_admin in (0, 1)),
    active        smallint not null default 1 check (active in (0, 1)),
    failed_logins integer  not null default 0,
    locked_until  text,
    last_login_at text,
    created_at    text not null
);

create table if not exists public.skus (
    sku              extensions.citext primary key,
    name             text not null default '',
    length_in        double precision not null,
    width_in         double precision not null,
    height_in        double precision not null,
    weight_lb        double precision not null,
    units_per_case   integer not null default 1,
    cases_per_pallet integer,
    cases_per_layer  integer,
    nmfc_class       text,
    fragile          smallint not null default 0 check (fragile in (0, 1)),
    stackable        smallint not null default 1 check (stackable in (0, 1)),
    upright_only     smallint not null default 0 check (upright_only in (0, 1)),
    orientation      text not null default 'yaw_only',
    pallet_length_in double precision,
    pallet_width_in  double precision,
    layer_count      integer,
    family           extensions.citext,
    cold_chain       smallint check (cold_chain in (0, 1)),
    updated_by       bigint references public.users(id),
    updated_at       text not null
);
create unique index if not exists skus_family_layer
    on public.skus (family, layer_count)
    where family is not null and layer_count is not null;

create table if not exists public.customers (
    id               bigint generated always as identity primary key,
    name             extensions.citext not null unique,
    company          text not null default '',
    contact_name     text not null default '',
    phone            text not null default '',
    email            text not null default '',
    line1            text not null default '',
    line2            text not null default '',
    city             text not null default '',
    state            text not null default '',
    zip              text not null default '',
    accessorials_json text not null default '[]',
    updated_by       bigint references public.users(id),
    updated_at       text not null,
    created_at       text not null
);

create table if not exists public.quotes (
    id               bigint generated always as identity primary key,
    order_number     text not null,
    order_kind       text not null,
    created_by       bigint not null references public.users(id),
    created_at       text not null,
    origin_zip       text not null,
    dest_zip         text not null,
    lines_json       text not null,
    plan_choice      text,
    plan_json        text,
    accessorials_json text,
    pickup_date      text,
    rates_json       text,
    selected_json    text,
    booking_json     text,
    status           text not null default 'new',
    version          integer not null default 0,
    customer_id      bigint references public.customers(id) on delete set null
);

create table if not exists public.events (
    id          bigint generated always as identity primary key,
    quote_id    bigint references public.quotes(id),
    user_id     bigint references public.users(id),
    at          text not null,
    kind        text not null,
    detail_json text not null default '{}'
);

-- Indexes on foreign keys and the lookups the app does.
create index if not exists skus_updated_by_idx       on public.skus (updated_by);
create index if not exists customers_updated_by_idx  on public.customers (updated_by);
create index if not exists quotes_created_by_idx     on public.quotes (created_by, created_at desc);
create index if not exists quotes_order_number_idx   on public.quotes (order_number);
create index if not exists quotes_customer_id_idx    on public.quotes (customer_id);
create index if not exists events_quote_id_idx       on public.events (quote_id);
create index if not exists events_user_id_idx        on public.events (user_id);

-- ------------------------------------------------------------- security
-- The app talks to Postgres directly as one least-privilege role. The Supabase
-- REST API (anon / authenticated) gets nothing. The role's password is set by a
-- person in the SQL editor, never in a migration:
--   alter role quoter_app with password '<generated>';
do $$
begin
    if not exists (select 1 from pg_roles where rolname = 'quoter_app') then
        create role quoter_app login noinherit nobypassrls;
    end if;
end $$;
-- citext lives in the extensions schema. Without this, case-insensitive columns
-- (email, customer name, sku) silently compare case-sensitively for this role.
alter role quoter_app set search_path = public, extensions;
grant usage on schema extensions to quoter_app;

alter table public.users     enable row level security;
alter table public.skus      enable row level security;
alter table public.customers enable row level security;
alter table public.quotes    enable row level security;
alter table public.events    enable row level security;

do $$
declare t text;
begin
    foreach t in array array['users', 'skus', 'customers', 'quotes', 'events'] loop
        if not exists (select 1 from pg_policies
                       where schemaname = 'public' and tablename = t and policyname = 'quoter_app_all') then
            execute format(
                'create policy quoter_app_all on public.%I for all to quoter_app using (true) with check (true)', t);
        end if;
    end loop;
end $$;

revoke all on all tables    in schema public from anon, authenticated;
revoke all on all sequences in schema public from anon, authenticated;
grant usage on schema public to quoter_app;
grant select, insert, update, delete on all tables in schema public to quoter_app;
grant usage, select on all sequences in schema public to quoter_app;
