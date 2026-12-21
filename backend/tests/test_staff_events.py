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


def test_both_tables_are_granted_to_portal_app_in_schema_and_in_the_prod_file():
    """Prod connects as portal_app, which does not bypass RLS, and applies security_prod.sql by
    hand: a grant or policy missing from either file makes the table read as empty on prod only.
    The blocks sit above the hand-applied follow-up sections, which must stay grant-free."""
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    schema = (root / "schema.sql").read_text(encoding="utf-8")
    prod = (root / "security_prod.sql").read_text(encoding="utf-8")
    for table in ("portal_staff_events", "portal_held_emails"):
        assert "create table if not exists public.%s" % table in schema
        assert "alter table public.%s enable row level security" % table in schema
        for text in (schema, prod):
            assert "grant select, insert, update, delete on public.%s to portal_app" % table in text
            assert "create policy portal_app_rw on public.%s" % table in text
        assert schema.index("public.%s" % table) < schema.index("-- == Remind-only follow-ups")


# ── review fixes (#974) ───────────────────────────────────────────────────────────────────────
def test_the_outbox_read_survives_a_database_without_the_scope_columns(monkeypatch):
    """scope_label is a column prod may get after the code (schema.sql's note): read through
    to_jsonb like every such column, or one missing column turns every outbox read into a 503."""
    seen = []
    monkeypatch.setattr(staff_events.db, "qall", lambda sql, params=None: seen.append(sql) or [])
    staff_events.list_after(0, 10)
    assert "p.scope_label" not in seen[0]
    assert "to_jsonb(p) ->> 'scope_label'" in seen[0]


def _service(monkeypatch):
    from fastapi.testclient import TestClient

    import main
    monkeypatch.setattr(main, "_admin_ok", lambda request: True)
    return main, TestClient(main.app, raise_server_exceptions=False)


def test_a_body_that_is_not_an_object_is_a_bad_request_not_a_crash(monkeypatch, outbox):
    main, client = _service(monkeypatch)
    r = client.post("/api/admin/staff-events/prune", json=[1, 2])
    assert r.status_code == 400, r.text
    monkeypatch.setattr(main.db, "get_proposal", lambda pid: {"proposal_id": pid})
    monkeypatch.setattr(main.db, "set_deposit_status", lambda pid, s: None)
    monkeypatch.setattr(main.db, "add_message", lambda *a, **k: None)
    monkeypatch.setattr(main.email_sender, "notify_team", lambda *a, **k: [])
    monkeypatch.setattr(main, "_notify_customer", lambda *a, **k: None)
    r = client.post("/api/admin/proposal/p1/deposit-received", json=None)
    assert r.status_code == 200, r.text
    assert outbox[-1]["event_type"] == "deposit_received" and outbox[-1]["actor_email"] is None


def test_deposit_received_does_its_blocking_work_off_the_event_loop(monkeypatch, outbox):
    """The route is async only to read `by`; its database writes and Resend calls must not hold
    up every other portal request while they wait."""
    import asyncio
    main, client = _service(monkeypatch)
    where = []

    def blocking(*a, **k):
        try:
            asyncio.get_running_loop()
            where.append("event loop")
        except RuntimeError:
            where.append("thread")
    monkeypatch.setattr(main.db, "get_proposal", lambda pid: {"proposal_id": pid})
    monkeypatch.setattr(main.db, "set_deposit_status", blocking)
    monkeypatch.setattr(main.db, "add_message", lambda *a, **k: None)
    monkeypatch.setattr(main.email_sender, "notify_team", lambda *a, **k: blocking() or [])
    monkeypatch.setattr(main, "_notify_customer", lambda *a, **k: blocking())
    r = client.post("/api/admin/proposal/p1/deposit-received", json={"by": "kyle@wetreadwell.com"})
    assert r.status_code == 200, r.text
    assert where == ["thread", "thread", "thread"]
