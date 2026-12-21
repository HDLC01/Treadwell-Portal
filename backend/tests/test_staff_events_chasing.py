"""The outbox rows the proposal tool's bell reads for chasing (#975, spec #967 on the tool).

The bell used to learn about "Decide the other scopes" by reading this portal's open follow-up
tasks, and it never heard about the estimator's "Follow-ups done" note or a Revision that cleared
an approval after the deposit came in. Each of those moments now writes ONE outbox row where it
happens, like every other staff event (staff_events):

  * `followups_done`: the worker's "Follow-ups done" note to the estimator (the "Tell the
    estimator" switch). Written whether or not the email landed, keyed on the follow-up's own rule
    key, so a retry after a failed email never writes a second one.
  * `scope_decision`: "Decide the other scopes", at its first raise AND at each re-nag (reminder
    1, 2, ...), each with its own key, so every reminder brings the bell card back.
  * `approval_cleared`: a Revision put an approved proposal back to Sent after the Customer had
    sent or paid the deposit, so Billing hears that the money is now against an unapproved price.

The status read also says whether a deposit is due (`deposit_required`, `deposit_requested_at`),
which the bell's 7-day "deposit not in" check reads, and answers `unanswered` None (unknown) when it
could not count the Customer's unanswered messages, so the bell neither raises nor clears a
question it cannot see.
"""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

import db
import followup_rules as rules
import followup_worker as fw
import main
import staff_events
from test_followup_auto_worker import D, KYLE, NOW as SOLO_NOW, _solo, _tick, world  # noqa: F401
from test_group_followups import GID, NOW, _three, approve, fake  # noqa: F401
from test_revisions import _EXISTING, publish  # noqa: F401


def _rows(outbox, kind):
    return [r for r in outbox if r["event_type"] == kind]


def test_the_three_new_types_are_known():
    for kind in ("followups_done", "scope_decision", "approval_cleared"):
        assert kind in staff_events.TYPES


# ── Follow-ups done ───────────────────────────────────────────────────────────
def test_the_estimators_follow_ups_done_note_writes_one_row(world, outbox):
    f = world([_solo()])
    _tick(f, SOLO_NOW)
    _tick(f, SOLO_NOW + 7 * D)
    assert _rows(outbox, "followups_done") == [], "written before the note was due"
    _tick(f, SOLO_NOW + 8 * D)
    _tick(f, SOLO_NOW + 9 * D)                      # nothing new due: no second row
    [row] = _rows(outbox, "followups_done")
    assert row["proposal_id"] == "p1" and row["actor_kind"] == "system"
    assert row["actor_email"] is None
    assert row["emailed"] == [KYLE]
    assert row["detail"] == {"step": rules.NOT_OPENED, "sent": 2}
    staff = [x for x in f.followups if x["detail"].get("audience") == "staff"]
    assert row["event_key"] == "staff:p1:%s" % staff[0]["detail"]["rule_key"]


def test_a_failed_note_still_writes_its_row_once_by_key(world, outbox):
    """The email failed and is retried next tick; the bell line is not lost meanwhile, and the
    retry's row carries the same key, which the table's unique key turns into a no-op."""
    f = world([_solo()])
    _tick(f, SOLO_NOW)
    _tick(f, SOLO_NOW + 7 * D)
    f.box.fail.add(KYLE)
    _tick(f, SOLO_NOW + 8 * D)
    f.box.fail.clear()
    _tick(f, SOLO_NOW + 8 * D + timedelta(hours=1))
    rows = _rows(outbox, "followups_done")
    assert len(rows) == 2 and len({r["event_key"] for r in rows}) == 1
    assert rows[0]["emailed"] == [] and rows[1]["emailed"] == [KYLE]


def test_a_scope_groups_note_names_the_open_scope_for_the_bell(outbox):
    """A group's Follow-ups done note lives on its home scope, which may be approved or paused:
    the row names the open scope the email's button opens (rules.group_view's link)."""
    from types import SimpleNamespace
    due = SimpleNamespace(template=rules.ESTIMATOR_TEMPLATE, rule_key="est:g1:1")
    fw._record_staff_event({"proposal_id": "d-home", "link_proposal_id": "d-open"}, due,
                           {"step": rules.NOT_OPENED, "sent": 2}, [KYLE])
    [row] = _rows(outbox, "followups_done")
    assert row["proposal_id"] == "d-home"
    assert row["detail"] == {"step": rules.NOT_OPENED, "sent": 2, "link_proposal_id": "d-open"}


def test_the_note_switched_off_writes_no_row(world, outbox):
    import followup_settings as fs
    f = world([_solo()], settings=dict(fs.DEFAULTS, estimator_on=False))
    for days in (0, 7, 8, 30):
        _tick(f, SOLO_NOW + days * D)
    assert _rows(outbox, "followups_done") == []


def test_a_customer_reminder_writes_no_staff_row(world, outbox):
    f = world([_solo()])
    _tick(f, SOLO_NOW)
    assert len(f.box.customers()) == 1
    assert _rows(outbox, "followups_done") == [] and _rows(outbox, "scope_decision") == []


# ── Decide the other scopes ───────────────────────────────────────────────────
def test_the_first_raise_writes_a_scope_decision_row(approve, outbox):
    f, go = approve
    assert go().status_code == 200                                   # d-lab1 approved
    [row] = _rows(outbox, "scope_decision")
    assert row["proposal_id"] == "d-lab1" and row["actor_kind"] == "system"
    assert row["detail"] == {"reminder": 0, "scopes": ["Breakroom", "Lab 2"],
                             "link_proposal_id": "d-break"}
    assert row["event_key"] == "staff:d-lab1:sd:%s:d-lab1:1" % GID
    assert row["emailed"] == ["kyle@wetreadwell.com"]


def test_each_re_nag_writes_its_own_numbered_row(approve, outbox):
    f, go = approve
    go()
    dec, = f.tasks(stage="decision")
    f.rows["d-break"]["proposal_status"] = "closed_lost"
    fw._renag_decision(dict(dec), NOW + timedelta(days=4))
    fw._renag_decision(dict(dec), NOW + timedelta(days=4, hours=1))  # same period: nothing
    fw._renag_decision(dict(dec), NOW + timedelta(days=7))
    rows = _rows(outbox, "scope_decision")
    assert [r["detail"]["reminder"] for r in rows] == [0, 1, 2]
    assert len({r["event_key"] for r in rows}) == 3
    assert rows[1]["event_key"] == "staff:d-lab1:sdn:%s:1" % dec["id"]
    assert rows[1]["detail"]["link_proposal_id"] == "d-lab2", "the next sibling still open"
    assert rows[2]["detail"]["scopes"] == ["Breakroom", "Lab 2"]


def test_a_decision_with_nobody_to_email_still_reaches_the_bell(approve, outbox, monkeypatch):
    monkeypatch.setattr(fw, "_staff_recipients", lambda p: [])
    f, go = approve
    go()
    [row] = _rows(outbox, "scope_decision")
    assert row["emailed"] == []


# ── a Revision that clears an approval after the deposit ─────────────────────
@pytest.mark.parametrize("deposit", ["submitted", "received"])
def test_a_revision_clearing_an_approval_after_a_deposit_writes_a_row(publish, outbox, deposit):
    existing = dict(_EXISTING, deposit_status=deposit)
    publish(existing, {"draft_id": "p1", "revision_no": 3, "by": "kyle@wetreadwell.com"},
            was_approved=True)
    [row] = _rows(outbox, "approval_cleared")
    assert row["proposal_id"] == "p1" and row["actor_kind"] == "staff"
    assert row["actor_email"] == "kyle@wetreadwell.com"
    assert row["detail"] == {"revision_no": 3, "deposit_status": deposit,
                             "by": "kyle@wetreadwell.com"}
    assert row["event_key"] == "approval_cleared:p1:3"


@pytest.mark.parametrize("deposit,was_approved", [
    ("pending", True),          # an invoice, but no money yet
    (None, True),               # no deposit on this job
    ("received", False),        # paid, but the Revision cleared no approval
])
def test_no_row_unless_an_approval_was_cleared_after_a_deposit(publish, outbox, deposit,
                                                               was_approved):
    existing = dict(_EXISTING, deposit_status=deposit)
    publish(existing, {"draft_id": "p1", "revision_no": 2}, was_approved=was_approved)
    assert _rows(outbox, "approval_cleared") == []


# ── the status read ───────────────────────────────────────────────────────────
@pytest.fixture
def status(monkeypatch):
    monkeypatch.setattr(main, "_admin_ok", lambda request: True)
    row = {"proposal_id": "p1", "project_name": "Jayhawk", "proposal_status": "approved",
           "approved_at": None, "deposit_status": "pending", "deposit_required": False,
           "deposit_requested_at": None, "assigned_estimator": None,
           "estimator_email": "kyle@wetreadwell.com", "followup_paused_until": None,
           "created_at": None, "followup_enrolled_at": None, "last_sent_at": None,
           "scope_group": None, "scope_label": None}
    monkeypatch.setattr(db, "list_proposal_status", lambda: [row])

    def read():
        r = TestClient(main.app).get("/api/admin/proposal-status")
        assert r.status_code == 200, r.text
        return r.json()["proposals"][0]

    return row, read, monkeypatch


def test_the_status_read_says_whether_a_deposit_is_due(status):
    row, read, mp = status
    mp.setattr(db, "unanswered_by_proposal", lambda: {})
    out = read()
    assert out["deposit_required"] is False and out["deposit_requested_at"] is None
    row.update(deposit_required=True)
    from datetime import datetime, timezone
    row["deposit_requested_at"] = datetime(2026, 12, 16, 15, 0, tzinfo=timezone.utc)
    out = read()
    assert out["deposit_required"] is True
    assert out["deposit_requested_at"].startswith("2026-12-16T15:00")


def test_a_failed_unanswered_count_reads_as_unknown_not_answered(status):
    _row, read, mp = status

    def broken():
        raise RuntimeError("db down")

    mp.setattr(db, "unanswered_by_proposal", broken)
    out = read()
    assert out["unanswered"] is None and out["oldest_unanswered_at"] is None


def test_a_proposal_with_nothing_waiting_still_reads_zero(status):
    _row, read, mp = status
    mp.setattr(db, "unanswered_by_proposal", lambda: {})
    assert read()["unanswered"] == 0
