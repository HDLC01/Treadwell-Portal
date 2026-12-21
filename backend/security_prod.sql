-- Treadwell Customer Proposal Portal — PRODUCTION database security setup.
--
-- Applied ONCE by a database admin (the `postgres` role), NOT by the portal at
-- boot — in prod the portal connects as the least-privilege `portal_app` role,
-- which has no DDL rights. Version-controlled here so the prod security posture
-- is reproducible. Idempotent — safe to re-run.
--
-- Why this exists: the portal and the proposal tool SHARE one database (one
-- source of truth). `drafts` is owned/written by the proposal tool; the portal
-- only READS it. The portal owns its `portal_*` tables. This role enforces that
-- boundary at the database level — even a full portal compromise cannot read or
-- alter the proposal tool's internal tables (events, profiles) or WRITE drafts.
--
-- Run with:  psql "<admin/postgres connection string>" -f security_prod.sql
-- (or paste into the Supabase SQL Editor).

-- 1) Least-privilege login role for the portal backend. Created WITHOUT a
--    password (inert / cannot authenticate) — set the password at deploy time:
--        alter role portal_app with password '<strong-secret>';
--    then point the portal's DATABASE_URL at the pooler as this role:
--        postgresql://portal_app.<project_ref>:<secret>@aws-0-<region>.pooler.supabase.com:5432/postgres
do $$
begin
  if not exists (select 1 from pg_roles where rolname = 'portal_app') then
    create role portal_app with login;
  end if;
end
$$;

-- 2) Schema usage only — NO create privilege, so portal_app cannot run DDL.
grant usage on schema public to portal_app;

-- 3) Read-only on the proposal tool's drafts (the proposal content the portal
--    shows the customer). RLS is enabled on drafts, so a role-scoped SELECT
--    policy is required for portal_app to see rows. This policy applies ONLY to
--    portal_app and does not change access for any other role.
grant select on public.drafts to portal_app;
drop policy if exists portal_app_read_drafts on public.drafts;
create policy portal_app_read_drafts on public.drafts
  for select to portal_app using (true);

-- 3b) Read-only on draft_revisions — the snapshot of the estimate as it was SENT.
--     The customer's proposal page, its PDF and the approval check all read the
--     pinned revision rather than the live draft, so without this grant a pinned
--     proposal silently falls back to live data and mid-edit changes become visible
--     to the customer again. Also owned by the proposal tool (its
--     supabase_schema.sql creates the table); same role-scoped policy as drafts.
grant select on public.draft_revisions to portal_app;
drop policy if exists portal_app_read_draft_revisions on public.draft_revisions;
create policy portal_app_read_draft_revisions on public.draft_revisions
  for select to portal_app using (true);

-- 4) Full DML on the portal's own tables, plus row policies so the RLS enabled
--    in schema.sql admits portal_app to its own tables while still denying the
--    anon/public REST role.
grant select, insert, update, delete on
  public.portal_proposals, public.portal_questions, public.portal_approvals,
  public.portal_login_codes, public.portal_sessions, public.portal_deposits,
  public.portal_proposal_recipients
  to portal_app;

drop policy if exists portal_app_rw on public.portal_proposals;
create policy portal_app_rw on public.portal_proposals   for all to portal_app using (true) with check (true);
drop policy if exists portal_app_rw on public.portal_questions;
create policy portal_app_rw on public.portal_questions   for all to portal_app using (true) with check (true);
drop policy if exists portal_app_rw on public.portal_approvals;
create policy portal_app_rw on public.portal_approvals   for all to portal_app using (true) with check (true);
drop policy if exists portal_app_rw on public.portal_login_codes;
create policy portal_app_rw on public.portal_login_codes for all to portal_app using (true) with check (true);
drop policy if exists portal_app_rw on public.portal_sessions;
create policy portal_app_rw on public.portal_sessions    for all to portal_app using (true) with check (true);
drop policy if exists portal_app_rw on public.portal_deposits;
create policy portal_app_rw on public.portal_deposits    for all to portal_app using (true) with check (true);
drop policy if exists portal_app_rw on public.portal_proposal_recipients;
create policy portal_app_rw on public.portal_proposal_recipients for all to portal_app using (true) with check (true);

-- V1 revamp: configurable team-notify recipients (portal-owned).
grant select, insert, update, delete on public.portal_notify_recipients to portal_app;
drop policy if exists portal_app_rw on public.portal_notify_recipients;
create policy portal_app_rw on public.portal_notify_recipients for all to portal_app using (true) with check (true);

-- Notification Sending: per-project notify overrides (portal-owned). The POLICY is
-- required — RLS is enabled in schema.sql, so grants without a policy = default-deny.
grant select, insert, update, delete on public.portal_notify_overrides to portal_app;
drop policy if exists portal_app_rw on public.portal_notify_overrides;
create policy portal_app_rw on public.portal_notify_overrides for all to portal_app using (true) with check (true);

-- V1 revamp: project contacts collected after the deposit (portal-owned).
grant select, insert, update, delete on public.portal_contacts to portal_app;
drop policy if exists portal_app_rw on public.portal_contacts;
create policy portal_app_rw on public.portal_contacts for all to portal_app using (true) with check (true);

-- Customer notification bell: per-(reader, proposal) last-seen markers.
-- RLS is enabled in schema.sql, so the POLICY is required — grants alone are
-- default-deny.
grant select, insert, update, delete on public.portal_read_state to portal_app;
drop policy if exists portal_app_rw on public.portal_read_state;
create policy portal_app_rw on public.portal_read_state for all to portal_app using (true) with check (true);

-- Deposit invoice numbering: portal_app must be able to call nextval() when it
-- issues an invoice number. A sequence needs its OWN grant — the table grants
-- above do not cover it, and without this the first invoice fails with
-- "permission denied for sequence portal_invoice_seq".
grant usage, select on sequence public.portal_invoice_seq to portal_app;

-- NOTE: portal_app is deliberately granted NOTHING on public.events or
-- public.profiles, and only SELECT (no write) on public.drafts. Do not widen.

-- 3c) Proposal Follow-Up System: the activity log (portal-owned). RLS is enabled in
--     schema.sql, so grants alone are default-deny — the policy is required.
--     Without this the follow-up worker cannot reserve a send, which means it would
--     either re-nag customers on every tick or stop entirely.
grant select, insert, update, delete on public.portal_followups to portal_app;
drop policy if exists portal_app_rw_followups on public.portal_followups;
create policy portal_app_rw_followups on public.portal_followups
  for all to portal_app using (true) with check (true);

-- 3d) Per-recipient view records (portal-owned). RLS is enabled in schema.sql, so grants alone
--     are default-deny — the policy is required. Without it the table reads as empty on prod and
--     the CRM reports nobody has opened a proposal everybody has, while staging (broad role)
--     looks correct. Mirrored here as well as in schema.sql because prod applies this file by
--     hand as the owner; portal_app cannot GRANT to itself.
grant select, insert, update, delete on public.portal_proposal_views to portal_app;
drop policy if exists portal_app_rw on public.portal_proposal_views;
create policy portal_app_rw on public.portal_proposal_views
  for all to portal_app using (true) with check (true);

-- 3e) E-signature: the built signed contract (portal-owned). RLS is enabled in schema.sql, so
--     grants alone are default-deny -- the POLICY is required. Without it prod would store no
--     signed contract at all while staging (broad role) looked correct, and the customer's
--     /signed-contract.pdf would rebuild from the proposal tool on every single download,
--     which is a LibreOffice pass per click.
--
--     NOT APPLIED TO PRODUCTION AS OF 2026-09-18. Kept here so this file stays the reproducible
--     truth about the prod posture for when the prod DDL is approved; the columns and table it
--     references live in schema.sql and have so far been applied to STAGING only. Applying this
--     before the schema.sql half will fail on a table that does not exist yet -- run the
--     portal_approvals ALTERs and the portal_signed_contracts CREATE first, as the owner role.
grant select, insert, update, delete on public.portal_signed_contracts to portal_app;
drop policy if exists portal_app_rw on public.portal_signed_contracts;
create policy portal_app_rw on public.portal_signed_contracts
  for all to portal_app using (true) with check (true);

-- 3f) Approving several proposals at once (2026-10-31): who opened which document, at which
--     revision. RLS is enabled in schema.sql, so the POLICY is required, as for 3e. Apply the
--     schema.sql CREATE (portal_document_opens) and ALTER (portal_approvals.batch) first.
grant select, insert, update, delete on public.portal_document_opens to portal_app;
drop policy if exists portal_app_rw on public.portal_document_opens;
create policy portal_app_rw on public.portal_document_opens
  for all to portal_app using (true) with check (true);

-- 3g) The staff-event outbox and the held-email queue (2026-12-21, #974 on the proposal tool).
--     RLS is enabled in schema.sql, so the POLICY is required, as for 3e. Without it every
--     staff_events.record() on prod fails quietly (it never raises), the tool's bell hears nothing
--     from the portal, and the queue #976 holds night-time emails in stays empty. Apply the
--     schema.sql CREATEs (portal_staff_events, portal_held_emails) first. Both ids are identity
--     columns, which need no sequence grant.
grant select, insert, update, delete on public.portal_staff_events to portal_app;
drop policy if exists portal_app_rw on public.portal_staff_events;
create policy portal_app_rw on public.portal_staff_events
  for all to portal_app using (true) with check (true);
grant select, insert, update, delete on public.portal_held_emails to portal_app;
drop policy if exists portal_app_rw on public.portal_held_emails;
create policy portal_app_rw on public.portal_held_emails
  for all to portal_app using (true) with check (true);
