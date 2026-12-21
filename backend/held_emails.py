"""Quiet hours and the held-email queue (#976, spec #967 on the proposal tool).

QUIET HOURS (GLOSSARY on the tool, decision 9 on #967): 8 PM to 7 AM Central on a weekday night,
and the whole weekend, Friday 8 PM to Monday 7 AM. Two kinds of staff email wait them out:

  * the staff email about a Customer's message, in chat or by a verified email reply ("question");
  * the follow-up worker's staff emails ("Follow-ups done", "Decide the other scopes").

Nothing else is held. The other step emails (approved, opened, sent, deposit, contacts) go at once,
and so would ACH refused and "signed contract not built" when they exist. A CUSTOMER EMAIL IS NEVER
HELD: only the team-email path in email_sender can hold, and it only ever writes to staff.

THE QUEUE is portal_held_emails (schema.sql, applied by hand with #974): one row per held email,
per person, with the whole message (subject, body, Reply-To, threading headers and attachments,
base64), so a restart or a deploy at 3 AM loses nothing. At 7 AM the drain sends every row that is
due, without conditions: the portal cannot see who has read their bell, so "only if still needed"
is the tool's own Urgent email, never this one. A held email counts as emailed for the outbox's
"already emailed" list, so the tool never emails the same person again about the same moment.

THE DRAIN runs on its own thread, every minute, started from the app's startup hook (never under
pytest; tests call drain() with a clock). Each row is claimed before it is sent: attempts + 1, only
while unsent and only if attempts is still the number this pass read, so two passes that both read
a row cannot both send it. A send that fails is tried again further apart each time
(RETRY_AFTER_MIN: 1, 5, 15 and 60 minutes, then hours; a retry that lands in quiet hours waits for
7 AM), so a few minutes of Resend errors at 7 AM lose nothing. After MAX_ATTEMPTS tries, about
eight hours of them, the row is left unsent with its error for a person to look at, and the log
says so as an error.

BEST-EFFORT HOLDING: a row that cannot be written (the table missing on a database that has not had
the DDL yet) is sent at once instead. Late is better than lost, and at night is better than never.

Logs carry ids, counts and exception types, never an address, a subject or a body.
"""
from __future__ import annotations

import base64
import logging
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from psycopg.types.json import Jsonb

import db
import followup_rules

log = logging.getLogger("portal.held_emails")

TABLE = "public.portal_held_emails"
QUIET_FROM_HOUR = 20          # 8 PM Central
QUIET_UNTIL_HOUR = 7          # 7 AM Central
RETRY_AFTER_MIN = (1, 5, 15, 60, 60, 120, 120, 120)   # minutes after each failed try
MAX_ATTEMPTS = len(RETRY_AFTER_MIN) + 1
DRAIN_EVERY_S = 60
KEEP_SENT_DAYS = 30
_BATCH = 50

_START_LOCK = threading.Lock()
_started = False


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _local(when: datetime) -> datetime:
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(followup_rules.BUSINESS_TZ)


def is_quiet(when: Optional[datetime] = None) -> bool:
    """Is this moment inside quiet hours (a weekday 8 PM to 7 AM, or the weekend), in Central?"""
    local = _local(when or _now())
    return (local.weekday() >= 5 or local.hour >= QUIET_FROM_HOUR
            or local.hour < QUIET_UNTIL_HOUR)


def release_at(when: Optional[datetime] = None) -> datetime:
    """When an email held at `when` goes out: the next weekday 7 AM Central at or after it (the
    moment itself when it is not quiet). Built as a wall-clock time in Central, so a daylight-saving
    change in the night moves nothing."""
    when = when or _now()
    if not is_quiet(when):
        return when
    local = _local(when)
    day = local.date()
    if local.hour >= QUIET_UNTIL_HOUR or local.weekday() >= 5:
        day += timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return datetime(day.year, day.month, day.day, QUIET_UNTIL_HOUR,
                    tzinfo=followup_rules.BUSINESS_TZ)


def _pack(attachments: Optional[Iterable[tuple[str, bytes]]]) -> list[dict[str, str]]:
    return [{"filename": str(name), "content": base64.b64encode(blob).decode("ascii")}
            for name, blob in (attachments or []) if blob]


def _unpack(stored: Any) -> list[tuple[str, bytes]]:
    out: list[tuple[str, bytes]] = []
    for a in stored or []:
        if isinstance(a, dict) and a.get("content"):
            out.append((str(a.get("filename") or "attachment"), base64.b64decode(a["content"])))
    return out


def hold(*, step: str, to_email: str, subject: str, html: str, proposal_id: Optional[str] = None,
         reply_to: Optional[str] = None, headers: Optional[dict] = None,
         attachments: Optional[Iterable[tuple[str, bytes]]] = None,
         hold_until: Optional[datetime] = None) -> bool:
    """Queue one staff email for one person until `hold_until` (default: the end of these quiet
    hours). Answers whether it was queued; False means the caller sends it now."""
    until = hold_until or release_at()
    try:
        db.execute(
            "insert into " + TABLE + " (step, proposal_id, to_email, subject, html, reply_to, "
            "headers, attachments, hold_until) values (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (str(step or "general"), proposal_id or None, to_email, subject, html,
             reply_to or None, Jsonb(dict(headers or {})), Jsonb(_pack(attachments)), until))
        return True
    except Exception as exc:  # noqa: BLE001 — the caller sends it at once instead
        log.warning("held email not queued (%s); sending at once", type(exc).__name__)
        return False


def _claim(row_id: int, attempts: int) -> Optional[dict[str, Any]]:
    """Take one due row for this pass: attempts + 1, only while it is still unsent, under the limit
    and still at the `attempts` this pass read. None when another pass already has it."""
    return db.q1(
        "update " + TABLE + " set attempts = attempts + 1 where id = %s and sent_at is null "
        "and attempts = %s and attempts < %s returning id, step, to_email, subject, html, "
        "reply_to, headers, attachments, attempts", (int(row_id), int(attempts), MAX_ATTEMPTS))


def _retry_at(now: datetime, attempts: int) -> datetime:
    """When a row that has failed `attempts` times is tried next, out of quiet hours."""
    wait = RETRY_AFTER_MIN[min(max(int(attempts), 1), len(RETRY_AFTER_MIN)) - 1]
    return release_at(now + timedelta(minutes=wait))


def drain(now: Optional[datetime] = None, limit: int = _BATCH) -> int:
    """Send every held email whose time has come. Answers how many went."""
    import email_sender  # local: email_sender imports this module

    now = now or _now()
    try:
        due = db.qall(
            "select id, attempts from " + TABLE + " where sent_at is null and hold_until <= %s "
            "and attempts < %s order by id limit %s", (now, MAX_ATTEMPTS, int(limit)))
    except Exception as exc:  # noqa: BLE001 — tried again on the next pass
        log.warning("held emails not read (%s)", type(exc).__name__)
        return 0
    sent = 0
    for r in due or []:
        try:
            row = _claim(int(r["id"]), int(r.get("attempts") or 0))
            if not row:
                continue
            ok = email_sender._send([row["to_email"]], row["subject"], row["html"],
                                    headers=dict(row.get("headers") or {}) or None,
                                    reply_to=row.get("reply_to") or None,
                                    attachments=_unpack(row.get("attachments")) or None)
            if ok:
                db.execute("update " + TABLE + " set sent_at = %s, last_error = null "
                           "where id = %s", (now, int(row["id"])))
                sent += 1
            else:
                tries = int(row.get("attempts") or 0)
                db.execute("update " + TABLE + " set last_error = %s, hold_until = %s "
                           "where id = %s", ("send failed", _retry_at(now, tries), int(row["id"])))
                if tries >= MAX_ATTEMPTS:
                    log.error("held email %s given up after %s tries", row["id"], tries)
                else:
                    log.warning("held email %s not sent (attempt %s)", row["id"], tries)
        except Exception as exc:  # noqa: BLE001 — one bad row never stops the rest
            log.warning("held email %s failed (%s)", r.get("id"), type(exc).__name__)
    if sent:
        log.info("held emails: %d sent", sent)
    try:
        db.execute("delete from " + TABLE + " where sent_at is not null and sent_at < %s",
                   (now - timedelta(days=KEEP_SENT_DAYS),))
    except Exception as exc:  # noqa: BLE001 — tidying is not worth the pass
        log.warning("held emails not tidied (%s)", type(exc).__name__)
    return sent


def _run() -> None:
    time.sleep(30)
    while True:
        try:
            drain()
        except Exception as exc:  # noqa: BLE001 — the loop outlives every failure
            log.error("held-email drain failed (%s)", type(exc).__name__)
        time.sleep(DRAIN_EVERY_S)


def ensure_started() -> bool:
    """Start the drain once, from the app's startup hook. Never under pytest. Always on: it only
    ever sends emails that would have gone already, had it been day."""
    global _started
    if "pytest" in sys.modules:
        return False
    with _START_LOCK:
        if _started:
            return False
        _started = True
    threading.Thread(target=_run, name="held-emails", daemon=True).start()
    log.info("held-email drain started (every %ss)", DRAIN_EVERY_S)
    return True
