"""The staff-event outbox module itself (#974): what a row may hold, and that writing one can
never fail the request that caused it. The write sites are pinned beside their routes
(test_send_confirmation, test_scope_groups, test_view_alerts, test_inbound_endpoint,
test_approve_several, test_deposit, test_auto_deposit) and the SQL in test_pg_staff_events.py."""
from __future__ import annotations

import staff_events


def test_an_unknown_type_or_no_proposal_writes_nothing(outbox):
    assert staff_events.record("p1", "proposal_teleported") is False
    assert staff_events.record("", "proposal_sent") is False
    assert outbox == []


def test_a_broken_write_is_logged_and_never_raised(monkeypatch, caplog):
    def boom(row):
        raise RuntimeError("relation portal_staff_events does not exist")
    monkeypatch.setattr(staff_events, "_write", boom)
    assert staff_events.record("p1", "proposal_sent", actor_kind="staff") is False
    assert "not written" in caplog.text


def test_a_system_row_has_no_actor_address_and_addresses_are_cleaned(outbox):
    staff_events.record("p1", "deposit_invoice_issued", actor_kind="system",
                        actor_email="someone@x.com")
    staff_events.record("p1", "customer_message", actor_kind="customer",
                        actor_email=" Dana@Customer.Example ",
                        emailed=["Kyle@wetreadwell.com", "kyle@wetreadwell.com", ""])
    assert outbox[0]["actor_email"] is None
    assert outbox[1]["actor_email"] == "dana@customer.example"
    assert outbox[1]["emailed"] == ["kyle@wetreadwell.com"]


def test_a_sender_that_answers_true_reads_as_nobody_named(outbox):
    """notify_team answers a list; an older stub or caller answering True must not break the row."""
    assert staff_events.record("p1", "proposal_opened", emailed=True) is True
    assert outbox[0]["emailed"] == []


def test_an_unknown_actor_is_the_system_and_long_text_is_cut(outbox):
    staff_events.record("p1", "customer_not_moving", actor_kind="robot",
                        detail={"note": "x" * 5000, "skip": None, "n": 3})
    ev = outbox[0]
    assert ev["actor_kind"] == "system"
    assert len(ev["detail"]["note"]) <= 600 and "skip" not in ev["detail"]
    assert ev["detail"]["n"] == 3
