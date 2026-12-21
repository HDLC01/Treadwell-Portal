"""The staff-event outbox (#974) through the REAL app and a REAL Postgres.

test_staff_events.py proves each write site with the database replaced; this file runs the SQL:
schema.sql's portal_staff_events and portal_held_emails, staff_events.record's insert (and its
`on conflict do nothing`), the "events after cursor N" read, the 30-day prune, the slim status
read, and the unanswered-message query that leaves out an out-of-office. Only email and the
network are stubbed.

HOW TO RUN: see test_pg_scope_groups.py (a throwaway local Postgres named by PORTAL_TEST_PG_URL).
Skipped without it.
"""
from __future__ import annotations

from datetime import datetime, timezone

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
    import main
    import staff_events

DANA = "dana@customer.example"
KYLE = "kyle@wetreadwell.com"
SERVICE = "svc-test-token"


@pytest.fixture(scope="module")
def pgdb():
    with pg_fixture.scratch_portal_db("outbox") as pool:
        yield pool


def _draft(label="Base", total=10000.0):
    # Gyp: approved without an e-signature, so the route needs no proposal tool.
    return {"project_name": "Acme HQ", "work_type": "gyp",
            "rooms": [{"name": label, "is_base": True, "bid": {"total": total}}]}


@pytest.fixture
def world(pgdb, monkeypatch):
    db.execute("truncate public.portal_proposals, public.portal_sessions, public.drafts, "
               "public.draft_revisions, public.portal_staff_events restart identity cascade")
    for pid in ("p1", "p2"):
        db.execute("insert into public.drafts (id, data) values (%s, %s)",
                   (pid, Jsonb(_draft())))
        db.create_portal_proposal(pid, "tok-" + pid, DANA, "Dana", "Acme HQ", None, KYLE, True,
                                  None)
    monkeypatch.setattr(email_sender, "_send", lambda *a, **k: True)
    monkeypatch.setattr(email_sender, "notify_team", lambda *a, **k: [KYLE])
    monkeypatch.setattr(config, "PROPOSAL_TOOL_URL", "")
    monkeypatch.setattr(config, "SERVICE_TOKEN", SERVICE)
    client = TestClient(main.app)
    client.cookies.set(config.SESSION_COOKIE, ca.start_session(DANA))
    return client


def _admin(client, method, path, **kw):
    return getattr(client, method)(path, headers={"x-service-token": SERVICE}, **kw)


def _events(client, after=0):
    r = _admin(client, "get", f"/api/admin/staff-events?after={after}")
    assert r.status_code == 200, r.text
    return r.json()


def test_both_tables_exist_with_their_keys(world):
    assert db.q1("select to_regclass('public.portal_staff_events') as t")["t"]
    assert db.q1("select to_regclass('public.portal_held_emails') as t")["t"]
    cols = {r["column_name"] for r in db.qall(
        "select column_name from information_schema.columns "
        "where table_name = 'portal_held_emails'")}
    assert {"to_email", "subject", "html", "attachments", "hold_until", "sent_at"} <= cols


def test_a_customer_question_is_one_row_naming_its_author(world):
    r = world.post("/api/portal/tok-p1/questions", json={"body": "Is the cove base included?"})
    assert r.status_code == 200, r.text
    out = _events(world)
    assert [e["event_type"] for e in out["events"]] == ["customer_message"]
    ev = out["events"][0]
    assert ev["actor_kind"] == "customer" and ev["actor_email"] == DANA
    assert ev["detail"]["author"] == DANA and ev["emailed"] == [KYLE]
    assert ev["detail"]["preview"] == "Is the cove base included?"
    assert ev["project_name"] == "Acme HQ" and ev["occurred_at"]
    assert out["max_id"] == ev["id"]


def test_the_cursor_reads_only_what_came_after_it(world):
    world.post("/api/portal/tok-p1/questions", json={"body": "one"})
    first = _events(world)["max_id"]
    world.post("/api/portal/tok-p2/questions", json={"body": "two"})
    after = _events(world, first)["events"]
    assert [(e["proposal_id"], e["event_type"]) for e in after] == [("p2", "customer_message")]
    assert _events(world, after[0]["id"])["events"] == []


def test_the_same_key_twice_is_one_row(world):
    assert staff_events.record("p1", "customer_message", actor_kind="customer",
                               actor_email=DANA, key="email:abc") is True
    staff_events.record("p1", "customer_message", actor_kind="customer", actor_email=DANA,
                        key="email:abc")
    assert db.q1("select count(*) as n from public.portal_staff_events")["n"] == 1


def test_the_status_answers_are_rows_with_their_details(world):
    world.post("/api/portal/tok-p1/project-status", json={"status": "delayed", "months": 2})
    world.post("/api/portal/tok-p1/project-status", json={"status": "resume"})
    world.post("/api/portal/tok-p2/project-status",
               json={"status": "not_moving_forward", "reason": "price", "note": "Too high"})
    evs = _events(world)["events"]
    assert [(e["proposal_id"], e["event_type"]) for e in evs] == [
        ("p1", "customer_delayed"), ("p1", "customer_back_on"), ("p2", "customer_not_moving")]
    assert evs[0]["detail"]["months"] == 2 and evs[0]["detail"]["until"]
    assert evs[2]["detail"]["note"] == "Too high" and evs[2]["detail"]["reason"]


def test_approve_then_staff_lost_then_reopen_never_says_approved_twice(world):
    r = world.post("/api/portal/tok-p1/approve",
                   json={"name": "Dana Reed", "title": "Owner", "option_labels": ["Base"]})
    assert r.status_code == 200, r.text
    lost = _admin(world, "post", "/api/admin/proposal/p1/status",
                  json={"status": "closed_lost", "reason": "price", "note": "Went elsewhere",
                        "by": KYLE})
    assert lost.status_code == 200, lost.text
    back = _admin(world, "post", "/api/admin/proposal/p1/status",
                  json={"status": "active", "by": KYLE})
    assert back.status_code == 200, back.text
    assert db.get_proposal("p1")["proposal_status"] == "approved", "the reopen restores Approved"
    types = [e["event_type"] for e in _events(world)["events"] if e["proposal_id"] == "p1"]
    assert types.count("proposal_approved") == 1, types
    assert "proposal_lost" in types and types[-1] == "proposal_reopened"
    reopened = _events(world)["events"][-1]
    assert reopened["actor_kind"] == "staff" and reopened["actor_email"] == KYLE


def test_delete_is_a_row_and_restore_is_not(world):
    assert _admin(world, "post", "/api/admin/proposal/p2/delete", json={"by": KYLE}).json()["ok"]
    assert _admin(world, "post", "/api/admin/proposal/p2/restore", json={"by": KYLE}).json()["ok"]
    types = [e["event_type"] for e in _events(world)["events"]]
    assert types == ["proposal_deleted"]


def test_contacts_are_a_row_on_every_submit(world):
    body = {"contacts": [{"role": "primary", "name": "Dana Reed", "email": DANA}]}
    assert world.post("/api/portal/tok-p1/contacts", json=body).status_code == 200
    assert world.post("/api/portal/tok-p1/contacts", json=body).status_code == 200
    evs = [e for e in _events(world)["events"] if e["event_type"] == "contacts_received"]
    assert len(evs) == 2 and evs[0]["detail"] == {"count": 1}


def test_deposit_received_names_the_staff_member(world):
    r = _admin(world, "post", "/api/admin/proposal/p1/deposit-received", json={"by": KYLE})
    assert r.status_code == 200, r.text
    ev = _events(world)["events"][-1]
    assert ev["event_type"] == "deposit_received" and ev["actor_email"] == KYLE


def test_the_slim_status_read(world):
    db.add_message("p1", "customer", DANA, "Out of office until Monday.", msg_type="text",
                   meta={"source": "email", "auto_reply": True})
    assert "p1" not in db.unread_counts(), "an out-of-office is nobody's question"
    db.add_message("p1", "customer", DANA, "When can you start?", msg_type="text")
    db.add_message("p1", "staff", None, "Signed contract attached.", msg_type="text",
                   meta={"system_doc": True})
    assert db.unread_counts()["p1"] == 1, "the contract row is not an answer"
    db.execute("update public.portal_proposals set followup_paused_until = '2027-02-01' "
               "where proposal_id = 'p2'")
    r = _admin(world, "get", "/api/admin/proposal-status")
    assert r.status_code == 200, r.text
    rows = {x["proposal_id"]: x for x in r.json()["proposals"]}
    assert rows["p1"]["sent"] is True and rows["p1"]["unanswered"] == 1
    assert rows["p1"]["oldest_unanswered_at"] and rows["p2"]["oldest_unanswered_at"] is None
    assert rows["p1"]["estimator_email"] == KYLE
    assert rows["p2"]["followup_state"]["paused_until"].startswith("2027-02-01")
    # #975: whether a deposit is due, for the bell's 7-day "deposit not in" check.
    assert rows["p1"]["deposit_required"] is True and rows["p1"]["deposit_requested_at"] is None
    db.execute("update public.portal_proposals set deposit_required = false, "
               "deposit_requested_at = '2026-12-16 15:00+00' where proposal_id = 'p2'")
    rows = {x["proposal_id"]: x for x in _admin(world, "get", "/api/admin/proposal-status")
            .json()["proposals"]}
    assert rows["p2"]["deposit_required"] is False
    assert rows["p2"]["deposit_requested_at"].startswith("2026-12-16T15:00")
    db.delete_proposal("p2")
    rows = {x["proposal_id"] for x in _admin(world, "get", "/api/admin/proposal-status")
            .json()["proposals"]}
    assert rows == {"p1"}, "a deleted proposal is not on the status read"


def test_a_scope_awaiting_its_combined_send_is_not_sent(world):
    db.execute("insert into public.drafts (id, data) values ('s1', %s)", (Jsonb(_draft()),))
    db.create_portal_proposal("s1", "tok-s1", DANA, "Dana", "Acme HQ", None, KYLE, True, None,
                              "g-1", "Lab 1")
    rows = {x["proposal_id"]: x for x in _admin(world, "get", "/api/admin/proposal-status")
            .json()["proposals"]}
    assert rows["s1"]["sent"] is False and rows["s1"]["scope_group"] == "g-1"
    db.mark_last_sent("s1")
    rows = {x["proposal_id"]: x for x in _admin(world, "get", "/api/admin/proposal-status")
            .json()["proposals"]}
    assert rows["s1"]["sent"] is True


def test_a_send_that_reached_nobody_is_not_sent_until_one_does(world, monkeypatch):
    """A publish stamps last_sent_at even when every address failed; the bell's bid-date check
    must still treat that Project as unsent, or its "Bid date today" and "Overdue" go quiet while
    the Customer has nothing."""
    db.execute("insert into public.drafts (id, data) values ('p3', %s)",
               (Jsonb(dict(_draft(), contact_email=DANA, contact_name="Dana")),))
    monkeypatch.setattr(email_sender, "_send", lambda *a, **k: False)
    r = _admin(world, "post", "/api/admin/publish", json={"draft_id": "p3", "by": KYLE})
    assert r.status_code == 200 and r.json()["emailed"] == [], r.text
    rows = {x["proposal_id"]: x for x in _admin(world, "get", "/api/admin/proposal-status")
            .json()["proposals"]}
    assert rows["p3"]["sent"] is False

    monkeypatch.setattr(email_sender, "_send", lambda *a, **k: True)
    r = _admin(world, "post", "/api/admin/publish", json={"draft_id": "p3", "by": KYLE})
    assert r.status_code == 200 and r.json()["emailed"] == [DANA], r.text
    rows = {x["proposal_id"]: x for x in _admin(world, "get", "/api/admin/proposal-status")
            .json()["proposals"]}
    assert rows["p3"]["sent"] is True


def test_prune_keeps_what_the_cursor_has_not_passed_and_what_is_recent(world):
    for n in range(3):
        staff_events.record("p1", "customer_message", actor_kind="customer", actor_email=DANA,
                            key=f"k{n}")
    db.execute("update public.portal_staff_events set created_at = now() - interval '31 days'")
    staff_events.record("p1", "customer_message", actor_kind="customer", actor_email=DANA,
                        key="fresh")
    ids = [r["id"] for r in db.qall("select id from public.portal_staff_events order by id")]
    r = _admin(world, "post", "/api/admin/staff-events/prune", json={"through": ids[1]})
    assert r.json() == {"ok": True, "deleted": 2}
    left = [r["id"] for r in db.qall("select id from public.portal_staff_events order by id")]
    assert left == ids[2:], "the unread old row and the fresh row stay"


# ── the failure rows (#977) ──────────────────────────────────────────────────
def test_a_row_about_no_one_proposal_is_stored_and_read_back(world):
    assert staff_events.record("", "team_email_failed", detail={"step": "approved", "missed": 2},
                               key="team_email_failed:approved:-:2026-12-15T16") is True
    (ev,) = _events(world)["events"]
    assert ev["proposal_id"] == "" and ev["event_type"] == "team_email_failed"
    assert ev["project_name"] is None and ev["detail"] == {"step": "approved", "missed": 2}


def test_a_send_that_reached_nobody_is_a_delivery_failed_row(world, monkeypatch):
    db.execute("insert into public.drafts (id, data) values ('p4', %s)",
               (Jsonb(dict(_draft(), contact_email=DANA, contact_name="Dana")),))
    monkeypatch.setattr(email_sender, "_send", lambda *a, **k: False)
    r = _admin(world, "post", "/api/admin/publish", json={"draft_id": "p4", "by": KYLE})
    assert r.status_code == 200, r.text
    rows = [e for e in _events(world)["events"] if e["proposal_id"] == "p4"]
    assert [e["event_type"] for e in rows] == ["delivery_failed"]
    assert rows[0]["actor_email"] == KYLE and rows[0]["detail"]["to"] == DANA


def test_the_follow_up_worker_heartbeat_round_trips_through_portal_settings(world, monkeypatch):
    import followup_worker
    monkeypatch.setenv("FOLLOWUP_AUTOMATION_ENABLED", "true")
    monkeypatch.setenv("FOLLOWUP_TICK_SECONDS", "900")
    status = _admin(world, "get", "/api/admin/proposal-status").json()
    assert status["followup_worker"] == {"enabled": True, "heartbeat_at": None,
                                         "tick_seconds": 900}, "never ticked: no heartbeat"
    at = datetime(2026, 12, 15, 16, 0, tzinfo=timezone.utc)
    followup_worker._stamp_heartbeat(at)
    followup_worker._stamp_heartbeat(at)
    status = _admin(world, "get", "/api/admin/proposal-status").json()
    assert status["followup_worker"]["heartbeat_at"] == at.isoformat()


def test_the_outbox_routes_need_the_service_token(world):
    assert world.get("/api/admin/staff-events").status_code == 401
    assert world.get("/api/admin/proposal-status").status_code == 401
    assert world.post("/api/admin/staff-events/prune", json={"through": 5}).status_code == 401
