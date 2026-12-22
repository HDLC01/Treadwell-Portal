"""Quiet hours (#976, spec #967 on the proposal tool, decision 9).

The staff email about a Customer's message (chat, or a verified email reply) and the follow-up
worker's staff emails wait out quiet hours: a weekday 8 PM to 7 AM Central, and the whole weekend.
They go into the held-email queue, one row per person, and the drain sends them at 7 AM. Every
other step email goes at once, and a Customer email is never held.

A held email counts as emailed on the outbox row, so the tool's own Urgent email never reaches the
same person about the same moment. The queue's SQL, a restart and the attachments are in
test_pg_quiet_hours.py.
"""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import config
import email_sender
import followup_rules
import held_emails

CT = followup_rules.BUSINESS_TZ
KYLE = "kyle@wetreadwell.com"
BIDS = "bids@wetreadwell.com"
DANA = "dana@customer.example"


def central(day, hour, minute=0):
    """December 2026, Central. Dec 15 is a Tuesday, Dec 18 a Friday, Dec 21 the Monday after."""
    return datetime(2026, 12, day, hour, minute, tzinfo=CT)


# ── the clock ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("at,quiet", [
    (central(15, 19, 59), False),     # Tuesday 7:59 PM
    (central(15, 20, 0), True),       # Tuesday 8 PM
    (central(16, 6, 59), True),       # Wednesday 6:59 AM
    (central(16, 7, 0), False),       # Wednesday 7 AM
    (central(18, 21, 0), True),       # Friday night
    (central(19, 12, 0), True),       # Saturday noon: the weekend is quiet all day
    (central(20, 15, 0), True),       # Sunday afternoon
    (central(21, 7, 0), False),       # Monday 7 AM
])
def test_quiet_hours_are_weeknights_and_the_whole_weekend(at, quiet):
    assert held_emails.is_quiet(at) is quiet


@pytest.mark.parametrize("at,release", [
    (central(15, 22, 0), central(16, 7, 0)),     # Tuesday 10 PM -> Wednesday 7 AM
    (central(16, 2, 0), central(16, 7, 0)),      # Wednesday 2 AM -> that morning
    (central(18, 21, 0), central(21, 7, 0)),     # Friday 9 PM -> Monday 7 AM
    (central(19, 12, 0), central(21, 7, 0)),     # Saturday noon -> Monday 7 AM
    (central(15, 14, 0), central(15, 14, 0)),    # a working afternoon goes now
])
def test_a_held_email_goes_at_the_next_weekday_7am(at, release):
    assert held_emails.release_at(at) == release


# ── the team-email path ──────────────────────────────────────────────────────
@pytest.fixture
def mail(monkeypatch):
    """What went out, and what was held, with the clock at `mail.now` (Central)."""
    box = SimpleNamespace(sent=[], held=[], now=central(15, 22, 0), hold_ok=True)
    monkeypatch.setattr(config, "RESEND_API_KEY", "re_test")
    monkeypatch.setattr(config, "NOTIFY_EMAILS", [BIDS])
    monkeypatch.setattr(held_emails, "_now", lambda: box.now)
    def send(to, subject, html, headers=None, reply_to=None, attachments=None):
        box.sent.append({"to": list(to), "subject": subject, "html": html, "headers": headers,
                         "reply_to": reply_to, "attachments": attachments})
        return True
    monkeypatch.setattr(email_sender, "_send", send)

    def hold(**k):
        if box.hold_ok:
            box.held.append(k)
        return box.hold_ok
    monkeypatch.setattr(held_emails, "hold", hold)
    return box


def test_a_held_team_email_is_queued_per_person_and_counts_as_emailed(mail):
    got = email_sender.notify_team("New question", "<p>hi</p>", kind="question",
                                   proposal_id="p1", token="tok", project="Jayhawk",
                                   assigned_estimator=KYLE, hold_quiet=True,
                                   attachments=[("a.pdf", b"%PDF")])
    assert mail.sent == []
    assert sorted(h["to_email"] for h in mail.held) == sorted([BIDS, KYLE])
    first = mail.held[0]
    assert first["step"] == "question" and first["proposal_id"] == "p1"
    assert first["hold_until"] == central(16, 7, 0)
    assert first["attachments"] == [("a.pdf", b"%PDF")]
    assert first["headers"] == email_sender.project_thread_headers("tok")
    assert sorted(got) == sorted([BIDS, KYLE]), "held counts as emailed for the outbox"


def test_the_same_email_by_day_goes_at_once(mail):
    mail.now = central(15, 14, 0)
    got = email_sender.notify_team("New question", "<p>hi</p>", kind="question",
                                   proposal_id="p1", assigned_estimator=KYLE, hold_quiet=True)
    assert mail.held == [] and sorted(m["to"][0] for m in mail.sent) == sorted([BIDS, KYLE])
    assert sorted(got) == sorted([BIDS, KYLE])


def test_a_step_email_that_is_not_held_goes_at_night(mail):
    """Decision 9: the approved, opened, sent, deposit and contacts emails are not held."""
    email_sender.notify_team("Proposal APPROVED", "<p>yes</p>", kind="approved",
                             proposal_id="p1", assigned_estimator=KYLE)
    assert mail.held == [] and len(mail.sent) == 2


def test_a_queue_that_cannot_be_written_sends_at_once(mail):
    mail.hold_ok = False
    got = email_sender.notify_team("New question", "<p>hi</p>", kind="question",
                                   proposal_id="p1", hold_quiet=True)
    assert [m["to"] for m in mail.sent] == [[BIDS]] and got == [BIDS]


def test_a_customer_email_at_night_goes_at_once(mail):
    """Only the team-email path can hold, and it never writes to a Customer."""
    email_sender.send_reply_notification(DANA, "https://portal.example/p/tok", "Jayhawk",
                                         message="We start Monday.", token="tok")
    assert mail.held == [] and [m["to"] for m in mail.sent] == [[DANA]]


# ── the chat question ────────────────────────────────────────────────────────
@pytest.fixture
def chat(mail, monkeypatch, outbox):
    import main
    p = {"proposal_id": "p1", "token": "tok", "project_name": "Jayhawk",
         "assigned_estimator": None, "published_by": "pub@wetreadwell.com"}
    monkeypatch.setattr(main, "_require", lambda request, token: dict(p))
    monkeypatch.setattr(main, "_session_email", lambda request: DANA)
    monkeypatch.setattr(main.db, "add_message", lambda *a, **k: {
        "id": 1, "author_kind": "customer", "author_email": DANA, "body": "x",
        "msg_type": "text", "meta": {}, "created_at": None})
    monkeypatch.setattr(main.db, "draft_owner_email", lambda pid: KYLE)
    return SimpleNamespace(client=TestClient(main.app), mail=mail, outbox=outbox)


def test_a_10pm_chat_question_waits_until_7am_and_reaches_the_full_estimator(chat):
    r = chat.client.post("/api/portal/tok/questions", json={"body": "Is cove base in?"})
    assert r.status_code == 200, r.text
    assert chat.mail.sent == []
    assert sorted(h["to_email"] for h in chat.mail.held) == sorted([BIDS, KYLE])
    assert {h["step"] for h in chat.mail.held} == {"question"}
    [row] = [e for e in chat.outbox if e["event_type"] == "customer_message"]
    assert sorted(row["emailed"]) == sorted([BIDS, KYLE])


def test_a_2pm_chat_question_goes_at_once(chat):
    chat.mail.now = central(15, 14, 0)
    chat.client.post("/api/portal/tok/questions", json={"body": "Is cove base in?"})
    assert chat.mail.held == []
    assert sorted(m["to"][0] for m in chat.mail.sent) == sorted([BIDS, KYLE])


# ── the emailed reply ────────────────────────────────────────────────────────
@pytest.fixture
def inbound_env(mail, monkeypatch, outbox):
    import main
    proposal = {"proposal_id": "p1", "token": "tokABC", "project_name": "Jayhawk",
                "customer_email": DANA, "assigned_estimator": KYLE}
    monkeypatch.setattr(config, "RESEND_WEBHOOK_SECRET", "whsec_test")
    monkeypatch.setattr(config, "RESEND_INBOUND_DOMAIN", "notify.wetreadwell.com")
    monkeypatch.setattr(config, "RESEND_INBOUND_DOMAINS", ["notify.wetreadwell.com"])
    monkeypatch.setattr(main.inbound, "verify_svix", lambda *a, **k: True)
    monkeypatch.setattr(main.db, "get_proposal_by_token",
                        lambda t: dict(proposal) if t == "tokABC" else None)
    monkeypatch.setattr(main.db, "get_proposal_by_token_ci",
                        lambda t: dict(proposal) if (t or "").lower() == "tokabc" else None)
    monkeypatch.setattr(main.db, "list_proposals_by_email", lambda e: [])
    monkeypatch.setattr(main.db, "has_email_message", lambda pid, eid: False)
    monkeypatch.setattr(main.db, "get_recipients", lambda pid: [DANA])
    monkeypatch.setattr(main.db, "add_message", lambda *a, **k: None)
    monkeypatch.setattr(email_sender, "staff_emails", lambda proposal_id=None: {KYLE})

    class R:
        def raise_for_status(self):
            return None

        def json(self):
            return {"text": "Sounds good, go ahead.", "headers": {}}
    monkeypatch.setattr(main.httpx, "get", lambda *a, **k: R())
    client = TestClient(main.app)

    def post(sender):
        return client.post("/api/inbound/resend", json={
            "type": "email.received",
            "data": {"email_id": "em_1", "to": ["tokABC@notify.wetreadwell.com"],
                     "from": sender, "subject": "Re: Your proposal"}})
    return SimpleNamespace(post=post, mail=mail, outbox=outbox)


def test_a_10pm_emailed_reply_is_held_per_person_on_the_question_step(inbound_env):
    r = inbound_env.post(DANA)
    assert r.status_code == 200 and r.json()["verified"] is True
    assert inbound_env.mail.sent == []
    assert sorted(h["to_email"] for h in inbound_env.mail.held) == sorted([BIDS, KYLE])
    assert {h["step"] for h in inbound_env.mail.held} == {"question"}
    assert all("replied by email" in h["html"] for h in inbound_env.mail.held)
    assert all(h["reply_to"] == "tokABC@notify.wetreadwell.com" or h["reply_to"]
               for h in inbound_env.mail.held)
    [row] = [e for e in inbound_env.outbox if e["event_type"] == "customer_message"]
    assert sorted(row["emailed"]) == sorted([BIDS, KYLE])


def test_an_unverified_forward_is_not_the_customer_and_goes_as_before(inbound_env):
    inbound_env.post("stranger@elsewhere.com")
    assert inbound_env.mail.held == []
    [fwd] = inbound_env.mail.sent
    assert "UNVERIFIED SENDER" in fwd["html"]


# ── the follow-up worker's staff emails ──────────────────────────────────────
def test_the_follow_up_workers_staff_email_is_held_at_night(mail):
    import followup_worker as fw
    p = {"proposal_id": "p1", "token": "tok", "project_name": "Jayhawk",
         "assigned_estimator": KYLE, "customer_email": DANA, "approved_total": 1000}
    due = SimpleNamespace(template="staff_followups_done", rule_key="r1", audience="staff")
    got = fw._deliver_staff(p, due, {"step": "opened", "sent": 2})
    assert mail.sent == [] and [h["to_email"] for h in mail.held] == [KYLE]
    assert got == [KYLE], "held counts as delivered: the worker must not retry it every tick"
    mail.held.clear()
    mail.now = central(16, 9, 0)
    fw._deliver_staff(p, due, {"step": "opened", "sent": 2})
    assert mail.held == [] and [m["to"] for m in mail.sent] == [[KYLE]]


def test_release_at_is_never_in_the_past_of_the_moment_it_was_held():
    at = central(15, 6, 59)
    assert held_emails.release_at(at) - at == timedelta(minutes=1)
