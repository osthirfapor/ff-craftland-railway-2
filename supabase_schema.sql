-- Run once in Supabase Dashboard > SQL Editor.
-- Account passwords are sensitive: keep this table private and do not add
-- anon/authenticated policies. The server uses the service-role key only.
create table if not exists public.craftland_accounts_railway2 (
    uid text primary key,
    account_data jsonb not null,
    updated_at timestamptz not null default now()
);

alter table public.craftland_accounts_railway2 enable row level security;

-- The Railway server uses the service_role key for persistence. RLS bypass
-- does not grant SQL table privileges, so grant the operations used by the
-- app explicitly (load, upsert, and delete accounts).
grant select, insert, update, delete on table public.craftland_accounts_railway2 to service_role;
