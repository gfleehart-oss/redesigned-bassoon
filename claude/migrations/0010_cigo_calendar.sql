-- 0010: Cigo route state, calendar event records, Odoo-confirmed and bonded flags. Additive only.
alter table public.quotes add column if not exists odoo_confirmed_at text;
alter table public.quotes add column if not exists odoo_confirmed_by text;
alter table public.quotes add column if not exists bonded integer not null default 0;
create table if not exists public.cigo_links (
  job_id text primary key, quote_id bigint not null references public.quotes(id), created_at text not null);
create table if not exists public.cigo_route_state (
  quote_id bigint primary key references public.quotes(id), itinerary_id text, route_date text, truck text,
  position integer, stop_count integer, removed integer not null default 0, updated_at text not null);
create table if not exists public.cigo_webhook_seen (signature text primary key, at text not null);
create table if not exists public.calendar_events (
  quote_id bigint primary key references public.quotes(id), event_id text not null, body_hash text,
  state text not null, note text, updated_at text not null);
create table if not exists public.cigo_webhook_log (
  id serial primary key, at text not null, body text not null, matched integer not null default 0);
grant select, insert, update, delete on public.cigo_links, public.cigo_route_state,
  public.cigo_webhook_seen, public.calendar_events, public.cigo_webhook_log to quoter_app;
grant usage on sequence public.cigo_webhook_log_id_seq to quoter_app;
