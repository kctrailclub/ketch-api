"""EP-0069 registrations router: Household Address (FR-7 – FR-13), Under 18 (FR-14 – FR-18),
waiver link in the response (FR-2, NFR-1, SR-19), honeypot order (NFR-2a, SR-23), field
limits (SEC-0043, SR-20, SR-22, SR-25), clearing at rejection (FR-19, SR-1), visibility
(SR-9, SR-10) and logs (FR-26, SR-12). No MySQL: conftest sqlite."""
import logging

import pytest

from app.core import waiver_url as wu
from app.models import models
from app.routers import registrations as reg_router
from tests.new_user_helpers import auth, make_request, make_user

ADDRESS = "123 Synthetic St, Littleton, CO 80127"
DEFAULT = wu.WAIVER_SIGNUP_URL_DEFAULT


@pytest.fixture(autouse=True)
def _fresh_rate_limiter(monkeypatch):
    monkeypatch.setattr(reg_router, "_rate_cache", {})


@pytest.fixture
def mails(monkeypatch):
    calls = []
    monkeypatch.setattr(reg_router, "send_registration_confirmation",
                        lambda to, firstname, url: calls.append((to, firstname, url)))
    monkeypatch.setattr(reg_router, "send_invite_email", lambda *a, **k: None)
    return calls


@pytest.fixture
def admin(db_session):
    return make_user(db_session, "admin@example.org", admin=True)


def form(**kw):
    body = {"firstname": "Synth", "lastname": "Applicant", "email": "new.applicant@example.org",
            "phone": "", "household_address": ADDRESS, "under_18": False}
    body.update(kw)
    return body


def _requests(db):
    return db.query(models.RegistrationRequest).all()


# ── Submit: waiver link (FR-2, FR-3, NFR-1, AC-1, AC-2, AC-4, AC-6f) ──────

def test_submit_returns_waiver_url_and_mails_the_same(client, db_session, mails):
    res = client.post("/registrations/", json=form())
    assert res.status_code == 201
    assert res.json() == {"detail": "Registration received", "waiver_signup_url": DEFAULT}
    assert mails == [("new.applicant@example.org", "Synth", DEFAULT)]


def test_submit_uses_admin_changed_value(client, db_session, mails):
    new = "https://www.ken-carylranch.org/moved/"
    db_session.add(models.Setting(key=wu.WAIVER_SIGNUP_URL_KEY, value=new))
    db_session.commit()
    res = client.post("/registrations/", json=form())
    assert res.json()["waiver_signup_url"] == new
    assert mails[0][2] == new


def test_submit_falls_back_when_stored_value_bad(client, db_session, mails, caplog):
    db_session.add(models.Setting(key=wu.WAIVER_SIGNUP_URL_KEY, value="http://ken-carylranch.org/x"))
    db_session.commit()
    with caplog.at_level(logging.ERROR, logger="app.core.waiver_url"):
        res = client.post("/registrations/", json=form())
    assert res.json()["waiver_signup_url"] == DEFAULT
    assert mails[0][2] == DEFAULT
    assert "failed validation" in caplog.text


# ── Submit: address and Under 18 (FR-7, FR-14, SR-20; AC-8 – AC-10, AC-17) ─

def test_submit_stores_trimmed_address_and_flag(client, db_session, mails):
    res = client.post("/registrations/", json=form(household_address=f"  {ADDRESS}  ", under_18=True))
    assert res.status_code == 201
    r = _requests(db_session)[0]
    assert r.household_address == ADDRESS
    assert r.under_18 == 1
    assert ADDRESS not in res.text and "under" not in res.text.lower()   # SR-9


def test_under_18_defaults_to_false(client, db_session, mails):
    body = form()
    body.pop("under_18")
    assert client.post("/registrations/", json=body).status_code == 201
    assert _requests(db_session)[0].under_18 == 0


@pytest.mark.parametrize("addr", [None, "", "   ", "\t "])
def test_blank_or_missing_address_refused(client, db_session, mails, addr):
    body = form(household_address=addr)
    if addr is None:
        body.pop("household_address")
    res = client.post("/registrations/", json=body)
    assert res.status_code == 422
    assert res.json()["detail"] == "Household address is required."   # string, UX §4.6
    assert _requests(db_session) == [] and mails == []


@pytest.mark.parametrize("char", ["é", "😀", "a"])
def test_255_characters_accepted_whole_256_refused(client, db_session, mails, char):
    ok = char * 255
    assert client.post("/registrations/", json=form(household_address=ok)).status_code == 201
    assert _requests(db_session)[0].household_address == ok
    res = client.post("/registrations/", json=form(household_address=char * 256, email="other@example.org"))
    assert res.status_code == 422
    assert res.json()["detail"] == "Household address must be 255 characters or fewer."
    assert len(_requests(db_session)) == 1


@pytest.mark.parametrize("addr", ["1 Main St\nLittleton", "1 Main St\rX", "1 Main\x00St", "1\tMain", "1 Main St"])
def test_multi_line_or_control_address_refused(client, db_session, mails, addr):
    res = client.post("/registrations/", json=form(household_address=addr))
    assert res.status_code == 422
    assert res.json()["detail"] == "Household address must be on one line."
    assert _requests(db_session) == []


def test_markup_address_stored_as_text(client, db_session, mails):
    payload = "<img src=x onerror=alert(1)>"
    assert client.post("/registrations/", json=form(household_address=payload)).status_code == 201
    assert _requests(db_session)[0].household_address == payload


@pytest.mark.parametrize("value", ["yes", 1, "true", None])
def test_under_18_must_be_boolean(client, db_session, mails, value):
    res = client.post("/registrations/", json=form(under_18=value))
    assert res.status_code == 422
    assert res.json()["detail"] == "Under 18 must be true or false."


def test_unknown_fields_ignored(client, db_session, mails):
    assert client.post("/registrations/", json=form(date_of_birth="2010-01-01", is_admin=True)).status_code == 201


# ── SEC-0043 field limits (SR-25) ─────────────────────────────────────────

@pytest.mark.parametrize("field, value, detail", [
    ("firstname", "  ", "First name is required."),
    ("lastname", "", "Last name is required."),
    ("firstname", "a" * 101, "First name must be 100 characters or fewer."),
    ("lastname", "a" * 101, "Last name must be 100 characters or fewer."),
    ("phone", "1" * 21, "Phone must be 20 characters or fewer."),
    ("email", "not-an-email", "Please enter a valid email address."),
])
def test_existing_field_limits(client, db_session, mails, field, value, detail):
    res = client.post("/registrations/", json=form(**{field: value}))
    assert res.status_code == 422
    assert res.json()["detail"] == detail
    assert _requests(db_session) == []


def test_field_limits_at_boundary_accepted(client, db_session, mails):
    res = client.post("/registrations/", json=form(firstname="a" * 100, lastname="b" * 100, phone="1" * 20))
    assert res.status_code == 201


# ── Honeypot first (NFR-2a, SR-23; AC-24a) and protections (NFR-2; AC-24) ─

def test_honeypot_same_response_for_any_body_stores_nothing_and_skips_limiter(client, db_session, mails):
    accepted = client.post("/registrations/", json=form(email="first@example.org"))
    assert accepted.status_code == 201
    db_session.query(models.RegistrationRequest).delete()
    db_session.commit()
    reg_router._rate_cache.clear()

    cases = [form(honeypot="x"), {**form(honeypot="x")}, form(honeypot="x", household_address="  "),
             form(honeypot="x", email="not-an-email")]
    cases[1].pop("household_address")
    for body in cases:
        res = client.post("/registrations/", json=body)
        assert res.status_code == accepted.status_code
        assert res.json() == accepted.json()
    assert _requests(db_session) == []
    assert len(mails) == 1   # only the first, real submission
    for i in range(3):       # the limiter was not used up by the honeypot hits
        assert client.post("/registrations/", json=form(email=f"real{i}@example.org")).status_code == 201


def test_fourth_submission_rate_limited(client, db_session, mails):
    for i in range(3):
        assert client.post("/registrations/", json=form(email=f"r{i}@example.org")).status_code == 201
    assert client.post("/registrations/", json=form(email="r4@example.org")).status_code == 429


def test_invalid_submission_does_not_use_rate_limit(client, db_session, mails):
    for _ in range(4):
        client.post("/registrations/", json=form(household_address=""))
    assert client.post("/registrations/", json=form()).status_code == 201


def test_disposable_domain_refused(client, db_session, mails):
    res = client.post("/registrations/", json=form(email="x@mailinator.com"))
    assert res.status_code == 400 and res.json()["detail"] == "Please use a permanent email address."


def test_email_rules_unchanged_with_under_18(client, db_session, mails):
    # FR-17 / AC-22 (DEC-0028)
    make_user(db_session, "member@example.org")
    res = client.post("/registrations/", json=form(email="member@example.org", under_18=True))
    assert res.status_code == 400 and res.json()["detail"] == "An account with this email already exists."
    make_request(db_session, email="pending@example.org")
    res = client.post("/registrations/", json=form(email="pending@example.org", under_18=True))
    assert res.status_code == 400
    assert res.json()["detail"] == "A registration request for this email is already pending."


# ── Admin list (FR-9, FR-15; SR-9, SR-10; AC-11, AC-16, AC-18) ────────────

def test_list_includes_new_fields_old_rows_null(client, db_session, admin):
    make_request(db_session, email="a@example.org", household_address=ADDRESS, under_18=1)
    make_request(db_session, email="b@example.org", household_address=ADDRESS, under_18=0)
    make_request(db_session, email="old@example.org")   # before this change
    make_request(db_session, email="appr@example.org", status="approved", household_address=ADDRESS)
    make_request(db_session, email="rej@example.org", status="rejected")
    rows = {r["email"]: r for r in client.get("/registrations/", headers=auth(admin)).json()}
    assert set(rows) == {"a@example.org", "b@example.org", "old@example.org"}   # pending only
    assert rows["a@example.org"]["household_address"] == ADDRESS
    assert rows["a@example.org"]["under_18"] is True
    assert rows["b@example.org"]["under_18"] is False
    assert rows["old@example.org"]["household_address"] is None
    assert rows["old@example.org"]["under_18"] is None


def test_list_is_admin_only(client, db_session):
    member = make_user(db_session, "member@example.org")
    assert client.get("/registrations/", headers=auth(member)).status_code == 403
    assert client.get("/registrations/").status_code in (401, 403)


# ── Approve (FR-10 – FR-13, FR-16; SR-22; AC-13 – AC-16, AC-19 – AC-21) ───

def _approve(client, admin, reg, **body):
    return client.post(f"/registrations/{reg.request_id}/approve", json=body, headers=auth(admin))


def test_create_new_uses_edited_address_request_keeps_original(client, db_session, admin, mails):
    reg = make_request(db_session, household_address=ADDRESS, under_18=1)
    res = _approve(client, admin, reg, create_household=True,
                   household_address="  456 Edited Ave, Littleton  ", youth=True)
    assert res.status_code == 200, res.text
    user = db_session.query(models.User).filter_by(email=reg.email).one()
    hh = db_session.get(models.Household, user.household_id)
    assert hh.address == "456 Edited Ave, Littleton"
    assert user.youth == 1
    db_session.refresh(reg)
    assert reg.status == "approved"
    assert reg.household_address == ADDRESS and reg.under_18 == 1   # FR-8 until FR-21


@pytest.mark.parametrize("youth, expected", [(True, 1), (False, 0), (None, 0)])
def test_youth_equals_control(client, db_session, admin, mails, youth, expected):
    reg = make_request(db_session, household_address=ADDRESS, under_18=1)
    body = {} if youth is None else {"youth": youth}
    assert _approve(client, admin, reg, **body).status_code == 200
    assert db_session.query(models.User).filter_by(email=reg.email).one().youth == expected


def test_existing_household_address_never_changed(client, db_session, admin, mails):
    hh = models.Household(household_code="HH-0001", name="Existing", address="X Street")
    db_session.add(hh)
    db_session.commit()
    reg = make_request(db_session, household_address="Y Street")
    assert _approve(client, admin, reg, household_id=hh.household_id, household_address="Z Street").status_code == 200
    db_session.refresh(hh)
    assert hh.address == "X Street"


def test_assign_later_creates_no_household(client, db_session, admin, mails):
    reg = make_request(db_session, household_address=ADDRESS)
    assert _approve(client, admin, reg).status_code == 200
    assert db_session.query(models.Household).count() == 0
    assert db_session.query(models.User).filter_by(email=reg.email).one().household_id is None


@pytest.mark.parametrize("addr, detail", [
    ("a" * 256, "Household address must be 255 characters or fewer."),
    ("1 Main\nSt", "Household address must be on one line."),
])
def test_approve_address_rules_leave_request_pending(client, db_session, admin, mails, addr, detail):
    reg = make_request(db_session, household_address=ADDRESS)
    res = _approve(client, admin, reg, create_household=True, household_address=addr)
    assert res.status_code == 422 and res.json()["detail"] == detail
    db_session.refresh(reg)
    assert reg.status == "pending"
    assert db_session.query(models.User).filter_by(email=reg.email).first() is None


def test_older_request_without_address_approvable_each_option(client, db_session, admin, mails):
    hh = models.Household(household_code="HH-0009", name="E", address="")
    db_session.add(hh)
    db_session.commit()
    for i, body in enumerate([{"create_household": True}, {"household_id": hh.household_id}, {}]):
        reg = make_request(db_session, email=f"old{i}@example.org")
        assert _approve(client, admin, reg, **body).status_code == 200
    old_rej = make_request(db_session, email="oldrej@example.org")
    assert client.post(f"/registrations/{old_rej.request_id}/reject", headers=auth(admin)).status_code == 200


# ── Reject clears (FR-19, SR-1; AC-25, AC-26) ─────────────────────────────

def test_admin_reject_clears_address_and_flag(client, db_session, admin):
    reg = make_request(db_session, household_address=ADDRESS, under_18=1)
    assert client.post(f"/registrations/{reg.request_id}/reject", headers=auth(admin)).status_code == 200
    db_session.refresh(reg)
    assert reg.status == "rejected"
    assert reg.household_address is None and reg.under_18 is None


def test_auto_reject_on_existing_account_clears(client, db_session, admin, mails):
    reg = make_request(db_session, email="taken@example.org", household_address=ADDRESS, under_18=1)
    make_user(db_session, "taken@example.org")
    res = _approve(client, admin, reg, create_household=True)
    assert res.status_code == 400
    db_session.refresh(reg)
    assert reg.status == "rejected"
    assert reg.household_address is None and reg.under_18 is None


def test_member_cannot_approve_or_reject(client, db_session, mails):
    member = make_user(db_session, "member@example.org")
    reg = make_request(db_session, household_address=ADDRESS)
    assert _approve(client, member, reg).status_code == 403
    assert client.post(f"/registrations/{reg.request_id}/reject", headers=auth(member)).status_code == 403


# ── Logs never carry the address or the request-time answer (FR-26, SR-12; AC-33) ─

def test_address_and_under_18_kept_out_of_audit_and_app_logs(client, db_session, admin, mails, caplog):
    secret = "77 Unique Synthetic Rd, Nowhere 00000"
    with caplog.at_level(logging.DEBUG):
        client.post("/registrations/", json=form(email="s1@example.org", household_address=secret, under_18=True))
        client.post("/registrations/", json=form(email="s2@example.org", household_address=secret, under_18=True))
        r1, r2 = _requests(db_session)
        _approve(client, admin, r1, create_household=True, household_address=secret + " edited", youth=True)
        client.post(f"/registrations/{r2.request_id}/reject", headers=auth(admin))
    for e in db_session.query(models.AuditLog).all():
        text = str(e.details)
        assert "Unique Synthetic" not in text
        assert "under" not in text.lower() and "18" not in text
    assert "Unique Synthetic" not in caplog.text
    assert "under_18" not in caplog.text


# ── SR-13: registration_requests stays out of NL Query ────────────────────

def test_nl_query_cannot_reach_registration_requests():
    from fastapi import HTTPException

    from app.routers.nl_query import ALLOWED_TABLES, SCHEMA_CONTEXT, _validate_sql

    assert ALLOWED_TABLES == {"hours", "users", "projects", "households"}
    assert "registration" not in SCHEMA_CONTEXT.lower()
    assert "under_18" not in SCHEMA_CONTEXT
    for sql in [
        "SELECT email FROM registration_requests",
        "SELECT u.email FROM users u JOIN registration_requests r ON r.email = u.email",
        "SELECT email FROM users WHERE email IN (SELECT email FROM registration_requests)",
        "SELECT email FROM `registration_requests`",
        "SELECT household_address FROM Registration_Requests",
    ]:
        with pytest.raises(HTTPException):
            _validate_sql(sql)
