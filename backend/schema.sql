-- Treadwell Customer Proposal Portal — portal-owned tables.
--
-- These live in the SAME database as the proposal tool's `drafts` table (one
-- source of truth). This file is safe to run against prod: it only creates the
-- portal_* tables (it never touches `drafts`). Idempotent.

-- A published proposal — the customer-facing record for one drafts row.
create table if not exists public.portal_proposals (
  proposal_id     text primary key,                 -- = drafts.id
  token           text not null unique,             -- unguessable URL token
  customer_email  text not null,
  customer_name   text,
  project_name    text,
  pdf_path        text,                             -- Supabase Storage path / URL of the official PDF
  proposal_status text not null default 'sent'      check (proposal_status in ('sent','viewed','approved')),
  deposit_status  text not null default 'pending'   check (deposit_status  in ('pending','submitted','received')),
  schedule_status text not null default 'pending'   check (schedule_status in ('pending','scheduled')),
  approved_total  numeric,
  approved_option text,
  approved_name   text,
  approved_title  text,
  approved_date   date,
  published_by    text,
  created_at      timestamptz not null default now(),
  viewed_at       timestamptz,
  approved_at     timestamptz,
  updated_at      timestamptz not null default now()
);

-- The Q&A thread for a proposal (customer asks; staff answers from the admin tool).
create table if not exists public.portal_questions (
  id           bigint generated always as identity primary key,
  proposal_id  text not null references public.portal_proposals(proposal_id) on delete cascade,
  author_kind  text not null check (author_kind in ('customer','staff')),
  author_email text,
  body         text not null,
  created_at   timestamptz not null default now(),
  notified_at  timestamptz
);
create index if not exists portal_questions_proposal_idx on public.portal_questions(proposal_id, created_at);

-- The approval capture (signed acceptance).
create table if not exists public.portal_approvals (
  id           bigint generated always as identity primary key,
  proposal_id  text not null references public.portal_proposals(proposal_id) on delete cascade,
  name         text not null,
  title        text,
  approved_date date,
  total        numeric,
  option_label text,
  signed_at    timestamptz not null default now(),
  ip           text,
  approver_email text                               -- which verified recipient clicked Approve
);

-- Email one-time codes (customer auth) — keyed by EMAIL (account login, not
-- per-proposal). One active code per email.
create table if not exists public.portal_login_codes (
  email        text primary key,
  code_hash    text not null,
  expires_at   timestamptz not null,
  attempts     int not null default 0,
  created_at   timestamptz not null default now()
);

-- Issued customer sessions — EMAIL-scoped (grants access to every proposal on
-- that email). Opaque cookie -> this row; revocable.
create table if not exists public.portal_sessions (
  session_token text primary key,
  email         text not null,
  expires_at    timestamptz not null,
  created_at    timestamptz not null default now()
);
create index if not exists portal_sessions_email_idx on public.portal_sessions(email);
create index if not exists portal_proposals_email_idx on public.portal_proposals(lower(customer_email));

-- Deposit intake. masked_ref = last-4 display value (derived server-side). Full
-- customer ACH routing/account numbers live in routing_number/account_number (added
-- in the V1 alter block below) so Treadwell can initiate the debit. Since the
-- 2026-09-29 encrypt-at-rest change (bank_crypto.py) both columns hold
-- `enc:v1:<fernet token>`, not plaintext -- see routing_masked below. The one
-- reader that decrypts them is the SERVICE_TOKEN-gated POST
-- /api/admin/deposit/{id}/reveal; every other reader, including the staff drawer
-- (GET /api/admin/proposal/{id}) and the team-notify email, sees masked_ref /
-- routing_masked only.
create table if not exists public.portal_deposits (
  id            bigint generated always as identity primary key,
  proposal_id   text not null references public.portal_proposals(proposal_id) on delete cascade,
  method        text not null check (method in ('ach','check')),
  account_name  text,
  bank_name     text,
  masked_ref    text,                              -- e.g. "••••6789" — last 4 only
  note          text,
  submitted_at  timestamptz not null default now()
);

-- Every email allowed to access a proposal — INCLUDES the primary customer_email.
-- Reconciled on each publish (see admin_publish). Backfilled below so existing
-- proposals keep working. This is what lets a proposal be sent to (and opened +
-- approved by) more than one person; auth lookups union this with customer_email.
create table if not exists public.portal_proposal_recipients (
  id           bigint generated always as identity primary key,
  proposal_id  text not null references public.portal_proposals(proposal_id) on delete cascade,
  email        text not null,
  added_by     text,
  added_at     timestamptz not null default now()
);
create unique index if not exists portal_recipients_unique_idx
  on public.portal_proposal_recipients (proposal_id, lower(email));
create index if not exists portal_recipients_email_idx
  on public.portal_proposal_recipients (lower(email));

-- Audit which verified email approved (approvals predate multi-recipient; add for
-- existing DBs — the create-table above already has it for fresh installs).
alter table public.portal_approvals add column if not exists approver_email text;

-- Backfill: every existing proposal's primary contact is a recipient. Idempotent
-- (the unique index makes the ON CONFLICT a no-op on re-run / staging reboot).
insert into public.portal_proposal_recipients (proposal_id, email)
select proposal_id, lower(customer_email) from public.portal_proposals
on conflict do nothing;

-- ── V1 revamp: unified chat thread + configurable team-notify recipients ──────
-- portal_questions becomes the single chat thread. msg_type distinguishes plain
-- customer/staff text from system-generated cards; meta carries per-type payload
-- (e.g. a deposit_request's amount). Existing rows default to 'text', so the
-- current thread is unchanged. System/card rows use author_kind='staff' (the
-- author_kind check has no 'system' value — msg_type is the real discriminator).
alter table public.portal_questions add column if not exists msg_type text not null default 'text'
  check (msg_type in ('text','proposal_card','deposit_request','system','deposit_submitted'));
alter table public.portal_questions add column if not exists meta jsonb;

-- Backfill one proposal_card per published proposal so existing threads open with
-- the proposal card at the top (created_at = the proposal's, so it sorts first).
-- Idempotent via the not-exists guard.
insert into public.portal_questions (proposal_id, author_kind, body, msg_type, created_at)
select p.proposal_id, 'staff', 'Your proposal is ready to review.', 'proposal_card', p.created_at
from public.portal_proposals p
where not exists (
  select 1 from public.portal_questions q
  where q.proposal_id = p.proposal_id and q.msg_type = 'proposal_card'
);

-- Configurable internal notification recipients (question / approval / deposit
-- alerts). Net-new: previously env-only. notify_team reads this and falls back to
-- the env lists when empty. Seeded ONLY when the table has never held rows (a
-- not-exists guard, NOT on-conflict) so staff deletions survive a boot re-run.
create table if not exists public.portal_notify_recipients (
  id         bigint generated always as identity primary key,
  email      text not null,
  kind       text not null default 'general' check (kind in ('general','deposit')),
  enabled    boolean not null default true,   -- green (receives portal notifs) / gray (off)
  added_by   text,
  created_at timestamptz not null default now()
);
-- Existing installs: add the on/off toggle column (the create-table above is a
-- no-op there). Governs whether a roster member actually receives notifications.
alter table public.portal_notify_recipients add column if not exists enabled boolean not null default true;
create unique index if not exists portal_notify_recipients_unique_idx
  on public.portal_notify_recipients (kind, lower(email));
insert into public.portal_notify_recipients (email, kind)
select v.email, 'general'
from (values ('hanz@wetreadwell.com'), ('will@wetreadwell.com')) as v(email)
where not exists (select 1 from public.portal_notify_recipients);

-- 2026-08-21: `kind` widens from ('general','deposit') to the NINE CRM STEPS, so the roster can
-- say who hears about each moment instead of only "everything" or "the money". The column was
-- already text — the only structural change is the CHECK constraint, and it is purely additive.
--
-- Hanz asked whether Kylene is toggled on for approval. She is not: she sits on the deposit
-- bucket, and approval only LOOKS connected because it leads to a deposit request. Seven of the
-- nine notify_team() call sites named no kind at all, so every other moment shared one list.
--
-- 'general' STAYS, and is not a step. It is the FLOOR every step resolves on top of, so a step
-- nobody has configured still reaches the team. A step row that is switched OFF suppresses that
-- one moment for that one person and beats the floor — see email_sender.resolve_notify_recipients.
--
-- 'deposit' stays LEGAL as a legacy value: kylene@ is live as one of these rows, and the resolver
-- fans it out to both money steps so nothing stops reaching her whichever order code and schema
-- land in. The migration below converts the ENABLED ones and leaves the dormant ones inert,
-- and nothing writes the value afterwards either way.
--
-- WRITTEN AS PLAIN STATEMENTS, not a `do $$ ... $$` block, for the reason spelled out further
-- down this file (see the deposit_status / msg_type re-adds): run_script() strips `--` comments
-- and SPLITS THIS FILE ON ';', so a dollar-quoted body is torn into fragments and the first of
-- them ('do $$ declare c record') is a syntax error. psycopg rolls the transaction back on it, so
-- NOTHING in schema.sql applies -- not the widened CHECK, not cleanup_expired, and not a single
-- table on a fresh local DB -- and main.py's startup swallows the whole thing as one log line.
-- APPLY_SCHEMA_ON_BOOT defaults true for every non-production ENVIRONMENT and
-- docker-compose.staging.yml sets ENVIRONMENT=staging, so that is the next staging deploy.
--
-- THE CONSTRAINT NAME. Postgres auto-names a column-level check `<table>_<column>_check`, so the
-- inline `check (kind in ('general','deposit'))` declared with the table above is
-- portal_notify_recipients_kind_check. Not assumed -- confirmed by precedent on THIS database:
-- portal_proposals.deposit_status and portal_questions.msg_type are inline column checks of
-- exactly the same shape, are dropped below by that same auto-name, and both re-adds are live
-- (prod accepts deposit_status 'submitted' and 'received', which the original narrow check
-- rejected, so the drop found its target). Postgres only deviates from the convention when the
-- name is already taken, and this table has one check constraint and one column that could
-- produce it. A miss would leave the old constraint standing and reject every step row -- which
-- is why the delete further down is guarded on the copy having landed rather than on this.
alter table public.portal_notify_recipients
  drop constraint if exists portal_notify_recipients_kind_check;
alter table public.portal_notify_recipients
  add constraint portal_notify_recipients_kind_check
  check (kind in ('general','deposit','sent','viewed','question','status_change','approved',
                  'deposit_submitted','deposit_received','contacts','feedback'));

-- Convert each legacy 'deposit' row into the two money-step rows it always meant, then retire it.
--
-- ONLY THE ENABLED ONES. Adding a recipient has ALWAYS created the row switched OFF, so a
-- disabled legacy row means "an address somebody typed into the Deposit-alerts card and never
-- turned green" -- merely not on the deposit list. Under the new vocabulary an OFF step row means
-- something that did not exist when these rows were written: suppress this person from this
-- moment, beating the general floor. Copying `enabled` verbatim would therefore bake one dormant
-- row into two permanent suppressions. Measured on rows [hanz general on, will general on, hanz
-- kind='deposit' enabled=false]: HEAD resolved deposit to ['hanz','will'], and with the step code
-- deposit_submitted and deposit_received both resolved to ['will'] alone. Hanz, silently dropped
-- from both deposit emails with nobody touching anything.
-- email_sender._resolve_notify skips a disabled legacy row for the same reason, so the two halves
-- agree whichever order code and schema land in. The dormant row is left standing rather than
-- deleted: it is inert (nothing resolves it, and the grid does not draw it), and inert is
-- reversible where deleted is not.
insert into public.portal_notify_recipients (email, kind, enabled, added_by)
select r.email, s.step, r.enabled, r.added_by
  from public.portal_notify_recipients r
 cross join (values ('deposit_submitted'), ('deposit_received')) as s(step)
 where r.kind = 'deposit' and r.enabled
on conflict (kind, lower(email)) do nothing;
-- THE DELETE IS GUARDED ON THE COPY HAVING LANDED, per address, rather than run unconditionally.
-- Inside run_script the whole file is one transaction, so a failure would roll the delete back
-- with everything else -- but the PRODUCTION path is out of band (portal_app has no DDL rights;
-- an owner applies this by hand), and psql without ON_ERROR_STOP carries on past a failed
-- statement. So if the widening above failed for any reason, the insert would fail the old narrow
-- CHECK and an unguarded delete would still run, destroying the only record of who was on the
-- deposit list with nothing left to rebuild it from. Idempotent: on a second run the enabled rows
-- are already gone and the disabled ones never match the guard.
delete from public.portal_notify_recipients d
 where d.kind = 'deposit'
   and exists (select 1 from public.portal_notify_recipients s
                where s.kind = 'deposit_submitted' and lower(s.email) = lower(d.email))
   and exists (select 1 from public.portal_notify_recipients v
                where v.kind = 'deposit_received' and lower(v.email) = lower(d.email));

-- Per-project notification overrides: assign an extra person to ONE project's
-- notifications ('add'), or let someone opt OUT of one project ('mute'). Applied
-- on top of the enabled roster at send time (mute wins over add). Mirrors
-- portal_proposal_recipients (the customer-side per-project scoping table).
create table if not exists public.portal_notify_overrides (
  id           bigint generated always as identity primary key,
  proposal_id  text not null references public.portal_proposals(proposal_id) on delete cascade,
  email        text not null,
  mode         text not null check (mode in ('add','mute')),
  created_at   timestamptz not null default now()
);
create unique index if not exists portal_notify_overrides_unique_idx
  on public.portal_notify_overrides (proposal_id, lower(email));

-- ── V1 revamp: multi-select pricing → summed approval + 25% deposit ───────────
-- A customer may now approve MULTIPLE published options. approved_options holds
-- the selected label list (jsonb) and approved_total their server-computed sum.
-- approved_option (text) is kept as a denormalized ", "-joined summary so every
-- existing consumer (customer banner, staff drawer, board) keeps working.
-- deposit_amount is the auto-calc (25% of approved_total). Pre-revamp rows have
-- approved_options null → single-option fallback everywhere.
alter table public.portal_proposals add column if not exists approved_options jsonb;
alter table public.portal_proposals add column if not exists deposit_amount numeric;
alter table public.portal_proposals add column if not exists deposit_requested_at timestamptz;
alter table public.portal_approvals add column if not exists options jsonb;

-- Inbound email capture: one chat row per received email (meta.email_id is the
-- Resend received-email id). Partial unique index = idempotency backstop for
-- concurrent webhook retries; the handler also checks before inserting.
create unique index if not exists portal_questions_email_uidx
  on public.portal_questions ((meta->>'email_id'))
  where meta->>'email_id' is not null;

-- Deposit confirmation (customer-push bank transfer): when the customer tells us
-- they've sent the transfer, capture the date they sent it and an optional bank
-- trace/confirmation number to help staff match it on the statement.
alter table public.portal_deposits add column if not exists sent_date date;
alter table public.portal_deposits add column if not exists trace_ref text;

-- Self-recorded transfer: the customer types WHERE they sent the deposit (the
-- destination account details) so staff can reconcile it. No pre-configured
-- Treadwell bank details live in the app anymore.
alter table public.portal_deposits add column if not exists sent_to_beneficiary text;
alter table public.portal_deposits add column if not exists sent_to_bank text;
alter table public.portal_deposits add column if not exists sent_to_routing text;
alter table public.portal_deposits add column if not exists sent_to_account text;

-- Pay-by-check: the customer records the check number off the cheque they mailed
-- (we never ask for the MICR routing/account — staff read those off the physical
-- cheque on arrival). `account_name` reuse = the name printed on the check.
alter table public.portal_deposits add column if not exists check_number text;

-- ACH debit intake (V1): the customer's OWN routing + account numbers, collected so
-- Treadwell can initiate the deposit debit. ENCRYPTED AT REST since 2026-09-29 (both
-- columns hold `enc:v1:<fernet token>`, written by bank_crypto.py); decryptable only
-- through the SERVICE_TOKEN-gated POST /api/admin/deposit/{id}/reveal (masked
-- everywhere else -- see routing_masked below and the comment on this table above).
-- A row written before that date is still plaintext until
-- scripts/encrypt_bank_numbers.py --apply has been run against it.
alter table public.portal_deposits add column if not exists routing_number text;
alter table public.portal_deposits add column if not exists account_number text;
-- Account type the customer selected on the ACH form: 'checking' or 'savings'.
alter table public.portal_deposits add column if not exists account_type text;
-- Masked routing display value, the routing-number twin of masked_ref above -- e.g.
-- "••••0021". Derived server-side from the PLAINTEXT digits before they are ever
-- encrypted, same as masked_ref; the drawer and the team email read this and
-- masked_ref, never the encrypted columns.
alter table public.portal_deposits add column if not exists routing_masked text;

-- ── Deposit 'submitted' state (customer has paid; staff have not verified yet) ─
-- Without this the board could not tell "approved, nothing paid" from "customer
-- sent us their money and is waiting" — both read 'pending'.
--
-- The create-table / add-column statements above already carry the widened checks,
-- but they are no-ops on an existing table, so re-add the constraints explicitly.
-- The names are Postgres' auto-generated ones for a column-level check
-- (<table>_<column>_check), which is how both were originally created. Written as
-- plain statements, NOT a `do $$ … $$` block: run_script() splits this file on ';'
-- and a dollar-quoted body would be torn in half. Idempotent (drop-if-exists first);
-- every existing value is still legal, so the re-validation passes.
alter table public.portal_proposals drop constraint if exists portal_proposals_deposit_status_check;
alter table public.portal_proposals add constraint portal_proposals_deposit_status_check
  check (deposit_status in ('pending','submitted','received'));
alter table public.portal_questions drop constraint if exists portal_questions_msg_type_check;
alter table public.portal_questions add constraint portal_questions_msg_type_check
  check (msg_type in ('text','proposal_card','deposit_request','system','deposit_submitted'));

-- ── V1 revamp: contact collection (tracker step between Deposit and Schedule) ──
-- After the deposit, the customer supplies project contacts (primary required,
-- plus optional accounts-payable / billing). contacts_status gates the new
-- 4-step tracker (Proposal → Deposit → Contact info → Schedule).
alter table public.portal_proposals add column if not exists contacts_status text
  not null default 'pending' check (contacts_status in ('pending','received'));
create table if not exists public.portal_contacts (
  id           bigint generated always as identity primary key,
  proposal_id  text not null references public.portal_proposals(proposal_id) on delete cascade,
  role         text not null default 'other' check (role in ('primary','accounts_payable','other')),
  name         text not null,
  email        text,
  phone        text,
  label        text,
  submitted_by text,
  created_at   timestamptz not null default now()
);
create index if not exists portal_contacts_proposal_idx on public.portal_contacts(proposal_id);

-- ── Deposit invoice ───────────────────────────────────────────────────────────
-- The deposit request is a real invoice document (generated on demand from these
-- columns — no blob is stored). The NUMBER is issued once from a sequence and then
-- frozen, so re-sending or re-approving can never show the customer a second
-- invoice number for the same deposit.
create sequence if not exists public.portal_invoice_seq start 1001;
alter table public.portal_proposals add column if not exists deposit_invoice_no text;
alter table public.portal_proposals add column if not exists deposit_invoice_issued_at timestamptz;

-- ── Deposit required? ─────────────────────────────────────────────────────────
-- Staff tick "Require deposit" on the Files page before sending. Direct-customer
-- work defaults to requiring one; GC work usually does not, but the box is free to
-- toggle either way for edge cases. FALSE means the approval automation issues no
-- invoice and the customer never sees a Deposit step.
--
-- Default TRUE, so every row that existed before this column keeps today's
-- behaviour, and a publish from an older proposal tool (which sends no flag) is
-- indistinguishable from today.
alter table public.portal_proposals add column if not exists deposit_required boolean not null default true;

-- ── Which revision the customer was actually SENT ─────────────────────────────
-- Points at a public.draft_revisions row (owned by the proposal tool). The
-- proposal page and its PDF used to render LIVE from drafts.data, which meant any
-- mid-edit save silently rewrote a proposal somebody had already received — and
-- after approval, the numbers they had agreed to. Pinning to the snapshot that was
-- sent makes "what they approved" and "what they saw" provably the same document.
--
-- NULL = published before revisions existed → fall back to live drafts.data, i.e.
-- exactly today's behaviour. Self-heals on that project's next send.
alter table public.portal_proposals add column if not exists current_revision_no int;

-- ── Customer read state (notification bell) ───────────────────────────────────
-- Per (reader, proposal), NOT per session: sessions expire and are replaced, so a
-- re-login would reset the marker. Keyed on email like portal_proposal_recipients,
-- so two people on one proposal each keep their own unread count. Deliberately
-- per-customer — a shared marker would leak one customer's read state to another.
create table if not exists public.portal_read_state (
  email        text not null,
  proposal_id  text not null references public.portal_proposals(proposal_id) on delete cascade,
  last_seen_at timestamptz not null default now(),
  updated_at   timestamptz not null default now()
);
create unique index if not exists portal_read_state_unique_idx
  on public.portal_read_state (lower(email), proposal_id);
create index if not exists portal_read_state_email_idx
  on public.portal_read_state (lower(email));

-- ── Row Level Security ────────────────────────────────────────────────────────
-- Enable RLS on every portal_* table so they are NOT exposed through the public
-- (anon) REST API of the shared database. Idempotent: ENABLE on an already-
-- enabled table is a no-op. The portal's backend is unaffected because it
-- connects either as the table owner (local/staging — owners bypass RLS) or as a
-- least-privilege role with explicit policies (prod — see security_prod.sql);
-- only the anon/public API path is denied. Matches drafts/events/profiles, which
-- already have RLS enabled.
alter table public.portal_proposals   enable row level security;
alter table public.portal_questions   enable row level security;
alter table public.portal_approvals   enable row level security;
alter table public.portal_login_codes enable row level security;
alter table public.portal_sessions    enable row level security;
alter table public.portal_deposits    enable row level security;
alter table public.portal_proposal_recipients enable row level security;
alter table public.portal_notify_recipients enable row level security;
alter table public.portal_notify_overrides enable row level security;
alter table public.portal_contacts enable row level security;
alter table public.portal_read_state enable row level security;

-- ── Proposal Follow-Up System ─────────────────────────────────────────────────
-- The CRM as a virtual sales coordinator: chase every sent proposal on a cadence,
-- let the customer say "delayed" or "not moving forward" instead of going silent,
-- and point each estimator at the handful worth a personal call.
--
-- Assignment lives on the proposal row. The proposal tool requires it at publish,
-- so it is coalesced ahead of drafts.owner_email everywhere the board reads an
-- estimator.
alter table public.portal_proposals add column if not exists assigned_estimator text;

-- NULL = this proposal is not automated. Stamped now() on EVERY publish, so it is
-- both the enrolment marker AND the "sent" cadence anchor. created_at cannot
-- anchor it: a re-publish never moves created_at, so a revision would inherit the
-- original send's clock and fire its reminders immediately.
alter table public.portal_proposals add column if not exists followup_enrolled_at timestamptz;
-- An estimator deliberately removed this proposal from automation. Sticky across
-- re-publishes: a revision send must not silently undo a human's decision.
alter table public.portal_proposals add column if not exists followup_disabled_at timestamptz;
-- The customer asked for time. Automation sleeps until this date (Chicago).
alter table public.portal_proposals add column if not exists followup_paused_until date;
-- Closed-Lost detail; the stage itself is proposal_status below.
alter table public.portal_proposals add column if not exists closed_lost_reason text;
alter table public.portal_proposals add column if not exists closed_at timestamptz;
-- First view of the CURRENT send cycle. viewed_at coalesces (first view EVER, which
-- the board wants), so after a revision it cannot anchor the viewed-track
-- reminders. Set by mark_viewed on the sent->viewed transition; nulled each publish.
alter table public.portal_proposals add column if not exists cycle_viewed_at timestamptz;

-- Stage timestamps. The board sorts each column by its OWN date, and these
-- milestones were previously status flips with no time recorded, so "Deposit
-- received, most recent first" was unanswerable.
alter table public.portal_proposals add column if not exists last_viewed_at timestamptz;
-- Somebody followed the link in the notification email. DELIBERATELY separate from the
-- viewed_* columns and from proposal_status.
--
-- A click is a weaker fact than a view: Outlook SafeLinks and mail scanners follow links
-- without a human reading anything, and the landing page serves before any login. Writing it
-- into proposal_status='viewed' would also move cycle_viewed_at, which is the anchor
-- followup_rules.py uses to switch a customer from the not-opened reminder track to the
-- opened one — so a scanner could silently change which emails a customer receives. These two
-- columns let the board say "the email got through" without claiming anybody read the bid.
alter table public.portal_proposals add column if not exists link_clicked_at timestamptz;
alter table public.portal_proposals add column if not exists last_link_clicked_at timestamptz;
-- When the LATEST send went out. created_at records the first one and never moves, so without
-- this a re-sent proposal re-enters the board's Sent column still showing the original date.
alter table public.portal_proposals add column if not exists last_sent_at timestamptz;
alter table public.portal_proposals add column if not exists deposit_submitted_at timestamptz;
alter table public.portal_proposals add column if not exists deposit_received_at timestamptz;
alter table public.portal_proposals add column if not exists contacts_received_at timestamptz;
alter table public.portal_proposals add column if not exists scheduled_at timestamptz;

-- Closed-Lost is a terminal pipeline stage, not a parallel flag: proposal_status is
-- the single source of stage truth for the board, the drawer and the customer
-- badge, and a second column would force every consumer to consult both.
alter table public.portal_proposals drop constraint if exists portal_proposals_proposal_status_check;
alter table public.portal_proposals add constraint portal_proposals_proposal_status_check
  check (proposal_status in ('sent','viewed','approved','closed_lost'));

-- The customer's project-status answer posts a customer-authored chat row, so it
-- reaches the staff bell the same way a submitted deposit does.
alter table public.portal_questions drop constraint if exists portal_questions_msg_type_check;
alter table public.portal_questions add constraint portal_questions_msg_type_check
  check (msg_type in ('text','proposal_card','deposit_request','system','deposit_submitted','status_update'));

-- Follow-up activity: automated sends, the estimator's own logged outreach, and the
-- customer's status answers. The daily digest reads "time since last estimator
-- follow-up" from the staff_* kinds, and suppresses anything already actioned.
create table if not exists public.portal_followups (
  id           bigint generated always as identity primary key,
  proposal_id  text not null references public.portal_proposals(proposal_id) on delete cascade,
  kind         text not null check (kind in
                 ('auto_email','staff_call','staff_email','staff_text','staff_note','customer_status')),
  detail       jsonb,
  created_by   text,
  created_at   timestamptz not null default now()
);
create index if not exists portal_followups_proposal_idx
  on public.portal_followups (proposal_id, created_at desc);
-- THE dedupe for automated sends: one email per (proposal, rule occurrence),
-- enforced by the database rather than by application bookkeeping. The worker
-- reserves a row before sending, so a crashed tick, a container restart, or two
-- overlapping containers during a deploy cannot double-nag a customer.
--
-- 2026-10-23: that index (portal_followups_rule_uidx, kind = 'auto_email' only) is
-- superseded by portal_followups_rule_v2_uidx in the remind-only section at the end
-- of this file, which covers follow-up tasks with the same key. Its create statement
-- is retired here rather than left in place, or every boot would build it and the
-- later section would drop it again.
alter table public.portal_followups enable row level security;

-- ── Settings ──────────────────────────────────────────────────────────────
-- Key/value JSON, one row per area of the app. Currently one row: 'followups', holding the
-- chase cadence and the wording of the four automated emails (see followup_settings.py).
--
-- A TABLE rather than environment variables because these are edited by staff in the tool, and
-- an env var needs a redeploy and a person with SSH. Key/value rather than a column per setting
-- because the cadence will grow another knob and an ALTER on every one of them is how a settings
-- table becomes something nobody wants to touch.
--
-- Deliberately NOT seeded. followup_settings.merge() lays stored values over the shipped
-- defaults, so an absent row means "the cadence as shipped" and the worker keeps sending exactly
-- as it did before this table existed. That is what makes the DDL safe to apply after the code.
create table if not exists public.portal_settings (
  id          text primary key,
  value       jsonb not null default '{}'::jsonb,
  updated_at  timestamptz not null default now(),
  updated_by  text
);
alter table public.portal_settings enable row level security;
-- RLS on with no grant and no policy reads as "locked down" and is actually broken on PROD only.
-- The portal connects there as portal_app, which is least-privilege and does not bypass RLS, so
-- this table would have returned zero rows: the cadence editor would have shown the shipped
-- defaults and refused every save, right after the DDL was applied. Staging never caught it
-- because it connects as a broad role. Same pair as portal_proposals and portal_questions.
grant select, insert, update, delete on public.portal_settings to portal_app;
drop policy if exists portal_app_rw on public.portal_settings;
create policy portal_app_rw on public.portal_settings
  for all to portal_app using (true) with check (true);

-- ── Who opened it ─────────────────────────────────────────────────────────
-- One row per (proposal, recipient). Hanz, 2026-08-11: "It should then highlight in the CRM who
-- viewed it as well and who replied."
--
-- portal_proposals.viewed_at / last_viewed_at already record that SOMEBODY opened the proposal,
-- and that stays: the customer-facing status is deliberately shared, one status for the whole
-- project. This table is the other question — WHICH of two contacts has actually looked at it,
-- which is the difference between chasing the right person and chasing nobody.
--
-- Recorded from the SESSION, never from anything the client sends: the whole point is that it
-- says who was signed in when the page was fetched.
--
-- The unique index is on lower(email) because a recipient list is typed by hand and
-- "Dana@acme.com" and "dana@acme.com" are one person. Without it the upsert would insert a
-- second row and the CRM would report two of two viewed when one had.
create table if not exists public.portal_proposal_views (
  id              bigint generated always as identity primary key,
  proposal_id     text not null references public.portal_proposals(proposal_id) on delete cascade,
  email           text not null,
  first_viewed_at timestamptz not null default now(),
  last_viewed_at  timestamptz not null default now(),
  view_count      int not null default 1
);
create unique index if not exists portal_proposal_views_unique_idx
  on public.portal_proposal_views (proposal_id, lower(email));
alter table public.portal_proposal_views enable row level security;
-- Grant AND policy, together. RLS on with neither reads as "locked down" and is broken on PROD
-- only: the portal connects there as portal_app, which does not bypass RLS, so every read would
-- return zero rows and every write would fail — while staging, on a broad role, looked fine.
-- Same pair as portal_settings above, and the same mistake that shipped once already.
grant select, insert, update, delete on public.portal_proposal_views to portal_app;
drop policy if exists portal_app_rw on public.portal_proposal_views;
create policy portal_app_rw on public.portal_proposal_views
  for all to portal_app using (true) with check (true);

-- Which contact sent the money. The deposit itself is shared — one deposit per proposal, either
-- contact may pay it — but "we've recorded your check" has to go to the person who actually
-- wrote it, and the CRM has to be able to say who that was after the fact.
alter table public.portal_deposits add column if not exists submitted_by text;

-- Does THIS contact get the automated follow-ups? Hanz, 2026-08-12: "just like the 25% deposit
-- creat a checkbox for each contact if they will be able to receive the automated follow ups or
-- no", and on the project itself "we must have the ability to add or remove COntacts who receive
-- the follow ups".
--
-- Per RECIPIENT rather than per proposal, because the reason to turn it off is usually a person:
-- an accounts-payable address that should get the invoice but not four chasing emails, or a
-- second contact who asked not to be nagged. The proposal-level switch already exists
-- (portal_followups / followup_state) and is untouched — that one stops the cadence entirely.
--
-- DEFAULT TRUE, not null: every recipient that exists today was receiving follow-ups, and the
-- migration must not silently stop chasing a live bid. A row written before this column existed
-- reads as true for the same reason.
alter table public.portal_proposal_recipients add column if not exists followups boolean not null default true;

-- ── customer feedback about the PORTAL ITSELF ─────────────────────────────────
-- Hanz, 2026-08-13: "Here create a Feedback form for the customer of what queries or update
-- they want from this system."
--
-- Deliberately NOT a chat message. A request for a feature belongs to the product, not to a
-- proposal — filing it in the thread would push it at the estimator as if it were a question
-- about their job, and it would be lost the moment that job closed.
--
-- proposal_id is nullable and NOT a foreign key on purpose: feedback can be written from the
-- projects list with no project open, and deleting a proposal must not erase what somebody
-- told us about the software.
create table if not exists public.portal_feedback (
  id           bigint generated always as identity primary key,
  proposal_id  text,
  email        text not null,
  category     text not null check (category in ('question','request','problem','other')),
  body         text not null,
  created_at   timestamptz not null default now()
);
create index if not exists portal_feedback_created_idx
  on public.portal_feedback (created_at desc);
alter table public.portal_feedback enable row level security;
-- Grant AND policy, together — the third time this file has had to say so. RLS on with neither
-- reads as "locked down" and is broken on PROD only, where the portal connects as portal_app and
-- does not bypass RLS: every insert would fail and the customer would be told their feedback did
-- not save, while staging, on a broad role, looked fine.
grant select, insert, update, delete on public.portal_feedback to portal_app;
drop policy if exists portal_app_rw on public.portal_feedback;
create policy portal_app_rw on public.portal_feedback
  for all to portal_app using (true) with check (true);

-- ── deleting a project off the staff board ────────────────────────────────────
-- Hanz, 2026-08-24: "In the proposals tab under the Active Projects create a 'delete project'
-- button", and "make sure there is a confirmation dialog". Two sent test bids could not be taken
-- off the Active Projects board by any control in either app: the Proposals Database's Trash
-- button only trashes the DRAFT, and list_all_portal_proposals deliberately does not filter on
-- that, so the card outlived the project it belonged to.
--
-- REVERSIBLE, which is why this is a timestamp and not a delete. The row keeps every column it
-- had, so restoring is one update and the customer never notices either way: their link reads
-- portal_proposals by TOKEN (get_proposal_by_token) and their document comes off the pinned
-- draft_revisions snapshot, and neither of those is filtered here. Deleting takes a project off
-- OUR board; it does not retract what the customer was sent.
--
-- A HARD delete was the other option and is worse on this table. portal_proposals.proposal_id has
-- no foreign key onto drafts, so nothing cascades from the tool's side, while portal_questions,
-- portal_deposits, portal_approvals, portal_followups and portal_proposal_recipients all cascade
-- FROM here -- one wrong click would take the whole conversation, the approval and the deposit
-- record with it, and none of that is recoverable.
--
-- Nullable with no default, so every existing row reads as live. The readers that must skip a
-- deleted row (list_all_portal_proposals and list_followup_candidates) look this column up
-- through to_jsonb for the reason documented at the top of the first one: prod cannot apply its
-- own DDL, so the code arrives before the ALTER does, and a missing column named directly makes
-- psycopg raise UndefinedColumn -- which would take the board AND the Follow-ups page down over
-- one unapplied statement. An absent jsonb key reads as NULL, which is "not deleted".
alter table public.portal_proposals add column if not exists deleted_at timestamptz;
-- The board reads live rows only, newest first, on a 25s poll. Partial so it indexes exactly the
-- rows that query wants and a deleted project costs it nothing.
create index if not exists portal_proposals_live_idx
  on public.portal_proposals (created_at desc) where deleted_at is null;

-- == E-signature: the approval IS the signed contract (2026-09-18) ============================
--
-- Kyle wants an approval to produce a real signed document rather than a row and an email that
-- names a total. Typed name plus recorded consent, on the federal ESIGN Act (15 U.S.C. 7001) and
-- the Kansas UETA (K.S.A. 16-1601 et seq.); neither needs a drawn signature. See backend/signing.py.
--
-- FIVE COLUMNS ON THE EXISTING APPROVAL ROW, not a new table, because every one of them is a fact
-- ABOUT that approval and there is exactly one approval per signature. portal_approvals already
-- carries the name, title, date, total and IP; what was missing is which consent wording they
-- agreed to, what browser said so, and fingerprints of the two things they were agreeing to.
--
-- ALL NULLABLE. Every approval taken before today has none of this and must keep reading back
-- exactly as it did -- a NOT NULL here would either refuse the migration or invent a consent
-- version for customers who were never shown one.
alter table public.portal_approvals
  add column if not exists consent_version text;
alter table public.portal_approvals
  add column if not exists user_agent text;
-- Which revision of the proposal was on screen. portal_proposals.current_revision_no moves on a
-- re-send, so reading it later would report the CURRENT document rather than the signed one.
alter table public.portal_approvals
  add column if not exists revision_no int;
-- sha256 of the canonical JSON of the pinned draft blob: the prices, options and scope as sent.
alter table public.portal_approvals
  add column if not exists revision_sha256 text;
-- sha256 of the proposal PDF bytes the customer actually had open. Named contract_sha256 rather
-- than proposal_pdf_sha256 because it is the input document the certificate attests to.
alter table public.portal_approvals
  add column if not exists contract_sha256 text;

-- The built document. A SEPARATE TABLE, not a bytea column on portal_approvals, because a
-- multi-megabyte blob on a row that `select *` reads on every staff pipeline poll would drag the
-- whole board across the wire. Nothing selects from here except the two download endpoints.
--
-- Keyed on approval_id: one signed contract per signature, so the primary key IS the relationship
-- and a second build overwrites rather than accumulating. proposal_id is carried as well so the
-- staff/admin endpoint can find it by project without joining back through the approval.
--
-- pdf and built_at are NULLABLE ON PURPOSE. The customer's approval must succeed even when the
-- proposal tool is down or slow, so the row is written unbuilt and the download endpoints build it
-- on first read (main.py _signed_contract_pdf). NULL here means "not built yet", never "failed
-- forever" -- there is no state in which an approval waits on a PDF renderer.
create table if not exists public.portal_signed_contracts (
  approval_id  bigint primary key references public.portal_approvals(id) on delete cascade,
  proposal_id  text not null references public.portal_proposals(proposal_id) on delete cascade,
  pdf          bytea,
  pdf_sha256   text,
  built_at     timestamptz
);
-- The customer's download reads by proposal, not by approval id.
create index if not exists portal_signed_contracts_proposal_idx
  on public.portal_signed_contracts (proposal_id);
-- Same posture as every other portal_* table: owners bypass RLS (local/staging), prod's
-- least-privilege portal_app is admitted by an explicit policy in security_prod.sql.
alter table public.portal_signed_contracts enable row level security;
-- Grant AND policy, together -- the fourth time this file has had to say so, and the guard in
-- test_portal_shell_and_feedback.py caught this one before it shipped. RLS on with neither reads
-- as "locked down" and is broken on PROD only, where the portal connects as portal_app and does
-- not bypass RLS: every signed contract would silently fail to store, so every download would
-- rebuild from scratch through LibreOffice, while staging on a broad role looked perfect.
grant select, insert, update, delete on public.portal_signed_contracts to portal_app;
drop policy if exists portal_app_rw on public.portal_signed_contracts;
create policy portal_app_rw on public.portal_signed_contracts
  for all to portal_app using (true) with check (true);

-- == Approving several proposals at once (2026-10-31) ==========================================
--
-- Hanz: "We must have the ability to also select and approve multiple proposals." On a project
-- priced as several proposals the customer may tick several of them and sign ONCE; each proposal
-- still gets its own approval row, its own signed contract and its own deposit invoice. See
-- main.py api_approve_several.
--
-- WHO OPENED WHICH DOCUMENT, AT WHICH REVISION. The single approve card refuses to sign until the
-- proposal has been opened on that page (app.js proposalWasOpened), a flag that lives in one page
-- load. A combined approval covers proposals that were each opened on THEIR OWN page, so the
-- server has to remember the opening: one row per (proposal, person, revision). revision_no is 0
-- for a proposal that predates revisions, the same 0 the PDF cache keys on, so the unique index
-- never has to compare a NULL. The session decides the email, never a request body.
create table if not exists public.portal_document_opens (
  id              bigint generated always as identity primary key,
  proposal_id     text not null references public.portal_proposals(proposal_id) on delete cascade,
  email           text not null,
  revision_no     int not null default 0,
  first_opened_at timestamptz not null default now(),
  last_opened_at  timestamptz not null default now(),
  open_count      int not null default 1
);
create unique index if not exists portal_document_opens_unique_idx
  on public.portal_document_opens (proposal_id, lower(email), revision_no);
alter table public.portal_document_opens enable row level security;
-- Grant AND policy, together, for the reason portal_proposal_views above gives.
grant select, insert, update, delete on public.portal_document_opens to portal_app;
drop policy if exists portal_app_rw on public.portal_document_opens;
create policy portal_app_rw on public.portal_document_opens
  for all to portal_app using (true) with check (true);

-- THE COMBINED APPROVAL, ON EVERY APPROVAL ROW IT PRODUCED. NULL for every ordinary approval.
-- {batch_id, count, proposals: [{proposal_id, name, total}], consent_sha256}: enough for each
-- contract to stand alone -- it says it was signed together with the others, names them, and
-- lets a later rebuild quote the exact combined consent sentence (signing.COMBINED_CONSENT_VERSION).
-- Only the combined insert (db.approve_batch) names this column, so a database without it refuses
-- a combined approval outright (nothing written) and leaves the single approval untouched.
alter table public.portal_approvals add column if not exists batch jsonb;

-- == Remind-only follow-ups (2026-10-23) ======================================================
--
-- Hanz's decisions: every proposal is REMIND-ONLY (1), including the ones already mid-cadence when
-- this ships (2). A customer reminder coming due no longer emails the customer; it raises a
-- follow-up TASK for the estimator, who sends a reviewed email, logs a call, skips or snoozes. A
-- customer reply puts the full reminder count back (3). The pre-decision nudge cap and the deposit
-- chase cap are separate (5) -- that one is a settings key, not DDL.
--
-- ALL ADDITIVE AND NULLABLE. Every existing row keeps working with NULL in all five columns, which
-- reads as "the global cadence, remind mode, no decision taken yet". No backfill. The code reads the
-- new columns through to_jsonb on the board query and through `select *` in the worker, so it runs
-- on a database that has not had this block yet -- it just cannot raise a task there, because the
-- widened CHECK below is what admits the kind. Written as plain statements (no do-blocks): the boot
-- path's run_script splits this file on semicolons.
--
-- The mode. 'remind' is the only value v1 code handles; 'approve' (send a pre-filled template on a
-- click) and 'auto' (the old automatic ladder) are FUTURE modes, legal here so they need no second
-- migration, and nothing reads or writes them yet. NULL means remind.
alter table public.portal_proposals add column if not exists followup_mode text;
alter table public.portal_proposals drop constraint if exists portal_proposals_followup_mode_check;
alter table public.portal_proposals add constraint portal_proposals_followup_mode_check
  check (followup_mode is null or followup_mode in ('remind','approve','auto'));
-- Stamped on every human decision about a follow-up (send / skip / called / snooze). One of the
-- touches the schedule re-anchors on; the others (customer replies, staff-logged outreach, staff
-- chat messages) are read from portal_questions / portal_followups and need no column.
alter table public.portal_proposals add column if not exists followup_anchor_at timestamptz;
-- The per-proposal schedule. NULL = the global cadence (portal_settings 'followups').
--   followup_next_at        a specific date for the next reminder (a snooze)
--   followup_interval_days  "every N days" for this proposal, and the gap after a touch
--   followup_stop_after     the PRE-DECISION reminder cap for this proposal. It never reaches the
--                           deposit chase, which has its own cap (decision 5)
alter table public.portal_proposals add column if not exists followup_next_at timestamptz;
alter table public.portal_proposals add column if not exists followup_interval_days int;
alter table public.portal_proposals add column if not exists followup_stop_after int;
alter table public.portal_proposals drop constraint if exists portal_proposals_followup_interval_days_check;
alter table public.portal_proposals add constraint portal_proposals_followup_interval_days_check
  check (followup_interval_days is null or followup_interval_days between 1 and 90);
alter table public.portal_proposals drop constraint if exists portal_proposals_followup_stop_after_check;
alter table public.portal_proposals add constraint portal_proposals_followup_stop_after_check
  check (followup_stop_after is null or followup_stop_after between 1 and 60);

-- The task is a ROW IN portal_followups, kind 'followup_task', not a table of its own. Its state
-- (status pending/sending/sent/skipped/called/snoozed/expired, draft {title, body, source}, decided_by,
-- decided_at) lives in `detail`. Same table so it shares the SAME dedupe as the automated emails:
-- a task can never be raised for an occurrence the old ladder already emailed, and a future mode
-- that sends on a click cannot double-send what a task already covered.
--
-- The kind CHECK is the inline column check, so its name is Postgres' auto-name
-- portal_followups_kind_check -- the same convention this file relies on for
-- portal_notify_recipients_kind_check and portal_questions_msg_type_check above.
alter table public.portal_followups drop constraint if exists portal_followups_kind_check;
alter table public.portal_followups add constraint portal_followups_kind_check
  check (kind in ('auto_email','staff_call','staff_email','staff_text','staff_note',
                  'customer_status','followup_task'));
-- The rule-key dedupe, widened to cover both kinds. A NEW index name rather than a drop-and-
-- recreate of the old one, so a reboot that re-runs this file finds it present and does nothing;
-- the old, narrower index is dropped only after the wider one exists. Same predicate style as
-- before, with the new kind OR-ed in.
create unique index if not exists portal_followups_rule_v2_uidx
  on public.portal_followups (proposal_id, (detail->>'rule_key'))
  where kind in ('auto_email','followup_task') and (detail->>'rule_key') is not null;
drop index if exists public.portal_followups_rule_uidx;
-- ONE OPEN TASK PER PROPOSAL PER STAGE, enforced by the database rather than only by the worker:
-- two containers overlapping during a deploy cannot both raise one. Also what the open-task reads
-- (staff bell, board) are served by. OPEN is pending OR sending: the send endpoint claims a task
-- as 'sending' before it emails, and that claim must keep the slot, or a tick mid-send raises a
-- second task and putting the first back after a failed send collides with this index.
--
-- 2026-10-24 (scope groups): keyed on (proposal_id, stage), not proposal_id alone. Approving one
-- scope of a group files ONE "decide what to do with the other scopes" task (stage 'decision') on
-- the approved scope, and that scope still owes its own deposit reminder (stage 'deposit'). With
-- one slot per proposal the decision task would block the deposit chase until somebody decided.
-- A task with no stage is a pre-decision one, as followup_rules.task_stage reads it.
--
-- A NEW index name, created before the narrower predecessor is dropped (the rule_v2 pattern
-- above): a reboot that re-runs this file finds it present and does nothing. The predecessor's
-- create statement (portal_followups_one_open_task_uidx, on proposal_id alone) is retired here
-- rather than left in place, or every boot would build it and the drop below would remove it again.
create unique index if not exists portal_followups_one_open_task_v2_uidx
  on public.portal_followups (proposal_id, (coalesce(detail->>'stage', 'pre')))
  where kind = 'followup_task' and (detail->>'status') in ('pending','sending');
drop index if exists public.portal_followups_one_open_task_uidx;
-- The pending-only predecessor, from the same unreleased change. Dropped AFTER the wider one
-- exists, the rule_v2 pattern above; a no-op on a database that never had it.
drop index if exists public.portal_followups_one_pending_task_uidx;

-- == Scope groups: one project, several separately priced scopes (2026-10-23) ==================
--
-- RJ asked for projects with no single base bid: "Breakroom" polish, "Lab 1" epoxy and "Lab 2"
-- epoxy under one project name, each its OWN proposal the customer approves on its own. Every
-- scope is therefore an ordinary portal_proposals row (its own proposal_id, token, approval,
-- deposit and revisions), and these two columns are the only thing that links them. The board,
-- the customer's list, the combined "all your scopes" email, the approve notice and the follow-up
-- worker read the link; nothing in pricing, documents, signing or deposits does.
--
-- Written from the draft's own blob at publish (`data.scope_group = {id, label}`), never from a
-- request body. NULLABLE with no default: every existing row is ungrouped, and a publish whose
-- draft carries no scope_group writes neither column, so a stored value is never cleared by it.
--
-- Plain additive statements with no grant, so they can be lifted out and hand-applied on staging
-- (where the portal_app grants elsewhere in this file roll the whole boot apply back) and on
-- prod (which never applies this file on boot). The readers that must survive a database without
-- them go through to_jsonb, the same as deleted_at and last_sent_at.
--
-- No column records "the combined email went out". That is a staff_note row in portal_followups
-- with detail.action = 'scope_group_sent' on each scope, claimed under a row lock
-- (db.claim_scope_group_send): no DDL, and it lands in each scope's follow-up history for free.
alter table public.portal_proposals add column if not exists scope_group text;
alter table public.portal_proposals add column if not exists scope_label text;
create index if not exists portal_proposals_scope_group_idx
  on public.portal_proposals (scope_group) where scope_group is not null;

-- == The staff-event outbox (2026-12-21, #974 on the proposal tool, notifications rework) =======
--
-- One row per thing staff need to hear about (staff_events.py), written where it happens, with
-- its actor (customer, staff or system), when it really happened and the people this portal
-- already emailed about it. The proposal tool pulls the rows after its cursor with the service
-- token (GET /api/admin/staff-events) instead of diffing the pipeline against a snapshot, which is
-- what said "Approved" on a staff reopen and "sent" on a restore. `event_key` makes a retry a
-- no-op. No foreign key: a row is history, and outlives the proposal it is about. Rows the tool's
-- cursor passed 30 days ago are deleted (POST /api/admin/staff-events/prune).
--
-- Grant AND policy, together, for the reason portal_proposal_views above gives. This file never
-- applies on staging (the portal_app lines roll the whole apply back there), so the ship step
-- applies these statements by hand, minus the portal_app lines.
create table if not exists public.portal_staff_events (
  id           bigint generated always as identity primary key,
  event_type   text not null,
  proposal_id  text not null,
  occurred_at  timestamptz not null default now(),
  actor_kind   text not null default 'system' check (actor_kind in ('customer','staff','system')),
  actor_email  text,
  detail       jsonb not null default '{}'::jsonb,
  emailed      jsonb not null default '[]'::jsonb,
  event_key    text unique,
  created_at   timestamptz not null default now()
);
create index if not exists portal_staff_events_created_idx
  on public.portal_staff_events (created_at);
alter table public.portal_staff_events enable row level security;
grant select, insert, update, delete on public.portal_staff_events to portal_app;
drop policy if exists portal_app_rw on public.portal_staff_events;
create policy portal_app_rw on public.portal_staff_events
  for all to portal_app using (true) with check (true);

-- == The held-email queue (2026-12-21, for #976 on the proposal tool: quiet hours) ==============
--
-- A staff email that must wait (a Customer's message between 8 PM and 7 AM Central goes out at
-- 7 AM) is kept here, not in memory, so it survives a restart, attachments included (the approval
-- email carries the signed contract): `attachments` is [{"name", "content_b64"}]. Customer emails
-- are never held. Created now with the outbox so both databases take one hand-applied change;
-- the code that fills and drains it ships with #976.
create table if not exists public.portal_held_emails (
  id           bigint generated always as identity primary key,
  step         text not null,
  proposal_id  text,
  to_email     text not null,
  subject      text not null,
  html         text not null,
  reply_to     text,
  headers      jsonb not null default '{}'::jsonb,
  attachments  jsonb not null default '[]'::jsonb,
  hold_until   timestamptz not null,
  sent_at      timestamptz,
  attempts     int not null default 0,
  last_error   text,
  created_at   timestamptz not null default now()
);
create index if not exists portal_held_emails_due_idx
  on public.portal_held_emails (hold_until) where sent_at is null;
alter table public.portal_held_emails enable row level security;
grant select, insert, update, delete on public.portal_held_emails to portal_app;
drop policy if exists portal_app_rw on public.portal_held_emails;
create policy portal_app_rw on public.portal_held_emails
  for all to portal_app using (true) with check (true);
