"""POST /api/inbound/resend — the routing decisions, end to end through the
endpoint with the DB and Resend stubbed out.

The pure helpers live in test_inbound.py; what's here is the part that decides
what an arriving email BECOMES: a customer message, a staff reply relayed to the
customer, a forward to the roster, or nothing. Signature verification is stubbed
(it has its own tests) so each case is only about routing.
"""
import json

import pytest
from fastapi.testclient import TestClient

import config

PRIMARY = "notify.wetreadwell.com"
LEGACY = "piaxenoizh.resend.app"
TOKEN = "tokABC123"
PID = "pid-0001"
CUSTOMER = "customer@example.com"
STAFF = "kyle@wetreadwell.com"


def ses(domain, dmarc="pass"):
    """The verdict SES really puts on the top of an inbound message (format read off live mail)."""
    return (f"amazonses.com; spf=pass (spfCheck: domain of {domain} designates 1.2.3.4 as permitted "
            f"sender) client-ip=1.2.3.4; envelope-from=x@{domain}; dkim=pass header.i=@{domain}; "
            f"dmarc={dmarc} header.from={domain};")


PROPOSAL = {"proposal_id": PID, "token": TOKEN, "project_name": "Test Project",
            "customer_email": CUSTOMER}


@pytest.fixture
def env(monkeypatch):
    """Stub the webhook's whole outside world and record what it tried to do."""
    import main
    import email_sender
    import inbound

    calls = {"messages": [], "sends": [], "reply_notifications": []}

    monkeypatch.setattr(config, "RESEND_WEBHOOK_SECRET", "whsec_test")
    monkeypatch.setattr(config, "RESEND_API_KEY", "re_test")
    monkeypatch.setattr(config, "EMAIL_FROM", f"Treadwell <proposals@{PRIMARY}>")
    monkeypatch.setattr(config, "RESEND_INBOUND_DOMAIN", PRIMARY)
    monkeypatch.setattr(config, "RESEND_INBOUND_LEGACY_DOMAINS", [LEGACY])
    monkeypatch.setattr(config, "RESEND_INBOUND_DOMAINS", [PRIMARY, LEGACY])
    monkeypatch.setattr(config, "INBOUND_SENDER_FALLBACK", True)
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", "https://portal.example.com")

    monkeypatch.setattr(main.inbound, "verify_svix", lambda *a, **k: True)
    monkeypatch.setattr(main.db, "get_proposal_by_token",
                        lambda t: dict(PROPOSAL) if t == TOKEN else None)
    monkeypatch.setattr(main.db, "get_proposal_by_token_ci",
                        lambda t: dict(PROPOSAL) if (t or "").lower() == TOKEN.lower() else None)
    monkeypatch.setattr(main.db, "list_proposals_by_email", lambda e: [])
    monkeypatch.setattr(main.db, "has_email_message", lambda pid, eid: False)
    monkeypatch.setattr(main.db, "get_recipients", lambda pid: [CUSTOMER])
    monkeypatch.setattr(main.db, "add_message",
                        lambda *a, **k: calls["messages"].append({"args": a, "kwargs": k}))
    # Optional proposal_id, matching the real signature: the endpoint re-checks the roster
    # once it knows the project, so this project's per-project additions count too.
    monkeypatch.setattr(email_sender, "staff_emails", lambda proposal_id=None: {STAFF})
    monkeypatch.setattr(email_sender, "_resolve_notify", lambda *a, **k: ["bids@wetreadwell.com"])
    monkeypatch.setattr(email_sender, "_send",
                        lambda to, subj, html_body, *a, **k:
                        calls["sends"].append({"to": to, "subject": subj, "html": html_body,
                                               "reply_to": k.get("reply_to"),
                                               "headers": k.get("headers")}) or True)
    monkeypatch.setattr(
        email_sender, "send_reply_notification",
        lambda email, url, project, reply_to=None, message=None, token=None:
        calls["reply_notifications"].append({"to": email, "reply_to": reply_to,
                                            "message": message, "token": token}) or True)

    # A real inbound payload carries an SPF/DKIM verdict from the receiving MTA;
    # the staff path is gated on it, so the default fixture supplies a passing one.
    # Tests that care about spoofing override calls["headers"].
    calls["headers"] = {"authentication-results": ses("example.com")}

    def fake_get(url, headers=None, timeout=None):
        class R:
            def raise_for_status(self):
                return None

            def json(self):
                return {"text": calls.get("body", "Sounds good, go ahead."),
                        "headers": calls.get("headers")}
        return R()

    monkeypatch.setattr(main.httpx, "get", fake_get)
    calls["client"] = TestClient(main.app)
    calls["inbound"] = inbound
    return calls


def post(env, to, sender, subject="Re: Your proposal"):
    return env["client"].post("/api/inbound/resend", json={
        "type": "email.received",
        "data": {"email_id": "em_test_1", "to": to, "from": sender, "subject": subject},
    })


# ── the customer replies ─────────────────────────────────────────────────────
def test_customer_reply_files_to_thread_and_forwards_with_proposal_reply_to(env):
    r = post(env, [f"{TOKEN}@{PRIMARY}"], CUSTOMER)
    assert r.status_code == 200 and r.json()["verified"] is True
    (msg,) = env["messages"]
    assert msg["args"][1] == "customer" and msg["args"][2] == CUSTOMER
    assert msg["kwargs"]["meta"]["email_id"] == "em_test_1"
    # The forward's Reply-To is the PROPOSAL, not the customer: a staff reply from
    # their own inbox comes back through the webhook instead of going direct.
    (fwd,) = env["sends"]
    assert fwd["reply_to"] == f"{TOKEN}@{PRIMARY}"


def test_reply_to_a_retired_receiving_domain_still_lands(env):
    """The whole point of the legacy list — Reply-To addresses already sitting in
    customers' inboxes keep working after the branded domain takes over."""
    r = post(env, [f"{TOKEN}@{LEGACY}"], CUSTOMER)
    assert r.json()["verified"] is True
    assert env["messages"][0]["args"][1] == "customer"


def test_unverified_sender_is_forwarded_but_never_posted(env):
    r = post(env, [f"{TOKEN}@{PRIMARY}"], "stranger@elsewhere.com")
    assert r.json()["verified"] is False
    assert env["messages"] == []
    (fwd,) = env["sends"]
    assert "UNVERIFIED SENDER" in fwd["html"]
    assert fwd["reply_to"] == "stranger@elsewhere.com"


# ── staff replies by email (the new path) ────────────────────────────────────
def test_staff_reply_posts_as_staff_and_notifies_the_customer(env, monkeypatch):
    """Only with the path switched on (INBOUND_STAFF_EMAIL_POSTS) and a verified wetreadwell.com."""
    monkeypatch.setattr(config, "INBOUND_STAFF_EMAIL_POSTS", True)
    env["headers"] = {"authentication-results": ses("wetreadwell.com")}
    r = post(env, [f"{TOKEN}@{PRIMARY}"], f"Kyle Loseke <{STAFF}>")
    assert r.json()["staff"] is True
    (msg,) = env["messages"]
    assert msg["args"][1] == "staff" and msg["args"][2] == STAFF
    # Customer is notified exactly as if the reply had been typed in the portal.
    (note,) = env["reply_notifications"]
    assert note["to"] == CUSTOMER and note["reply_to"] == f"{TOKEN}@{PRIMARY}"
    assert "Sounds good" in note["message"]
    # And the roster is NOT re-emailed — it's where the reply came from.
    assert env["sends"] == []


def test_staff_membership_is_case_insensitive_via_roster(env, monkeypatch):
    monkeypatch.setattr(config, "INBOUND_STAFF_EMAIL_POSTS", True)
    env["headers"] = {"authentication-results": ses("wetreadwell.com")}
    r = post(env, [f"{TOKEN}@{PRIMARY}"], "KYLE@WeTreadwell.com")
    assert r.json()["staff"] is True
    assert env["messages"][0]["args"][1] == "staff"


def test_forged_staff_from_cannot_speak_as_treadwell(env, monkeypatch):
    """Roster membership alone must not grant the privileged path — a From header is
    forgeable and svix only proves the webhook came from Resend. Without a passing
    SPF/DKIM verdict the message is demoted, never posted as Treadwell."""
    monkeypatch.setattr(config, "INBOUND_STAFF_EMAIL_POSTS", True)
    env["headers"] = {"authentication-results": ses("wetreadwell.com", dmarc="fail")}
    r = post(env, [f"{TOKEN}@{PRIMARY}"], STAFF)
    assert "staff" not in r.json()
    # Not posted as Treadwell, and the customer was never emailed on its behalf.
    assert env["reply_notifications"] == []
    assert [m for m in env["messages"] if m["args"][1] == "staff"] == []
    # Staff still see it — it goes out as an unverified-sender forward.
    (fwd,) = env["sends"]
    assert "UNVERIFIED SENDER" in fwd["html"]


def test_missing_auth_verdict_also_demotes_staff(env, monkeypatch):
    """Absent header → fail closed. The cost is a roster forward; the alternative
    is letting a forged From post into a customer's thread."""
    monkeypatch.setattr(config, "INBOUND_STAFF_EMAIL_POSTS", True)
    env["headers"] = None
    r = post(env, [f"{TOKEN}@{PRIMARY}"], STAFF)
    assert "staff" not in r.json()
    assert env["reply_notifications"] == []


# ── routing by threading header (the clean-address mechanism) ─────────────────
def test_reply_to_the_clean_address_routes_by_thread_header(env):
    """The address carries no token at all — the proposal comes from the Message-ID
    we stamped on the outbound email and Gmail echoed back in References."""
    import email_sender
    env["headers"] = {
        "authentication-results": "spf=pass; dkim=pass",
        "references": ["<treadwell-portal.02c9e3ca878badf6ec1121e7@wetreadwell.com>",
                       email_sender.proposal_anchor(TOKEN)],
    }
    r = post(env, [f"proposals@{PRIMARY}"], CUSTOMER)
    assert r.json()["verified"] is True
    (msg,) = env["messages"]
    assert msg["args"][0] == PID and msg["args"][1] == "customer"


def test_thread_header_wins_over_sender_matching(env, monkeypatch):
    """Header routing is exact; sender matching is a guess. The exact one must win
    even when the sender maps cleanly to a different proposal."""
    import main
    import email_sender
    monkeypatch.setattr(main.db, "list_proposals_by_email",
                        lambda e: [dict(PROPOSAL, proposal_id="WRONG-PID")])
    env["headers"] = {"authentication-results": "spf=pass; dkim=pass",
                      "in-reply-to": email_sender.proposal_anchor(TOKEN)}
    post(env, [f"proposals@{PRIMARY}"], CUSTOMER)
    assert env["messages"][0]["args"][0] == PID


def test_clean_address_with_no_thread_header_falls_back_to_sender(env, monkeypatch):
    """A freshly composed email to proposals@ has no thread to follow."""
    import main
    monkeypatch.setattr(main.db, "list_proposals_by_email",
                        lambda e: [dict(PROPOSAL)] if e == CUSTOMER else [])
    env["headers"] = {"authentication-results": ses("example.com")}
    r = post(env, [f"proposals@{PRIMARY}"], CUSTOMER)
    assert r.json()["verified"] is True
    assert env["messages"][0]["args"][1] == "customer"


# ── loop and auto-responder guards ───────────────────────────────────────────
def test_mail_from_ourselves_is_ignored(env):
    r = post(env, [f"{TOKEN}@{PRIMARY}"], f"proposals@{PRIMARY}")
    assert r.json()["ignored"] == "own_address"
    assert env["messages"] == [] and env["sends"] == []


def test_customer_auto_reply_is_recorded_but_not_forwarded(env):
    r = post(env, [f"{TOKEN}@{PRIMARY}"], CUSTOMER, subject="Automatic reply: away")
    assert r.json()["ignored"] == "auto_reply"
    assert len(env["messages"]) == 1        # the record is kept
    assert env["sends"] == []               # nobody is paged for an out-of-office


def test_staff_auto_reply_never_reaches_the_customer(env):
    r = post(env, [f"{TOKEN}@{PRIMARY}"], STAFF, subject="Out of Office")
    assert r.json()["ignored"] == "auto_reply"
    assert env["messages"] == [] and env["reply_notifications"] == []


# ── mail with no token in the address ────────────────────────────────────────
def test_mail_to_the_branded_address_is_matched_by_sender(env, monkeypatch):
    """Someone replies to proposals@ (or a reply loses its token): match the
    sender to exactly one proposal and file it there."""
    import main
    monkeypatch.setattr(main.db, "list_proposals_by_email",
                        lambda e: [dict(PROPOSAL)] if e == CUSTOMER else [])
    r = post(env, [f"proposals@{PRIMARY}"], CUSTOMER)
    assert r.json()["verified"] is True
    assert env["messages"][0]["args"][1] == "customer"


def test_ambiguous_sender_is_forwarded_not_guessed(env, monkeypatch):
    import main
    monkeypatch.setattr(main.db, "list_proposals_by_email",
                        lambda e: [dict(PROPOSAL), dict(PROPOSAL, proposal_id="pid-0002")])
    r = post(env, [f"proposals@{PRIMARY}"], CUSTOMER)
    assert r.json()["unmatched"] is True
    assert env["messages"] == []
    (fwd,) = env["sends"]
    assert "UNMATCHED" in fwd["html"] and "no single proposal" in fwd["html"]
    assert "Sounds good" in fwd["html"]          # staff can read it and route it


def test_unknown_sender_to_branded_address_is_forwarded(env):
    r = post(env, [f"hello@{PRIMARY}"], "someone@random.com")
    assert r.json()["unmatched"] is True
    (fwd,) = env["sends"]
    assert "UNMATCHED" in fwd["html"]
    assert fwd["reply_to"] == "someone@random.com"


def test_staff_emailing_the_branded_address_goes_to_a_human(env, monkeypatch):
    """Sender-matching must never speak for staff: a staff member's address is on
    proposals as a notify recipient, not as the customer."""
    import main
    monkeypatch.setattr(main.db, "list_proposals_by_email", lambda e: [dict(PROPOSAL)])
    r = post(env, [f"proposals@{PRIMARY}"], STAFF)
    assert r.json()["unmatched"] is True
    assert env["messages"] == [] and env["reply_notifications"] == []


def test_fallback_off_drops_untokened_mail(env, monkeypatch):
    """Staging's posture: it shares the Resend account with production, so with the
    fallback off it must neither file nor forward mail it can't match by token."""
    monkeypatch.setattr(config, "INBOUND_SENDER_FALLBACK", False)
    r = post(env, [f"proposals@{PRIMARY}"], CUSTOMER)
    assert r.json()["ignored"] == "no_match"
    assert env["messages"] == [] and env["sends"] == []


def test_legacy_domain_never_uses_sender_matching(env, monkeypatch):
    """Prod ignores non-token mail on the shared domain — that's what stops a
    staging tester's reply being matched into a production proposal."""
    import main
    monkeypatch.setattr(main.db, "list_proposals_by_email", lambda e: [dict(PROPOSAL)])
    r = post(env, [f"some-staging-token@{LEGACY}"], CUSTOMER)
    assert r.json()["ignored"] == "no_match"
    assert env["messages"] == [] and env["sends"] == []


# ── plumbing that must keep working ──────────────────────────────────────────
def test_duplicate_delivery_is_dropped(env, monkeypatch):
    import main
    monkeypatch.setattr(main.db, "has_email_message", lambda pid, eid: True)
    r = post(env, [f"{TOKEN}@{PRIMARY}"], CUSTOMER)
    assert r.json()["ignored"] == "duplicate"
    assert env["messages"] == []


def test_body_fetch_failure_returns_500_so_svix_retries(env, monkeypatch):
    import main

    def boom(url, headers=None, timeout=None):
        raise RuntimeError("resend down")

    monkeypatch.setattr(main.httpx, "get", boom)
    r = post(env, [f"{TOKEN}@{PRIMARY}"], CUSTOMER)
    assert r.status_code == 500
    assert env["messages"] == []


def test_quoted_history_is_stripped_before_it_reaches_the_thread(env):
    env["body"] = "Yes, proceed.\n\nOn Thu, Jul 30 Treadwell <x@y> wrote:\n> old thread"
    post(env, [f"{TOKEN}@{PRIMARY}"], CUSTOMER)
    assert env["messages"][0]["args"][3] == "Yes, proceed."


def test_not_configured_without_a_signing_secret(env, monkeypatch):
    monkeypatch.setattr(config, "RESEND_WEBHOOK_SECRET", "")
    r = post(env, [f"{TOKEN}@{PRIMARY}"], CUSTOMER)
    assert r.status_code == 503


# -- security audit, 2026-09-28: a forged sender cannot speak for anyone ---------------------------
def test_staff_email_is_forwarded_not_posted_while_the_path_is_off(env, monkeypatch):
    """The off switch. Even a fully verified staff email is then not posted as Treadwell nor emailed
    to the customer: it goes to the roster like any other message.

    Mutation: ignore INBOUND_STAFF_EMAIL_POSTS -- the customer is emailed."""
    monkeypatch.setattr(config, "INBOUND_STAFF_EMAIL_POSTS", False)
    env["headers"] = {"authentication-results": ses("wetreadwell.com")}
    r = post(env, [f"{TOKEN}@{PRIMARY}"], STAFF)
    assert "staff" not in r.json()
    assert env["reply_notifications"] == []
    assert [m for m in env["messages"] if m["args"][1] == "staff"] == []
    assert len(env["sends"]) == 1


FAIL_TOP = ses("wetreadwell.com", dmarc="fail")
FORGED = [
    ("a pass header the sender wrote, below the real one",
     {"authentication-results": [FAIL_TOP, ses("wetreadwell.com")]}),
    ("the same, handed over as a JSON-array string",
     {"authentication-results": json.dumps([FAIL_TOP, ses("wetreadwell.com")])}),
    ("an ARC header that even claims to be from SES", {"arc-authentication-results": ses("wetreadwell.com")}),
    ("a pass only in an ARC header", {"arc-authentication-results":
     "i=1; mx.microsoft.com 1; spf=pass; dmarc=pass header.from=wetreadwell.com; dkim=pass"}),
    ("a pass written by some other server", {"authentication-results":
     "mx.attacker.example; spf=pass; dkim=pass; dmarc=pass header.from=wetreadwell.com"}),
    ("SPF and DKIM pass, but for a different domain", {"authentication-results":
     "amazonses.com; spf=pass; dkim=pass header.i=@attacker.example; dmarc=pass header.from=attacker.example"}),
]


@pytest.mark.parametrize("why, headers", FORGED)
def test_a_forged_verdict_never_opens_the_staff_path(env, monkeypatch, why, headers):
    """Every way the old check could be satisfied without the mail really coming from us.

    Mutation: read every Authentication-Results/ARC value (the old check) -- the first rows post
    as staff."""
    monkeypatch.setattr(config, "INBOUND_STAFF_EMAIL_POSTS", True)
    env["headers"] = headers
    r = post(env, [f"{TOKEN}@{PRIMARY}"], STAFF)
    assert "staff" not in r.json(), why
    assert env["reply_notifications"] == [], why


def test_a_forged_customer_from_is_not_posted_by_a_sender_match(env, monkeypatch):
    """A sender match picks the proposal by the From address alone. Without the receiving server
    verifying the customer's domain, it is forwarded to staff as unverified, never posted as them.

    Mutation: drop sender_ok from `verified` -- the forged message lands in the thread."""
    import main
    monkeypatch.setattr(main.db, "list_proposals_by_email",
                        lambda e: [dict(PROPOSAL)] if e == CUSTOMER else [])
    env["headers"] = {"authentication-results": ses("example.com", dmarc="fail")}
    r = post(env, [f"proposals@{PRIMARY}"], CUSTOMER)
    assert r.json()["verified"] is False
    assert env["messages"] == []
    (fwd,) = env["sends"]
    assert "UNVERIFIED SENDER" in fwd["html"]


# ── the staff-event outbox (#974) ────────────────────────────────────────────
def test_a_verified_customer_reply_is_one_message_row_keyed_on_the_email(env, outbox):
    post(env, [f"{TOKEN}@{PRIMARY}"], CUSTOMER)
    assert [(e["event_type"], e["actor_email"], e["event_key"]) for e in outbox] == [
        ("customer_message", CUSTOMER, "email:em_test_1")]
    assert outbox[0]["detail"]["source"] == "email" and outbox[0]["detail"]["author"] == CUSTOMER
    assert outbox[0]["detail"]["preview"] == "Sounds good, go ahead."
    assert outbox[0]["emailed"] == ["bids@wetreadwell.com"]


def test_an_out_of_office_and_an_unverified_sender_write_nothing(env, outbox):
    post(env, [f"{TOKEN}@{PRIMARY}"], CUSTOMER, subject="Automatic reply: away")
    post(env, [f"{TOKEN}@{PRIMARY}"], "stranger@elsewhere.com")
    assert outbox == []


# ── bounces, spam complaints and lost emails (#977) ──────────────────────────
# Resend's bounce and complaint events reach the same webhook once they are switched on in its
# dashboard. Both environments get every event of the account, so only an address on a proposal in
# THIS database writes a row.
def event(env, kind, to, **data):
    return env["client"].post("/api/inbound/resend", json={
        "type": kind, "data": dict({"email_id": "em_out_7", "to": to,
                                    "from": f"proposals@{PRIMARY}"}, **data)})


@pytest.fixture
def on_a_proposal(monkeypatch):
    import main
    monkeypatch.setattr(main.db, "list_proposals_by_email",
                        lambda e: [dict(PROPOSAL), dict(PROPOSAL, proposal_id="pid-older")]
                        if e == CUSTOMER else [])


def test_a_bounce_is_a_row_on_the_newest_proposal_of_that_address(env, outbox, on_a_proposal):
    r = event(env, "email.bounced", [CUSTOMER],
              bounce={"type": "Permanent", "subType": "General", "message": "Mailbox does not exist"})
    assert r.status_code == 200 and r.json() == {"ok": True, "recorded": 1}
    assert [(e["event_type"], e["proposal_id"], e["actor_kind"]) for e in outbox] == [
        ("email_bounced", PID, "system")]
    assert outbox[0]["detail"] == {"to": CUSTOMER, "reason": "Mailbox does not exist"}
    assert outbox[0]["event_key"] == f"email_bounced:em_out_7:{CUSTOMER}"
    assert env["messages"] == [] and env["sends"] == [], "a bounce files and forwards nothing"


def test_a_bounce_names_who_sent_the_proposal(env, outbox, monkeypatch):
    """The bell rings the sender and the estimator; the sender rides the detail, the actor stays
    the system."""
    import main
    monkeypatch.setattr(main.db, "list_proposals_by_email",
                        lambda e: [dict(PROPOSAL, published_by="RJ@wetreadwell.com")])
    event(env, "email.bounced", [CUSTOMER], bounce={"message": "Mailbox full"})
    assert [(e["actor_kind"], e["detail"]) for e in outbox] == [
        ("system", {"to": CUSTOMER, "reason": "Mailbox full", "sender": "rj@wetreadwell.com"})]


def test_a_bounce_without_an_email_id_is_keyed_on_the_webhook_delivery(env, outbox, on_a_proposal):
    """Svix repeats the same svix-id when it redelivers, so the outbox writes one row."""
    for _ in range(2):
        env["client"].post("/api/inbound/resend", headers={"svix-id": "msg_2abc"},
                           json={"type": "email.bounced", "data": {"to": [CUSTOMER]}})
    keys = [e["event_key"] for e in outbox]
    assert keys == [f"email_bounced:svix-msg_2abc:{CUSTOMER}"] * 2, "one key: the table keeps one"


def test_a_spam_complaint_is_a_row_too(env, outbox, on_a_proposal):
    event(env, "email.complained", [f"Dana <{CUSTOMER}>"])
    assert [(e["event_type"], e["detail"]) for e in outbox] == [
        ("email_complained", {"to": CUSTOMER})]


def test_a_bounce_from_the_other_environment_or_a_staff_address_writes_nothing(
        env, outbox, monkeypatch):
    """A staff address can be on a proposal (a notify recipient), and a team email to it bouncing is
    not a customer's delivery failing."""
    import main
    monkeypatch.setattr(main.db, "list_proposals_by_email",
                        lambda e: [dict(PROPOSAL)] if e in (CUSTOMER, STAFF) else [])
    r = event(env, "email.bounced", ["nobody@elsewhere.com", STAFF], bounce={"message": "x"})
    assert r.json() == {"ok": True, "recorded": 0}
    assert outbox == []


def test_other_delivery_events_are_still_ignored(env, outbox, on_a_proposal):
    r = event(env, "email.delivered", [CUSTOMER])
    assert r.json() == {"ok": True, "ignored": "event_type"}
    assert outbox == []


def test_a_matched_email_that_cannot_be_fetched_is_an_inbound_lost_row(env, outbox, monkeypatch):
    import main

    def down(url, headers=None, timeout=None):
        raise RuntimeError("resend is down")
    monkeypatch.setattr(main.httpx, "get", down)
    r = post(env, [f"{TOKEN}@{PRIMARY}"], CUSTOMER)
    assert r.status_code == 500, "Svix must still retry"
    r = post(env, [f"{TOKEN}@{PRIMARY}"], CUSTOMER)
    assert [(e["event_type"], e["proposal_id"], e["event_key"]) for e in outbox] == [
        ("inbound_lost", PID, "inbound_lost:em_test_1")] * 2, "keyed: the table keeps one"
    assert outbox[0]["detail"] == {"from": CUSTOMER, "stage": "fetch"}


def test_an_unmatched_email_that_cannot_be_fetched_is_a_system_row(env, outbox, monkeypatch):
    import main

    def down(url, headers=None, timeout=None):
        raise RuntimeError("resend is down")
    monkeypatch.setattr(main.httpx, "get", down)
    post(env, [f"proposals@{PRIMARY}"], CUSTOMER)
    assert [(e["event_type"], e["proposal_id"]) for e in outbox] == [("inbound_lost", "")]


def test_only_the_environment_that_owns_untokened_mail_notes_it(env, outbox, monkeypatch):
    import main

    def down(url, headers=None, timeout=None):
        raise RuntimeError("resend is down")
    monkeypatch.setattr(main.httpx, "get", down)
    monkeypatch.setattr(config, "INBOUND_SENDER_FALLBACK", False)
    post(env, [f"proposals@{PRIMARY}"], CUSTOMER)
    assert outbox == []


def test_a_customer_email_that_cannot_be_filed_is_an_inbound_lost_row(env, outbox, monkeypatch):
    import main

    def refuse(*a, **k):
        raise RuntimeError("database down")
    monkeypatch.setattr(main.db, "add_message", refuse)
    with pytest.raises(RuntimeError):
        post(env, [f"{TOKEN}@{PRIMARY}"], CUSTOMER)
    assert [(e["event_type"], e["detail"]["stage"]) for e in outbox] == [("inbound_lost", "file")]
