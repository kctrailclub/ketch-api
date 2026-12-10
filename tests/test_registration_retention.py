"""EP-0069 retention (DEC-0029; FR-19 – FR-25; SR-1 – SR-7; SEC-0044). No MySQL."""
import logging
from datetime import datetime, timedelta

import pytest

from app.core import retention
from app.core.config import settings
from app.models import models
from tests.new_user_helpers import auth, make_request, make_user

NOW = datetime(2026, 12, 4, 12, 0, 0)
ADDR = "9 Synthetic Way, Testville 00000"


def days_ago(n):
    return NOW - timedelta(days=n)


def _get(db, rid):
    db.expire_all()
    return db.get(models.RegistrationRequest, rid)


@pytest.fixture
def rows(db_session):
    """One row per rule, on each side of its limit."""
    admin = make_user(db_session, "admin@example.org", admin=True)
    mk = lambda email, **kw: make_request(db_session, email=email, **kw)  # noqa: E731
    return {
        "admin": admin,
        "rej_91": mk("rej91@example.org", status="rejected", reviewed_at=days_ago(91), reviewed_by=admin.user_id),
        "rej_89": mk("rej89@example.org", status="rejected", reviewed_at=days_ago(89)),
        "rej_old_no_review": mk("rejold@example.org", status="rejected", created=days_ago(400)),
        "appr_91": mk("appr91@example.org", status="approved", reviewed_at=days_ago(91),
                      household_address=ADDR, under_18=1, phone="555"),
        "appr_31": mk("appr31@example.org", status="approved", reviewed_at=days_ago(31),
                      household_address=ADDR, under_18=0),
        "appr_29": mk("appr29@example.org", status="approved", reviewed_at=days_ago(29),
                      household_address=ADDR, under_18=1),
        "pend_91": mk("pend91@example.org", created=days_ago(91), household_address=ADDR, under_18=1),
        "pend_89": mk("pend89@example.org", created=days_ago(89), household_address=ADDR, under_18=1),
        "pend_old_no_addr": mk("pendold@example.org", created=days_ago(200)),
    }


def test_rules_apply_on_each_side_of_the_limit(db_session, rows):
    ids = {k: v.request_id for k, v in rows.items() if k != "admin"}
    audit_before = models.AuditLog(user_id=None, action="reject", entity_type="registration",
                                   entity_id=ids["rej_91"], details={"summary": "earlier entry"})
    db_session.add(audit_before)
    db_session.commit()

    counts = retention.run_registration_retention(db_session, now=NOW)

    # FR-20 / SR-6: rejected > 90 days deleted entirely (existing rows too); 89 days kept.
    assert _get(db_session, ids["rej_91"]) is None
    assert _get(db_session, ids["rej_old_no_review"]) is None
    assert _get(db_session, ids["rej_89"]) is not None
    # FR-21 / SR-2: approved > 30 days cleared, name/email/phone kept; 29 days untouched.
    a91 = _get(db_session, ids["appr_91"])
    assert (a91.household_address, a91.under_18) == (None, None)
    assert (a91.firstname, a91.email, a91.phone) == ("Synth", "appr91@example.org", "555")
    assert _get(db_session, ids["appr_31"]).household_address is None
    a29 = _get(db_session, ids["appr_29"])
    assert (a29.household_address, a29.under_18) == (ADDR, 1)
    # FR-22 / SR-3: pending > 90 days cleared and rejected by the system; 89 days untouched.
    p91 = _get(db_session, ids["pend_91"])
    assert p91.status == "rejected"
    assert (p91.household_address, p91.under_18) == (None, None)
    assert p91.reviewed_by is None and p91.reviewed_at == NOW
    assert p91.review_note == "no decision within 90 days"
    p89 = _get(db_session, ids["pend_89"])
    assert (p89.status, p89.household_address, p89.under_18) == ("pending", ADDR, 1)
    assert _get(db_session, ids["pend_old_no_addr"]).status == "rejected"   # older rows too

    assert counts == {"rejected": 2, "cleared": 2, "deleted": 2}
    # Audit rows referring to a deleted request are untouched (FR-20).
    assert db_session.get(models.AuditLog, audit_before.audit_log_id).details == {"summary": "earlier entry"}


def test_run_trace_is_one_entry_with_counts_only(db_session, rows):
    retention.run_registration_retention(db_session, now=NOW)
    entries = db_session.query(models.AuditLog).filter(models.AuditLog.action == "retention").all()
    assert len(entries) == 1
    e = entries[0]
    assert e.user_id is None and e.entity_type == "registration"
    assert set(e.details) == {"summary", "rejected", "cleared", "deleted", "trigger"}
    text = str(e.details)
    for leak in ("Synth", "Applicant", "@example.org", "Synthetic Way", "555"):
        assert leak not in text   # FR-25 / SR-7


def test_second_run_changes_nothing(db_session, rows):
    retention.run_registration_retention(db_session, now=NOW)
    snapshot = sorted((r.request_id, r.status, r.household_address, r.under_18)
                      for r in db_session.query(models.RegistrationRequest).all())
    counts = retention.run_registration_retention(db_session, now=NOW)
    assert counts == {"rejected": 0, "cleared": 0, "deleted": 0}
    assert snapshot == sorted((r.request_id, r.status, r.household_address, r.under_18)
                              for r in db_session.query(models.RegistrationRequest).all())
    # No audit entry for a run that changed nothing.
    assert db_session.query(models.AuditLog).filter(models.AuditLog.action == "retention").count() == 1


def test_catch_up_after_downtime(db_session, rows):
    # A row that fell due long ago (the app was down) is handled by the next run.
    late = make_request(db_session, email="late@example.org", created=days_ago(500),
                        household_address=ADDR, under_18=1)
    late_id = late.request_id
    retention.run_registration_retention(db_session, now=NOW)
    assert _get(db_session, late_id).status == "rejected"
    # 90 days after that expiry it is deleted (FR-22 "then follows FR-20").
    retention.run_registration_retention(db_session, now=NOW + timedelta(days=91))
    assert _get(db_session, late_id) is None


def test_household_and_youth_unchanged_by_clearing(client, db_session, monkeypatch):
    from app.routers import registrations as reg_router
    monkeypatch.setattr(reg_router, "send_invite_email", lambda *a, **k: None)
    admin = make_user(db_session, "admin@example.org", admin=True)
    reg = make_request(db_session, email="x@example.org", household_address=ADDR, under_18=1)
    client.post(f"/registrations/{reg.request_id}/approve",
                json={"create_household": True, "household_address": "Edited 1", "youth": True},
                headers=auth(admin))
    user = db_session.query(models.User).filter_by(email="x@example.org").one()
    retention.run_registration_retention(db_session, now=datetime.utcnow() + timedelta(days=31))
    db_session.expire_all()
    assert _get(db_session, reg.request_id).household_address is None
    assert db_session.get(models.Household, user.household_id).address == "Edited 1"
    assert db_session.get(models.User, user.user_id).youth == 1


def test_rejected_leftover_values_cleared_as_safety_net(db_session):
    r = make_request(db_session, email="left@example.org", status="rejected",
                     reviewed_at=days_ago(1), household_address=ADDR, under_18=1)
    counts = retention.run_registration_retention(db_session, now=NOW)
    assert counts["cleared"] == 1
    assert _get(db_session, r.request_id).household_address is None


def test_failure_rolls_back(db_session, rows):
    pid = rows["pend_91"].request_id
    with pytest.raises(retention.SimulatedRetentionFailure):
        retention.run_registration_retention(db_session, now=NOW, simulate_failure=True)
    p = _get(db_session, pid)
    assert p.status == "pending" and p.household_address == ADDR


def test_scheduler_job_logs_failure_and_does_not_raise(monkeypatch, caplog):
    def boom(db, **kw):
        raise RuntimeError("db down")
    monkeypatch.setattr(retention, "run_registration_retention", boom)
    with caplog.at_level(logging.ERROR, logger="app.core.retention"):
        retention.run_registration_retention_job(trigger="scheduled")
    assert "Registration retention run (scheduled) failed" in caplog.text


def test_scheduler_registers_retention_jobs():
    import inspect

    from app import main
    src = inspect.getsource(main.lifespan)
    assert "registration_retention_daily" in src and "registration_retention_startup" in src


# ── Admin trigger route (Tester hook; AC-30 / ST-4) ───────────────────────

def test_admin_can_run_now(client, db_session, rows):
    res = client.post("/registrations/retention/run", headers=auth(rows["admin"]))
    assert res.status_code == 200
    body = res.json()
    # The route uses the real clock; the fixture rows are aged relative to 2026-12-04,
    # so at least the rows past their limits are handled.
    assert body["deleted"] >= 2 and body["rejected"] >= 2
    e = db_session.query(models.AuditLog).filter(models.AuditLog.action == "retention").one()
    assert e.user_id == rows["admin"].user_id and e.details["trigger"] == "manual"


def test_run_now_is_admin_only(client, db_session):
    member = make_user(db_session, "member@example.org")
    assert client.post("/registrations/retention/run", headers=auth(member)).status_code == 403
    assert client.post("/registrations/retention/run").status_code in (401, 403)


def test_failure_hook_logs_and_rolls_back_off_production(client, db_session, rows, caplog):
    pid = rows["pend_91"].request_id
    with caplog.at_level(logging.ERROR, logger="app.routers.registrations"):
        res = client.post("/registrations/retention/run?simulate_failure=true", headers=auth(rows["admin"]))
    assert res.status_code == 500
    assert res.json()["detail"] == "Retention run failed; see the application log."
    assert "Registration retention run (manual) failed" in caplog.text
    assert _get(db_session, pid).status == "pending"


def test_failure_hook_disabled_in_production(client, db_session, rows, monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    res = client.post("/registrations/retention/run?simulate_failure=true", headers=auth(rows["admin"]))
    assert res.status_code == 400
    assert _get(db_session, rows["pend_91"].request_id).status == "pending"
