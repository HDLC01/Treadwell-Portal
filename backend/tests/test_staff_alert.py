"""The staff alert email endpoint, and the estimator on the money and contacts emails (#976).

POST /api/admin/staff-alert is how the proposal tool's bell emails an Urgent item nobody read
within 15 minutes (spec #967, decision 2): the tool names the people and the notify step, the
portal sends ONE email per person through the same team-email path as every other staff email,
and answers who it reached. Service-token only. The text arrives plain and is escaped here; the
link must be a path on the staff tool, never another site. STAFF_ALERT_EMAILS=off (staging's
default) sends nothing.

The Project's estimator (assigned, else the draft's creator, else whoever published it) is added
to the approved, approve-several, deposit details, deposit received and contacts emails.
"""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import config
import email_sender

KYLE = "kyle@wetreadwell.com"
WILL = "will@wetreadwell.com"
SERVICE = "svc-test-token"


@pytest.fixture
def alert(monkeypatch):
    import main
    box = SimpleNamespace(sent=[], fail=set())
    monkeypatch.setattr(config, "SERVICE_TOKEN", SERVICE)
    monkeypatch.setattr(config, "RESEND_API_KEY", "re_test")
    monkeypatch.setattr(config, "PROPOSAL_TOOL_PUBLIC_URL", "https://tool.example")
    monkeypatch.delenv("STAFF_ALERT_EMAILS", raising=False)

    def send(to, subject, html, headers=None, reply_to=None, attachments=None):
        box.sent.append({"to": list(to), "subject": subject, "html": html, "headers": headers,
                         "reply_to": reply_to})
        return to[0] not in box.fail
    monkeypatch.setattr(email_sender, "_send", send)
    client = TestClient(main.app)

    def post(body, token=SERVICE):
        return client.post("/api/admin/staff-alert", json=body,
                           headers={"x-service-token": token} if token else {})
    box.post = post
    return box


BODY = {"step": "question", "to": [KYLE, WILL], "title": "Dana Reed · Jayhawk",
        "body": "When can you start?", "link": "/portal.html?open=p1&sec=chat",
        "proposal_id": "p1", "is_test": False}


def test_one_email_per_person_naming_who_it_reached(alert):
    r = alert.post(BODY)
    assert r.status_code == 200, r.text
    assert r.json()["emailed"] == [KYLE, WILL] and r.json()["failed"] == []
    assert [m["to"] for m in alert.sent] == [[KYLE], [WILL]]
    m = alert.sent[0]
    assert m["subject"] == "Urgent: Dana Reed · Jayhawk"
    assert "When can you start?" in m["html"]
    assert "https://tool.example/portal.html?open=p1&amp;sec=chat" in m["html"]


def test_a_failed_address_is_named_and_the_rest_still_go(alert):
    alert.fail.add(KYLE)
    r = alert.post(BODY)
    assert r.json()["emailed"] == [WILL] and r.json()["failed"] == [KYLE]


def test_text_is_escaped_and_a_link_to_another_site_is_dropped(alert):
    alert.post(dict(BODY, title="<script>x</script>", body="<b>hi</b>",
                    link="https://evil.example/x"))
    html_out = alert.sent[0]["html"]
    assert "<script>" not in html_out, "the title is the heading, which is not escaped"
    assert "<b>hi</b>" not in html_out
    assert "evil.example" not in html_out
    alert.sent.clear()
    alert.post(dict(BODY, link="//evil.example/x"))
    assert "evil.example" not in alert.sent[0]["html"]


def test_an_address_that_is_not_one_is_named_and_the_rest_still_go(alert):
    """One bad address on a role list must never cost everybody else their email."""
    r = alert.post(dict(BODY, to=[KYLE, "not-an-address"]))
    assert r.status_code == 200, r.text
    assert r.json()["emailed"] == [KYLE] and r.json()["invalid"] == ["not-an-address"]
    assert [m["to"] for m in alert.sent] == [[KYLE]]


def test_nothing_but_bad_addresses_sends_nothing_and_names_them(alert):
    r = alert.post(dict(BODY, to=["not-an-address"]))
    assert r.status_code == 200, r.text
    assert r.json()["emailed"] == [] and r.json()["invalid"] == ["not-an-address"]
    assert alert.sent == []


def test_a_person_with_no_sign_in_is_not_told_about_a_bell(alert):
    outside = "owner@partner.example"
    r = alert.post(dict(BODY, to=[KYLE, outside], no_sign_in=[outside]))
    assert sorted(r.json()["emailed"]) == sorted([KYLE, outside])
    by = {m["to"][0]: m["html"] for m in alert.sent}
    assert "your bell" in by[KYLE] and "proposal tool" in by[KYLE]
    assert "bell" not in by[outside], "they have no bell to open"
    assert "tool.example" not in by[outside], "and no sign-in to follow a link with"
    assert "When can you start?" in by[outside]


def test_a_test_project_says_so_in_the_subject(alert):
    alert.post(dict(BODY, is_test=True))
    assert alert.sent[0]["subject"] == "Urgent (Test): Dana Reed · Jayhawk"


@pytest.mark.parametrize("bad", [
    dict(BODY, step="teleported"),        # a step that is not a notify step
    dict(BODY, step=""),
    dict(BODY, to=[]),
    dict(BODY, to=[KYLE] * 30),           # more people than one alert may name
    dict(BODY, title=""),
])
def test_a_bad_request_sends_nothing(alert, bad):
    r = alert.post(bad)
    assert r.status_code == 400, r.text
    assert alert.sent == []


def test_the_service_token_is_required(alert):
    assert alert.post(BODY, token="wrong").status_code == 401
    assert alert.post(BODY, token=None).status_code == 401
    assert alert.sent == []


def test_switched_off_sends_nothing_and_says_so(alert, monkeypatch):
    monkeypatch.setenv("STAFF_ALERT_EMAILS", "off")
    r = alert.post(BODY)
    assert r.status_code == 200 and r.json()["switched_off"] is True
    assert r.json()["emailed"] == [] and alert.sent == []


def test_every_step_the_endpoint_accepts_is_a_notify_step_or_the_bell_alert_step():
    assert set(email_sender.STAFF_ALERT_STEPS) == \
        set(email_sender.NOTIFY_STEP_IDS) | {email_sender.ALERT_STEP}
    assert email_sender.ALERT_STEP not in email_sender.NOTIFY_STEP_IDS, \
        "the bell alert is not a roster column: the tool chose the people"


# ── the Project's estimator on the money and contacts emails ────────────────
@pytest.fixture
def spy(monkeypatch):
    """Who each team email was resolved with: (step, assigned_estimator)."""
    import main
    calls = []
    monkeypatch.setattr(email_sender, "_resolve_notify",
                        lambda kind, pid=None, est=None: calls.append((kind, est)) or [])
    monkeypatch.setattr(main.db, "draft_owner_email", lambda pid: "creator@wetreadwell.com")
    return calls


@pytest.mark.parametrize("p,want", [
    ({"assigned_estimator": KYLE, "published_by": "pub@wetreadwell.com"}, KYLE),
    ({"assigned_estimator": None, "published_by": "pub@wetreadwell.com"},
     "creator@wetreadwell.com"),
])
def test_the_full_estimator_is_assigned_then_creator(spy, p, want):
    import main
    assert main._estimator_of(dict(p, proposal_id="p1")) == want


def test_switched_off_no_estimator_is_added_to_the_step_emails(spy, monkeypatch):
    """FULL_ESTIMATOR_EMAILS=off (staging's default): the approval, deposit and contacts emails
    reach the roster only, as before #976, so a Test project's estimator is not emailed there."""
    import main
    monkeypatch.setenv("FULL_ESTIMATOR_EMAILS", "off")
    assert main._estimator_of({"proposal_id": "p1", "assigned_estimator": KYLE}) is None
    assert main._estimator_of({"proposal_id": "p1", "published_by": "pub@wetreadwell.com"}) is None


@pytest.mark.parametrize("switch,want", [("on", "creator@wetreadwell.com"), ("off", None)])
def test_a_question_keeps_its_assigned_estimator_whatever_the_switch(spy, monkeypatch, switch,
                                                                     want):
    """The chat question reached the assigned estimator before #976; switched off it still does,
    and only the creator and publisher fallback goes."""
    import main
    monkeypatch.setenv("FULL_ESTIMATOR_EMAILS", switch)
    assert main._question_estimator({"proposal_id": "p1", "assigned_estimator": KYLE}) == KYLE
    assert main._question_estimator({"proposal_id": "p1"}) == want


def test_with_no_creator_the_publisher_is_the_estimator(monkeypatch):
    import main
    monkeypatch.setattr(main.db, "draft_owner_email", lambda pid: None)
    assert main._estimator_of({"proposal_id": "p1", "published_by": "pub@wetreadwell.com"}) == \
        "pub@wetreadwell.com"


def test_deposit_details_reach_the_estimator(spy, monkeypatch):
    import main
    monkeypatch.setattr(config, "PORTAL_BANK_KEY", "")
    monkeypatch.setattr(main, "_require", lambda request, token: {
        "proposal_id": "p1", "project_name": "Jayhawk", "published_by": "pub@wetreadwell.com"})
    monkeypatch.setattr(main.db, "add_deposit", lambda *a, **k: None)
    monkeypatch.setattr(main.db, "add_message", lambda *a, **k: None)
    monkeypatch.setattr(main.db, "mark_deposit_submitted", lambda pid: None)
    monkeypatch.setattr(main, "_notify_customer", lambda *a, **k: None)
    r = TestClient(main.app).post("/api/portal/tok/deposit", json={"method": "check", "note": "x"})
    assert r.status_code == 200, r.text
    assert ("deposit_submitted", "creator@wetreadwell.com") in spy


def test_contacts_reach_the_estimator(spy, monkeypatch):
    import main
    monkeypatch.setattr(main, "_require", lambda request, token: {
        "proposal_id": "p1", "project_name": "Jayhawk", "assigned_estimator": KYLE})
    monkeypatch.setattr(main, "_session_email", lambda request: "dana@customer.example")
    monkeypatch.setattr(main.db, "replace_contacts", lambda *a, **k: None)
    monkeypatch.setattr(main.db, "add_message", lambda *a, **k: None)
    monkeypatch.setattr(main, "_notify_customer", lambda *a, **k: None)
    r = TestClient(main.app).post("/api/portal/tok/contacts", json={
        "contacts": [{"role": "primary", "name": "Dana Reed"}]})
    assert r.status_code == 200, r.text
    assert ("contacts", KYLE) in spy


def test_deposit_received_reaches_the_estimator(spy, monkeypatch):
    import main
    monkeypatch.setattr(main, "_admin_ok", lambda request: True)
    monkeypatch.setattr(main.db, "get_proposal", lambda pid: {
        "proposal_id": pid, "project_name": "Jayhawk", "published_by": "pub@wetreadwell.com"})
    monkeypatch.setattr(main.db, "set_deposit_status", lambda pid, s: None)
    monkeypatch.setattr(main.db, "add_message", lambda *a, **k: None)
    monkeypatch.setattr(main, "_notify_customer", lambda *a, **k: None)
    r = TestClient(main.app).post("/api/admin/proposal/p1/deposit-received", json={"by": KYLE})
    assert r.status_code == 200, r.text
    assert ("deposit_received", "creator@wetreadwell.com") in spy


def test_approve_several_resolves_each_proposal_with_its_estimator(spy, monkeypatch):
    import main
    monkeypatch.setattr(main, "_send_staff_batch_email", lambda *a, **k: [])
    items = [{"p": {"proposal_id": "p1", "assigned_estimator": KYLE}},
             {"p": {"proposal_id": "p2", "published_by": "pub@wetreadwell.com"}}]
    main._notify_staff_batch(items, name="Dana", title="", approver=None,
                             approved_date=None, siblings_html="")
    assert spy == [("approved", KYLE), ("approved", "creator@wetreadwell.com")]


def test_staging_keeps_the_staff_alert_email_off_unless_switched_on():
    import pathlib
    compose = (pathlib.Path(__file__).resolve().parents[2]
               / "docker-compose.staging.yml").read_text()
    assert 'STAFF_ALERT_EMAILS: "${STAFF_ALERT_EMAILS:-off}"' in compose
    assert 'FULL_ESTIMATOR_EMAILS: "${FULL_ESTIMATOR_EMAILS:-off}"' in compose
