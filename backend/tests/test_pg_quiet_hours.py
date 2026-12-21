"""Quiet hours and the estimator through the REAL app and a REAL Postgres (#976).

test_quiet_hours.py proves the rules with the queue replaced; this file runs the SQL: a held email
written to portal_held_emails with its attachment, a drain that reads it back after a "restart"
(nothing in memory survives between the two), the 7 AM boundary, a failed send tried again and
then left alone, and the creator half of the full estimator read from drafts.owner_email.

HOW TO RUN: see test_pg_scope_groups.py (a throwaway local Postgres named by PORTAL_TEST_PG_URL).
Skipped without it.
"""
from __future__ import annotations

from datetime import datetime

import pytest

import pg_fixture
from pg_fixture import needs_pg

pytestmark = [needs_pg, pytest.mark.realdb, pytest.mark.realwording]

if pg_fixture.PG_URL:  # imported only when the tests will run
    from fastapi.testclient import TestClient
    from psycopg.types.json import Jsonb

    import config
    import customer_auth as ca
    import db
    import email_sender
    import followup_rules
    import held_emails
    import main

DANA = "dana@customer.example"
CREATOR = "creator@wetreadwell.com"
PUBLISHER = "pub@wetreadwell.com"


def central(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=followup_rules.BUSINESS_TZ)


@pytest.fixture(scope="module")
def pgdb():
    with pg_fixture.scratch_portal_db("quiet") as pool:
        yield pool


@pytest.fixture
def world(pgdb, monkeypatch):
    db.execute("truncate public.portal_proposals, public.portal_sessions, public.drafts, "
               "public.draft_revisions, public.portal_staff_events, public.portal_held_emails "
               "restart identity cascade")
    data = {"project_name": "Acme HQ", "work_type": "gyp",
            "rooms": [{"name": "Base", "is_base": True, "bid": {"total": 10000.0}}]}
    db.execute("insert into public.drafts (id, data, owner_email) values ('p1', %s, %s)",
               (Jsonb(data), CREATOR))
    db.create_portal_proposal("p1", "tok-p1", DANA, "Dana", "Acme HQ", None, PUBLISHER, True,
                              None)
    sent = []

    def send(to, subject, html, headers=None, reply_to=None, attachments=None):
        sent.append({"to": list(to), "subject": subject, "html": html, "headers": headers,
                     "reply_to": reply_to, "attachments": attachments})
        return world_state["send_ok"]
    world_state = {"send_ok": True, "now": central(15, 22, 0)}
    monkeypatch.setattr(email_sender, "_send", send)
    monkeypatch.setattr(held_emails, "_now", lambda: world_state["now"])
    monkeypatch.setattr(config, "RESEND_API_KEY", "re_test")
    monkeypatch.setattr(config, "NOTIFY_EMAILS", ["bids@wetreadwell.com"])
    monkeypatch.setattr(config, "PROPOSAL_TOOL_URL", "")
    client = TestClient(main.app)
    client.cookies.set(config.SESSION_COOKIE, ca.start_session(DANA))
    client.sent, client.state = sent, world_state
    return client


def _held():
    return db.qall("select * from public.portal_held_emails order by id")


def test_a_held_email_survives_a_restart_with_its_attachment(world):
    assert held_emails.hold(step="question", to_email="kyle@wetreadwell.com", subject="S",
                            html="<p>b</p>", proposal_id="p1", reply_to="r@notify.example",
                            headers={"References": "<a@b>"},
                            attachments=[("contract.pdf", b"%PDF-1.4 signed")],
                            hold_until=central(16, 7, 0)) is True
    # A restart: nothing of the hold is left in this process, only the row.
    assert held_emails.drain(central(16, 6, 59)) == 0 and world.sent == []
    assert held_emails.drain(central(16, 7, 0)) == 1
    [m] = world.sent
    assert m["to"] == ["kyle@wetreadwell.com"] and m["reply_to"] == "r@notify.example"
    assert m["attachments"] == [("contract.pdf", b"%PDF-1.4 signed")]
    assert m["headers"] == {"References": "<a@b>"}
    assert held_emails.drain(central(16, 7, 5)) == 0, "sent once"
    assert _held()[0]["sent_at"] is not None


def test_a_failed_send_is_tried_again_further_apart_then_left_with_its_error(world):
    """A few minutes of Resend errors at 7 AM must not lose a night's emails: the tries spread out
    over hours (1, 5, 15, 60 minutes and on), and only then is the row left for a person."""
    from datetime import timedelta
    held_emails.hold(step="question", to_email="kyle@wetreadwell.com", subject="S",
                     html="<p>b</p>", hold_until=central(16, 7, 0))
    world.state["send_ok"] = False
    at, minute = central(16, 7, 0), timedelta(minutes=1)
    held_emails.drain(at)
    assert len(world.sent) == 1
    for n, wait in enumerate(held_emails.RETRY_AFTER_MIN, start=2):
        held_emails.drain(at + timedelta(minutes=wait) - minute)
        assert len(world.sent) == n - 1, "not before its wait (%s minutes)" % wait
        at += timedelta(minutes=wait)
        held_emails.drain(at)
        assert len(world.sent) == n, "tried again after %s minutes" % wait
    assert len(world.sent) == held_emails.MAX_ATTEMPTS
    assert at - central(16, 7, 0) >= timedelta(hours=8), "still trying hours later"
    for later in range(1, 4):
        held_emails.drain(at + timedelta(hours=later))
    [row] = _held()
    assert row["sent_at"] is None and row["attempts"] == held_emails.MAX_ATTEMPTS
    assert row["last_error"]
    world.state["send_ok"] = True
    held_emails.drain(central(17, 7, 0))
    assert len(world.sent) == held_emails.MAX_ATTEMPTS, "left alone once given up"


def test_a_retry_that_would_fall_in_quiet_hours_waits_for_7am(world):
    held_emails.hold(step="question", to_email="kyle@wetreadwell.com", subject="S",
                     html="<p>b</p>", hold_until=central(16, 19, 59))
    world.state["send_ok"] = False
    held_emails.drain(central(16, 19, 59))
    world.state["send_ok"] = True
    for minute in range(0, 60, 5):
        held_emails.drain(central(16, 20, minute))
    held_emails.drain(central(17, 6, 59))
    assert len(world.sent) == 1, "not again in the night"
    assert held_emails.drain(central(17, 7, 0)) == 1


def test_a_row_another_pass_already_took_is_not_sent_twice(world):
    held_emails.hold(step="question", to_email="kyle@wetreadwell.com", subject="S",
                     html="<p>b</p>", hold_until=central(16, 7, 0))
    [row] = _held()
    assert held_emails._claim(row["id"], 0) is not None
    assert held_emails._claim(row["id"], 0) is None, "the second pass read attempts=0 too"


def test_a_10pm_question_is_a_held_row_per_person_and_goes_at_7am(world):
    r = world.post("/api/portal/tok-p1/questions", json={"body": "Is cove base in?"})
    assert r.status_code == 200, r.text
    assert world.sent == []
    rows = _held()
    people = sorted(x["to_email"] for x in rows)
    assert CREATOR in people and len(people) == len(set(people)), people
    assert {x["step"] for x in rows} == {"question"}
    assert all(x["hold_until"] == central(16, 7, 0) for x in rows)
    out = db.q1("select emailed from public.portal_staff_events "
                "where event_type = 'customer_message'")
    assert sorted(out["emailed"]) == people, "a held copy counts as emailed"
    assert held_emails.drain(central(16, 7, 0)) == len(people)
    assert sorted(m["to"][0] for m in world.sent) == people


def test_the_approval_email_reaches_the_creator_at_night_at_once(world):
    r = world.post("/api/portal/tok-p1/approve",
                   json={"name": "Dana Reed", "title": "Owner", "option_labels": ["Base"]})
    assert r.status_code == 200, r.text
    staff = [m for m in world.sent if "APPROVED" in m["html"]]
    assert CREATOR in [m["to"][0] for m in staff], "the creator is the estimator here"
    assert _held() == [], "an approval is not held (decision 9)"


def test_the_full_estimator_reads_assigned_then_creator_then_publisher(world):
    p = db.get_proposal("p1")
    assert main._estimator_of(p) == CREATOR
    db.execute("update public.drafts set owner_email = null where id = 'p1'")
    assert main._estimator_of(p) == PUBLISHER
    db.execute("update public.portal_proposals set assigned_estimator = 'kyle@wetreadwell.com' "
               "where proposal_id = 'p1'")
    assert main._estimator_of(db.get_proposal("p1")) == "kyle@wetreadwell.com"
