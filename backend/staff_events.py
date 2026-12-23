"""The staff-event outbox (#974, spec #967 on the proposal tool): one row per thing staff need to
hear about, written where it happens, with who caused it and when it really happened.

The proposal tool's bell used to work out a Customer's steps by DIFFING this portal's pipeline
against a snapshot it kept: a proposal it had not seen before was "sent", a status that moved to
"approved" was an approval. That made it wrong in ways nobody could fix from the snapshot:

  * reopening a Lost proposal that had once been approved put the status back to "approved", and
    the bell said the Customer had approved it again;
  * restoring a deleted proposal brought its row back, and the bell said "Proposal sent";
  * a send that reached nobody, or a scope waiting for its group's combined email, still had a row,
    so the bell said "sent" before any email went out;
  * past 800 proposals the snapshot was capped, and the oldest were announced again every minute.

So each of those moments now writes ONE row here, at the moment it happens, naming its actor
(`customer`, `staff`, `system`) and the people this portal already emailed about it. The tool
pulls the rows with the service token ("events after id N", main.admin_staff_events) and never
diffs anything. A row is never updated; the tool's cursor passes it, and rows the cursor passed
30 days ago are deleted (prune, called by the tool's retention job).

WHAT IS NEVER WRITTEN HERE: an out-of-office reply (it is not the Customer talking to us), the
server's own signed-contract message, and a restore of a deleted proposal (nothing happened to the
Customer). A row's `detail` is plain text for the card; never a bank number, never a token.

BEST-EFFORT BY DESIGN. Every caller is a Customer's request or a staff action that has already
happened. A missing table (the DDL is applied by hand, so for a while one database may not have it)
or a database blip costs the bell one line, logged; it never fails the request that caused it.
`event_key`, when given, is unique: writing the same moment twice (a retry, a webhook redelivery)
is a no-op.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from psycopg.types.json import Jsonb

import db

log = logging.getLogger("portal.staff_events")

TABLE = "public.portal_staff_events"

# Every type this portal writes. The tool maps each one to a bell rule (its own routing table);
# a type it does not know reaches nobody, so a new one is added on purpose in both repos.
TYPES = (
    "proposal_sent",          # a send that reached somebody (a scope group: its combined email)
    "revision_sent",          # a revision that reached somebody
    "proposal_opened",        # the Customer opened the proposal, once per send (a new revision too)
    "proposal_approved",      # one approval, or one proposal of a combined approval
    "proposal_reopened",      # staff put a Lost proposal back in play
    "proposal_lost",          # staff closed it Lost
    "customer_delayed",       # the Customer: "delayed", with how long
    "customer_back_on",       # the Customer: "ready to move forward again"
    "customer_not_moving",    # the Customer: "not moving forward", with the reason
    "deposit_details",        # the Customer sent ACH details or said a check is coming
    "deposit_received",       # staff marked the deposit received
    "deposit_invoice_issued", # the invoice went out: automatic on approval, or a staff resend
    "contacts_received",      # the Customer sent project contacts (every submit)
    "customer_message",       # a Customer question, in chat or by email reply (never an auto-reply)
    "proposal_deleted",       # staff deleted the proposal in the portal
    # #975, chasing: written by the follow-up worker and the publish path.
    "followups_done",         # the estimator's "Follow-ups done" note (the Tell the estimator switch)
    "scope_decision",         # "Decide the other scopes": the first raise and each re-nag
    "approval_cleared",       # a Revision cleared an approval after the deposit was sent or paid
    # #977, failures: what went wrong, so staff hear it on the bell instead of finding out later.
    "delivery_failed",        # a proposal email reached fewer contacts than it was sent to
    "email_bounced",          # Resend: a customer email bounced (matched to a proposal by address)
    "email_complained",       # Resend: the customer marked our email as spam
    "reply_email_failed",     # a staff reply was saved but its email did not reach every contact
    "deposit_invoice_failed", # the automatic deposit invoice on approval failed
    "contract_failed",        # the signed contract was not built, or built but not saved
    "ach_refused",            # a customer's ACH payment was refused (bank key missing or bad)
    "inbound_lost",           # a Customer's email that could not be fetched or filed
    "team_email_failed",      # a team (roster) email that missed some of the team
    "followup_email_failing", # the follow-up worker's customer emails failing several ticks running
)
# The types that may be about no one proposal: written with an empty proposal id, and the tool
# shows them on a System card (portal_staff_events.proposal_id is NOT NULL, so '' and no DDL).
SYSTEM_TYPES = ("inbound_lost", "team_email_failed", "followup_email_failing")
ACTORS = ("customer", "staff", "system")
_DETAIL_TEXT_MAX = 600


def _clean_detail(detail: Optional[dict]) -> dict:
    """Plain values only, text cut short: the card's words, never a document."""
    out: dict[str, Any] = {}
    for k, v in (detail or {}).items():
        if v is None:
            continue
        if isinstance(v, str):
            v = v.strip()
            if len(v) > _DETAIL_TEXT_MAX:
                v = v[:_DETAIL_TEXT_MAX - 1].rstrip() + "…"
        elif isinstance(v, (list, tuple)):
            v = [x if isinstance(x, (int, float, bool)) else str(x)[:200] for x in v][:50]
        elif not isinstance(v, (int, float, bool)):
            v = str(v)[:_DETAIL_TEXT_MAX]
        out[str(k)] = v
    return out


def _emails(values: Iterable[Any]) -> list[str]:
    """The addresses an email reached, lower-cased, once each. Anything that is not a list of
    addresses (a stubbed sender answering True, a single string) reads as nobody named."""
    if not isinstance(values, (list, tuple, set)):
        return []
    seen: list[str] = []
    for v in values:
        e = str(v or "").strip().lower()
        if e and e not in seen:
            seen.append(e)
    return seen


def record(proposal_id: Optional[str], event_type: str, *, actor_kind: str = "system",
           actor_email: Optional[str] = None, detail: Optional[dict] = None,
           emailed: Iterable[Any] = (), key: Optional[str] = None,
           occurred_at: Optional[datetime] = None) -> bool:
    """Write one outbox row. Answers whether it was written. Never raises (see the docstring)."""
    pid = str(proposal_id or "").strip()
    if event_type not in TYPES or (not pid and event_type not in SYSTEM_TYPES):
        log.warning("staff event not written: unknown type %r or no proposal", event_type)
        return False
    try:
        row = _row(pid, event_type, actor_kind, actor_email, detail, emailed, key, occurred_at)
        _write(row)
        return True
    except Exception as exc:  # noqa: BLE001 — the moment already happened; the bell loses a line
        log.warning("staff event %s for %s not written: %s", event_type, pid, type(exc).__name__)
        return False


def _row(pid: str, event_type: str, actor_kind: str, actor_email: Optional[str],
         detail: Optional[dict], emailed: Any, key: Optional[str],
         occurred_at: Optional[datetime]) -> dict:
    return {
        "event_type": event_type,
        "proposal_id": pid,
        "occurred_at": occurred_at or datetime.now(timezone.utc),
        "actor_kind": actor_kind if actor_kind in ACTORS else "system",
        "actor_email": (str(actor_email or "").strip().lower() or None) if actor_kind != "system"
        else None,
        "detail": _clean_detail(detail),
        "emailed": _emails(emailed),
        "event_key": (str(key).strip()[:300] or None) if key else None,
    }


def _write(row: dict) -> None:
    """The one INSERT (tests replace it with a list, conftest._outbox)."""
    db.execute(
        "insert into " + TABLE + " (event_type, proposal_id, occurred_at, actor_kind, actor_email, "
        "detail, emailed, event_key) values (%s, %s, %s, %s, %s, %s, %s, %s) "
        "on conflict (event_key) do nothing",
        (row["event_type"], row["proposal_id"], row["occurred_at"], row["actor_kind"],
         row["actor_email"], Jsonb(row["detail"]), Jsonb(row["emailed"]), row["event_key"]))


# ── what the tool reads ──────────────────────────────────────────────────────────────────────
def list_after(after: int, limit: int = 500) -> list[dict[str, Any]]:
    """The rows after id `after`, oldest first, at most `limit`. A plain read: asking twice gives
    the same rows. The project name rides along for the card (a deleted proposal keeps its own)."""
    return db.qall(
        "select e.id, e.event_type, e.proposal_id, e.occurred_at, e.actor_kind, e.actor_email, "
        # scope_label through to_jsonb: a column prod may get after the code (schema.sql's note),
        # and one missing column must not turn every outbox read into a 503.
        "e.detail, e.emailed, p.project_name, (to_jsonb(p) ->> 'scope_label') as scope_label "
        "from " + TABLE + " e "
        "left join public.portal_proposals p on p.proposal_id = e.proposal_id "
        "where e.id > %s order by e.id limit %s",
        (int(after), int(limit)))


def max_id() -> int:
    """The newest row's id (0 for an empty outbox): where the tool's cursor starts at launch."""
    row = db.q1("select coalesce(max(id), 0) as m from " + TABLE)
    return int((row or {}).get("m") or 0)


def prune(through: int, days: int = 30) -> int:
    """Delete the rows the tool's cursor has passed (`through`, the cursor) that are older than
    `days`. A row the tool has not read yet is never deleted, however old. Answers how many went."""
    rows = db.qall(
        "delete from " + TABLE + " where id <= %s and created_at < now() - make_interval(days => %s) "
        "returning id", (int(through), int(days)))
    return len(rows or [])
