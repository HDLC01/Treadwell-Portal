"""The failure rows of the staff-event outbox (#977 on the proposal tool, spec #967): what went
wrong, written where it happens, so the tool's bell can tell the right people. The publish, the
webhook, the signed contract and the ACH refusal are pinned beside their routes
(test_send_confirmation, test_inbound_endpoint, test_signed_contract, test_deposit); this file has
the rest: a staff reply's email, the deposit invoice on approval, a team email that missed people,
follow-up emails that keep failing, the scope-group send, the follow-up worker's heartbeat, and the
rows about no one proposal."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import automations
import email_sender
import followup_rules
import followup_worker
import main
import staff_events

client = TestClient(main.app)


def types(outbox):
    return [(e["event_type"], e["proposal_id"]) for e in outbox]


# ── rows about no one proposal ───────────────────────────────────────────────
def test_only_the_system_types_may_be_written_without_a_proposal(outbox):
    assert staff_events.record("", "team_email_failed", detail={"missed": 1}) is True
    assert staff_events.record("", "inbound_lost") is True
    assert staff_events.record("", "followup_email_failing") is True
    assert staff_events.record("", "delivery_failed") is False
    assert staff_events.record("", "proposal_sent") is False
    assert types(outbox) == [("team_email_failed", ""), ("inbound_lost", ""),
                             ("followup_email_failing", "")]


def test_every_failure_type_is_one_the_outbox_accepts():
    for t in ("delivery_failed", "email_bounced", "email_complained", "reply_email_failed",
              "deposit_invoice_failed", "contract_failed", "ach_refused", "inbound_lost",
              "team_email_failed", "followup_email_failing"):
        assert t in staff_events.TYPES


# ── a staff reply's email ────────────────────────────────────────────────────
@pytest.fixture
def reply(monkeypatch):
    sent = {"ok": {"a@customer.example", "b@customer.example"}, "to": []}
    monkeypatch.setattr(main, "_admin_ok", lambda request: True)
    monkeypatch.setattr(main.db, "get_proposal", lambda pid: {
        "proposal_id": pid, "token": "tok-r", "project_name": "Oak Grove",
        "customer_email": "a@customer.example"})
    monkeypatch.setattr(main.db, "get_recipients",
                        lambda pid: ["a@customer.example", "b@customer.example"])
    monkeypatch.setattr(main.db, "add_message", lambda *a, **k: {"id": 1})
    monkeypatch.setattr(main, "_mail_files", lambda pid, atts: [])
    monkeypatch.setattr(main.email_sender, "proposal_reply_to", lambda tok: "r@notify.x")

    def send(e, *a, **k):
        sent["to"].append(e)
        return e in sent["ok"]
    monkeypatch.setattr(main.email_sender, "send_reply_notification", send)

    def go():
        return client.post("/api/admin/proposal/p-r/reply",
                           json={"body": "We can start Monday.", "by": "rj@wetreadwell.com"})
    return go, sent


def test_a_reply_whose_email_missed_a_contact_tells_its_writer(reply, outbox):
    go, sent = reply
    sent["ok"] = {"a@customer.example"}
    assert go().status_code == 200
    assert types(outbox) == [("reply_email_failed", "p-r")]
    row = outbox[0]
    assert row["actor_kind"] == "staff" and row["actor_email"] == "rj@wetreadwell.com"
    assert row["detail"] == {"failed": 1, "reached": 1, "by": "rj@wetreadwell.com"}


def test_a_reply_that_reached_everybody_writes_nothing(reply, outbox):
    go, sent = reply
    assert go().status_code == 200
    assert sent["to"] == ["a@customer.example", "b@customer.example"]
    assert outbox == []


# ── the deposit invoice on approval ──────────────────────────────────────────
def test_a_deposit_invoice_that_fails_on_approval_is_a_row(monkeypatch, outbox):
    import db
    monkeypatch.setattr(db, "get_proposal", lambda pid: {
        "proposal_id": pid, "deposit_amount": 4000, "token": "t"})

    def broken(*a, **k):
        raise RuntimeError("invoice numbering is down")
    monkeypatch.setattr(automations, "issue_deposit_invoice", broken)
    assert automations.request_deposit({"proposal_id": "p-d"}, "Oak Grove") is None
    assert types(outbox) == [("deposit_invoice_failed", "p-d")]
    assert outbox[0]["actor_kind"] == "system"
    assert outbox[0]["detail"] == {"error": "RuntimeError"}


def test_a_deposit_not_required_writes_no_failure(monkeypatch, outbox):
    import db
    monkeypatch.setattr(db, "get_proposal", lambda pid: {
        "proposal_id": pid, "deposit_required": False})
    automations.request_deposit({"proposal_id": "p-d"}, "Oak Grove")
    assert outbox == []


# ── a team email that missed people ──────────────────────────────────────────
@pytest.fixture
def team(monkeypatch):
    monkeypatch.setattr(email_sender, "_resolve_notify",
                        lambda *a, **k: ["kyle@wetreadwell.com", "will@wetreadwell.com",
                                         "kylene@wetreadwell.com"])
    monkeypatch.setattr(email_sender.held_emails, "is_quiet", lambda *a, **k: False)
    good = {"kyle@wetreadwell.com"}
    monkeypatch.setattr(email_sender, "_send", lambda to, *a, **k: to[0] in good)
    return good


def test_a_team_email_that_missed_people_is_one_row_per_hour(team, outbox):
    got = email_sender.notify_team("Proposal APPROVED", "<p>x</p>", kind="approved",
                                   proposal_id="p-t")
    assert got == ["kyle@wetreadwell.com"]
    email_sender.notify_team("Proposal APPROVED", "<p>x</p>", kind="approved", proposal_id="p-t")
    assert types(outbox) == [("team_email_failed", "p-t")] * 2
    assert outbox[0]["event_key"] == outbox[1]["event_key"], "the same hour: the table keeps one"
    assert outbox[0]["detail"] == {"step": "approved", "missed": 2}
    assert outbox[0]["event_key"].startswith("team_email_failed:approved:p-t:")


def test_a_team_email_with_no_proposal_is_a_system_row(team, outbox):
    email_sender.notify_team("Unmatched email", "<p>x</p>", kind="general")
    assert types(outbox) == [("team_email_failed", "")]


def test_a_team_email_that_reached_everybody_writes_nothing(team, outbox):
    team.update({"will@wetreadwell.com", "kylene@wetreadwell.com"})
    email_sender.notify_team("Proposal APPROVED", "<p>x</p>", kind="approved", proposal_id="p-t")
    assert outbox == []


# ── follow-up emails that keep failing ───────────────────────────────────────
@pytest.fixture
def dues(monkeypatch):
    followup_worker.reset_failures_for_tests()
    state = {"ok": False}
    monkeypatch.setattr(followup_worker, "_customer_recipients", lambda p: ["a@customer.example"])
    monkeypatch.setattr(followup_worker, "_reserve", lambda pid, due, extra=None: 1)
    monkeypatch.setattr(followup_worker.db, "delete_followup", lambda rid: None)
    monkeypatch.setattr(followup_worker, "_echo_to_thread", lambda *a, **k: None)
    monkeypatch.setattr(followup_worker, "_send_customer", lambda p, due, t=None: state["ok"])
    due = followup_rules.Due(rule_key="cycle1:opened:1", audience="customer", template="opened")
    now = datetime(2026, 12, 15, 16, 0, tzinfo=timezone.utc)

    def tick():
        followup_worker._act_on_dues({"proposal_id": "p-f"}, "p-f", [due], {}, now)
    yield tick, state
    followup_worker.reset_failures_for_tests()


def test_a_follow_up_email_failing_three_ticks_running_is_one_row(dues, outbox):
    tick, _ = dues
    tick()
    tick()
    assert outbox == [], "two failures are a blip"
    tick()
    tick()
    assert types(outbox) == [("followup_email_failing", "p-f")]
    assert outbox[0]["detail"] == {"tries": 3, "rule": "cycle1:opened:1"}


def test_a_success_in_between_starts_the_count_again(dues, outbox):
    tick, state = dues
    tick()
    tick()
    state["ok"] = True
    tick()
    state["ok"] = False
    tick()
    tick()
    assert outbox == []


def test_a_scope_group_follow_up_failing_three_ticks_running_is_one_row_on_its_home(
        monkeypatch, outbox):
    followup_worker.reset_failures_for_tests()
    due = followup_rules.Due(rule_key="cycle1:sent:1", audience="customer", template="sent")
    view = {"proposal_id": "p-home", "scopes": []}
    monkeypatch.setattr(followup_worker, "group_state_for", lambda gid, now: (view, "", []))
    monkeypatch.setattr(followup_worker.rules, "due_now", lambda v, now, cfg: [due])
    monkeypatch.setattr(followup_worker, "_reserve", lambda pid, due, extra=None: 1)
    monkeypatch.setattr(followup_worker.db, "delete_followup", lambda rid: None)
    monkeypatch.setattr(followup_worker, "send_group_task_email", lambda v, tpl: {})
    now = datetime(2026, 12, 15, 16, 0, tzinfo=timezone.utc)
    for _ in range(2):
        followup_worker._process_group("g-1", now, {})
    assert outbox == []
    followup_worker._process_group("g-1", now, {})
    assert types(outbox) == [("followup_email_failing", "p-home")]
    followup_worker.reset_failures_for_tests()


# ── the follow-up worker's heartbeat ─────────────────────────────────────────
def test_each_enabled_tick_stamps_the_heartbeat(monkeypatch):
    saved = []
    monkeypatch.setenv("FOLLOWUP_AUTOMATION_ENABLED", "true")
    monkeypatch.setenv("FOLLOWUP_TICK_SECONDS", "600")
    monkeypatch.setattr(followup_worker.db, "save_settings",
                        lambda key, value, by=None: saved.append((key, value, by)) or value)
    monkeypatch.setattr(followup_worker, "_settings", lambda: {})
    monkeypatch.setattr(followup_worker, "ensure_activation",
                        lambda now: (_ for _ in ()).throw(RuntimeError("stop here")))
    now = datetime(2026, 12, 15, 16, 0, tzinfo=timezone.utc)
    followup_worker._tick(now)
    assert saved == [("followup_heartbeat", {"at": now.isoformat(), "tick_seconds": 600},
                      "followup-worker")]


def test_a_switched_off_worker_stamps_nothing(monkeypatch):
    saved = []
    monkeypatch.setenv("FOLLOWUP_AUTOMATION_ENABLED", "false")
    monkeypatch.setattr(followup_worker.db, "save_settings",
                        lambda *a, **k: saved.append(a))
    followup_worker._tick(datetime(2026, 12, 15, 16, 0, tzinfo=timezone.utc))
    assert saved == []


def test_a_heartbeat_that_cannot_be_written_never_stops_the_tick(monkeypatch):
    monkeypatch.setenv("FOLLOWUP_AUTOMATION_ENABLED", "true")
    reached = []

    def broken(*a, **k):
        raise RuntimeError("database down")
    monkeypatch.setattr(followup_worker.db, "save_settings", broken)
    monkeypatch.setattr(followup_worker, "_settings", lambda: reached.append("settings") or {})
    monkeypatch.setattr(followup_worker, "ensure_activation",
                        lambda now: (_ for _ in ()).throw(RuntimeError("stop here")))
    followup_worker._tick(datetime(2026, 12, 15, 16, 0, tzinfo=timezone.utc))
    assert reached == ["settings"]


def test_the_status_read_carries_the_heartbeat(monkeypatch):
    monkeypatch.setattr(main, "_admin_ok", lambda request: True)
    monkeypatch.setattr(main.db, "list_proposal_status", lambda: [])
    monkeypatch.setattr(main.db, "unanswered_by_proposal", lambda: {})
    monkeypatch.setenv("FOLLOWUP_AUTOMATION_ENABLED", "true")
    monkeypatch.setenv("FOLLOWUP_TICK_SECONDS", "900")
    monkeypatch.setattr(followup_worker.db, "get_settings",
                        lambda key: {"at": "2026-12-15T16:00:00+00:00", "tick_seconds": 900}
                        if key == "followup_heartbeat" else None)
    r = client.get("/api/admin/proposal-status")
    assert r.status_code == 200
    assert r.json()["followup_worker"] == {"enabled": True,
                                           "heartbeat_at": "2026-12-15T16:00:00+00:00",
                                           "tick_seconds": 900}


def test_an_unreadable_heartbeat_reads_as_none(monkeypatch):
    def broken(key):
        raise RuntimeError("database down")
    monkeypatch.setattr(followup_worker.db, "get_settings", broken)
    monkeypatch.setenv("FOLLOWUP_AUTOMATION_ENABLED", "false")
    assert followup_worker.heartbeat()["heartbeat_at"] is None
    assert followup_worker.heartbeat()["enabled"] is False


# ── the scope-group send ─────────────────────────────────────────────────────
def test_a_combined_send_that_missed_a_contact_is_a_row_on_the_lead(monkeypatch, outbox):
    monkeypatch.setattr(main.email_sender, "notify_team", lambda *a, **k: ["kyle@wetreadwell.com"])
    monkeypatch.setattr(main.email_sender, "proposal_reply_to", lambda tok: "r@notify.x")
    lead = {"proposal_id": "p-lead", "token": "tok-l", "current_revision_no": 2}
    per = {"a@customer.example": [], "b@customer.example": []}
    got = main._confirm_scope_group_send(lead, "Oak Grove", "rj@wetreadwell.com", per,
                                         ["a@customer.example"], "the scopes", "g-1")
    assert got == ["kyle@wetreadwell.com"]
    assert types(outbox) == [("delivery_failed", "p-lead")]
    row = outbox[0]
    assert row["actor_email"] == "rj@wetreadwell.com" and row["emailed"] == ["kyle@wetreadwell.com"]
    assert row["detail"] == {"revision_no": 2, "reached": 1, "failed": 1, "by": "rj@wetreadwell.com",
                             "to": "b@customer.example", "scope_group": "g-1"}


def test_a_combined_send_that_reached_everybody_writes_no_failure(monkeypatch, outbox):
    monkeypatch.setattr(main.email_sender, "notify_team", lambda *a, **k: [])
    monkeypatch.setattr(main.email_sender, "proposal_reply_to", lambda tok: "r@notify.x")
    lead = {"proposal_id": "p-lead", "token": "tok-l"}
    main._confirm_scope_group_send(lead, "Oak Grove", "rj@wetreadwell.com",
                                   {"a@customer.example": []}, ["a@customer.example"],
                                   "the scopes", "g-1")
    assert outbox == []
