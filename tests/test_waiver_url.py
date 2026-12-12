"""BL-0061 waiver sign-up URL: validation (FR-5a/5b, SR-14/15), read-time fallback
(FR-5d, SR-16), admin settings route (FR-4, FR-5, FR-5c, SR-17, SR-18), email encoding."""
import logging

import pytest

from app.core import email as email_mod
from app.core import waiver_url as wu
from app.core.config import settings
from app.models import models
from app.routers import settings as settings_router
from tests.new_user_helpers import auth, make_user

DEFAULT = wu.WAIVER_SIGNUP_URL_DEFAULT


# ── Validator ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value", [
    DEFAULT,
    "https://www.ken-carylranch.org/another-page/",
    "https://ken-carylranch.org/x?y=1#z",
    "https://ken-carylranch.org:443/x",
    "https://KEN-CARYLRANCH.ORG/x",            # host names are case-insensitive
    "  https://ken-carylranch.org/padded  ",   # trimmed (UX §7.3)
])
def test_valid_values_accepted(value):
    assert wu.validate_waiver_url(value) == value.strip()


@pytest.mark.parametrize("value, message", [
    ("", wu.MSG_BLANK),
    ("    ", wu.MSG_BLANK),
    (None, wu.MSG_BLANK),
    ("http://ken-carylranch.org/waiver", wu.MSG_NOT_HTTPS),
    ("ken-carylranch.org/waiver", wu.MSG_NOT_HTTPS),
    ("javascript:alert(1)", wu.MSG_NOT_HTTPS),
    ("data:text/html,hi", wu.MSG_NOT_HTTPS),
    ("HTTPS://ken-carylranch.org/x", wu.MSG_NOT_HTTPS),
    ("https://ken-carylranch.org@evil.example/", wu.MSG_USERINFO),
    ("https://user:pw@ken-carylranch.org/", wu.MSG_USERINFO),
    ("https://ken-carylranch.org.evil.example/", wu.MSG_HOST_NOT_ALLOWED),
    ("https://evil.example/x", wu.MSG_HOST_NOT_ALLOWED),
    ("https://ken-carylranch.org./x", wu.MSG_HOST_NOT_ALLOWED),
    ("https://kеn-carylranch.org/x", wu.MSG_HOST_NOT_ALLOWED),   # Cyrillic "е" look-alike
    ("https://xn--kn-carylranch-xyz.org/x", wu.MSG_HOST_NOT_ALLOWED),
    ("https:// ", wu.MSG_NO_HOST),              # trimmed to "https://"
    ("https://", wu.MSG_NO_HOST),
    ("https:///path", wu.MSG_NO_HOST),
    ("https://ken-carylranch.org/a b", wu.MSG_BAD_CHARS),
    ("https://ken-carylranch.org/a\nb", wu.MSG_BAD_CHARS),
    ("https://ken-carylranch.org/a\rb", wu.MSG_BAD_CHARS),
    ("https://ken-carylranch.org/a\tb", wu.MSG_BAD_CHARS),
    ("https://ken-carylranch.org/a\x00b", wu.MSG_BAD_CHARS),
    ("https://ken-carylranch.org/a​b", wu.MSG_BAD_CHARS),  # zero-width space
    ("https://ken-carylranch.org\\@evil.example/", wu.MSG_BAD_CHARS),
    ("https://ken-carylranch.org/a\\b", wu.MSG_BAD_CHARS),
    ("https://ken-carylranch.org:8443/x", wu.MSG_PORT),
    ("https://ken-carylranch.org:/x", wu.MSG_PORT),
    ("https://203.0.113.5/", wu.MSG_IP_HOST),
    ("https://[2001:db8::1]/", wu.MSG_IP_HOST),
])
def test_invalid_values_refused(value, message):
    with pytest.raises(wu.WaiverUrlError) as exc:
        wu.validate_waiver_url(value)
    assert str(exc.value) == message


def test_length_limit_500():
    base = "https://ken-carylranch.org/"
    ok = base + "a" * (500 - len(base))
    assert len(ok) == 500
    assert wu.validate_waiver_url(ok) == ok
    with pytest.raises(wu.WaiverUrlError) as exc:
        wu.validate_waiver_url(ok + "a")
    assert str(exc.value) == wu.MSG_TOO_LONG


def test_host_refusal_names_both_allowed_hosts():
    # FR-5b / AC-6d
    assert "ken-carylranch.org" in wu.MSG_HOST_NOT_ALLOWED
    assert "www.ken-carylranch.org" in wu.MSG_HOST_NOT_ALLOWED


def test_every_refusal_says_nothing_was_saved():
    for name in dir(wu):
        if name.startswith("MSG_"):
            assert getattr(wu, name).endswith("Nothing was saved; the previous address is still in use.")


def test_allow_list_is_code_not_setting():
    # SR-15 / DEC-0030: only a developer changes it.
    assert wu.WAIVER_URL_ALLOWED_HOSTS == ("ken-carylranch.org", "www.ken-carylranch.org")


# ── Read-time fallback (FR-5d / SR-16) ────────────────────────────────────

def _store(db, value):
    db.add(models.Setting(key=wu.WAIVER_SIGNUP_URL_KEY, value=value))
    db.commit()


def test_read_missing_setting_falls_back(db_session, caplog):
    with caplog.at_level(logging.WARNING, logger="app.core.waiver_url"):
        assert wu.get_waiver_signup_url(db_session) == DEFAULT
    assert "not set" in caplog.text


def test_read_valid_stored_value(db_session):
    _store(db_session, "https://www.ken-carylranch.org/new/")
    assert wu.get_waiver_signup_url(db_session) == "https://www.ken-carylranch.org/new/"


@pytest.mark.parametrize("bad", ["http://ken-carylranch.org/x", "https://evil.example/", "", "javascript:alert(1)"])
def test_read_invalid_stored_value_falls_back_and_logs(db_session, caplog, bad):
    _store(db_session, bad)
    with caplog.at_level(logging.ERROR, logger="app.core.waiver_url"):
        assert wu.get_waiver_signup_url(db_session) == DEFAULT
    assert "failed validation" in caplog.text


# ── Email encoding (SR-16) and copy (UX §3.2) ─────────────────────────────

@pytest.fixture
def sent(monkeypatch):
    calls = []
    monkeypatch.setattr(email_mod, "_send", lambda to, subject, html: calls.append((to, subject, html)))
    return calls


def test_confirmation_email_uses_given_url_and_exact_copy(sent):
    email_mod.send_registration_confirmation("a@example.org", "Synth", DEFAULT)
    html = sent[0][2]
    assert f'<a href="{DEFAULT}">Trail Club sign-up and volunteer waiver page</a>' in html
    assert "Before you can volunteer, please complete the KCTC Volunteer Waiver on the Ken-Caryl Ranch" in html
    assert 'href="https://ken-carylranch.org"' not in html   # AC-3: no bare home page
    assert "target=" not in html                             # UX §3.3
    assert "Ken-Caryl Ranch website" not in html


def test_confirmation_email_escapes_quote_and_angle_bracket(sent):
    email_mod.send_registration_confirmation("a@example.org", "Synth", 'https://ken-carylranch.org/"><script>x')
    html = sent[0][2]
    assert '"><script>' not in html
    assert 'href="https://ken-carylranch.org/&quot;&gt;&lt;script&gt;x"' in html


def test_url_changed_email_escapes_values(sent):
    email_mod.send_waiver_url_changed_email("b@example.org", "Bea", "Pat <A>", "https://x/\"<", "https://y/")
    html = sent[0][2]
    assert "Pat &lt;A&gt;" in html
    assert "https://x/&quot;&lt;" in html
    assert "https://y/" in html


# ── Settings route (FR-4, FR-5, FR-5a, FR-5c; SR-14, SR-17, SR-18) ────────

BASE = {
    "waiver_cutoff_date": "2026-01-01",
    "waiver_reminder_subject": "Subject",
    "waiver_reminder_body": "Body",
}


@pytest.fixture
def notices(monkeypatch):
    calls = []
    monkeypatch.setattr(settings_router, "send_waiver_url_changed_email",
                        lambda to, firstname, by, old, new: calls.append((to, by, old, new)))
    return calls


@pytest.fixture
def admin_a(db_session):
    return make_user(db_session, "admin.a@example.org", admin=True, firstname="Alex", lastname="Admin")


def _get(db, key):
    row = db.query(models.Setting).filter(models.Setting.key == key).first()
    return row.value if row else None


def test_get_returns_default_when_unset(client, admin_a):
    res = client.get("/settings/waiver", headers=auth(admin_a))
    assert res.status_code == 200
    assert res.json()["waiver_signup_url"] == DEFAULT


def test_admin_change_saved_audited_and_others_emailed(client, db_session, admin_a, notices):
    admin_b = make_user(db_session, "admin.b@example.org", admin=True, firstname="Bea")
    make_user(db_session, "admin.c@example.org", admin=True, active=False)      # inactive: no mail
    make_user(db_session, "member@example.org")                                  # member: no mail
    _store(db_session, DEFAULT)
    new = "https://www.ken-carylranch.org/another-page/"

    res = client.post("/settings/waiver", json={**BASE, "waiver_signup_url": new}, headers=auth(admin_a))

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["waiver_signup_url"] == new and body["waiver_signup_url_changed"] is True
    assert _get(db_session, wu.WAIVER_SIGNUP_URL_KEY) == new
    entry = db_session.query(models.AuditLog).filter(
        models.AuditLog.entity_type == "settings", models.AuditLog.action == "update",
    ).all()
    url_entries = [e for e in entry if (e.details or {}).get("setting") == wu.WAIVER_SIGNUP_URL_KEY]
    assert len(url_entries) == 1
    e = url_entries[0]
    assert e.user_id == admin_a.user_id
    assert e.details["old"] == DEFAULT and e.details["new"] == new
    assert DEFAULT in e.details["summary"] and new in e.details["summary"]   # AC-6 visible in UI
    assert notices == [(admin_b.email, "Alex Admin", DEFAULT, new)]


def test_unchanged_url_writes_no_url_audit_and_no_email(client, db_session, admin_a, notices):
    make_user(db_session, "admin.b@example.org", admin=True)
    _store(db_session, DEFAULT)
    res = client.post("/settings/waiver", json={**BASE, "waiver_signup_url": DEFAULT}, headers=auth(admin_a))
    assert res.status_code == 200
    assert res.json()["waiver_signup_url_changed"] is False
    assert notices == []
    assert not [e for e in db_session.query(models.AuditLog).all()
                if (e.details or {}).get("setting") == wu.WAIVER_SIGNUP_URL_KEY]


@pytest.mark.parametrize("bad", [
    "", "   ", "http://ken-carylranch.org/waiver", "ken-carylranch.org/waiver",
    "https://ken-carylranch.org@evil.example/", "https://evil.example/x",
    "https://ken-carylranch.org/a\nb", "https://203.0.113.5/",
])
def test_invalid_url_refused_and_nothing_saved(client, db_session, admin_a, notices, bad):
    _store(db_session, DEFAULT)
    db_session.add(models.Setting(key="waiver_cutoff_date", value="2025-06-01"))
    db_session.commit()

    res = client.post("/settings/waiver",
                      json={**BASE, "waiver_signup_url": bad, "waiver_cutoff_date": "2026-02-02"},
                      headers=auth(admin_a))

    assert res.status_code == 400
    assert isinstance(res.json()["detail"], str)
    assert res.json()["detail"].endswith("the previous address is still in use.")
    assert _get(db_session, wu.WAIVER_SIGNUP_URL_KEY) == DEFAULT
    assert _get(db_session, "waiver_cutoff_date") == "2025-06-01"   # all-or-nothing (UX §7.4)
    assert notices == []
    assert db_session.query(models.AuditLog).count() == 0


def test_omitted_url_leaves_it_unchanged_and_saves_reminder_settings(client, db_session, admin_a, notices):
    # SR-18 regression: the routes must not overwrite each other's keys by omission.
    _store(db_session, "https://www.ken-carylranch.org/kept/")
    res = client.post("/settings/waiver", json=BASE, headers=auth(admin_a))
    assert res.status_code == 200
    assert _get(db_session, wu.WAIVER_SIGNUP_URL_KEY) == "https://www.ken-carylranch.org/kept/"
    assert _get(db_session, "waiver_reminder_subject") == "Subject"
    assert notices == []


def test_member_cannot_read_or_write(client, db_session):
    member = make_user(db_session, "member@example.org")
    assert client.get("/settings/waiver", headers=auth(member)).status_code == 403
    res = client.post("/settings/waiver", json={**BASE, "waiver_signup_url": "https://evil.example/"},
                      headers=auth(member))
    assert res.status_code == 403
    assert client.post("/settings/waiver", json=BASE).status_code in (401, 403)
    assert _get(db_session, wu.WAIVER_SIGNUP_URL_KEY) is None


def test_failed_notice_does_not_undo_save(client, db_session, admin_a, monkeypatch, caplog):
    make_user(db_session, "admin.b@example.org", admin=True)

    def boom(*a, **k):
        raise RuntimeError("provider down")
    monkeypatch.setattr(settings_router, "send_waiver_url_changed_email", boom)
    new = "https://ken-carylranch.org/moved/"
    with caplog.at_level(logging.WARNING, logger="app.routers.settings"):
        res = client.post("/settings/waiver", json={**BASE, "waiver_signup_url": new}, headers=auth(admin_a))
    assert res.status_code == 200
    assert _get(db_session, wu.WAIVER_SIGNUP_URL_KEY) == new
    assert "not sent" in caplog.text


def test_notice_goes_through_staging_redirect(monkeypatch):
    # NFR-3 / SR-26: the notice uses _send, so the BL-0038 redirect applies.
    calls = []
    for name in ("_send_zeptomail", "_send_resend", "_send_smtp"):
        monkeypatch.setattr(email_mod, name, lambda to, s, h, n=name: calls.append((to, s)))
    monkeypatch.setattr(settings, "zeptomail_token", "z")
    monkeypatch.setattr(settings, "environment", "staging")
    monkeypatch.setattr(settings, "email_redirect_to", "redirect@example.org")
    email_mod.send_waiver_url_changed_email("admin.b@example.org", "Bea", "Alex", DEFAULT, DEFAULT)
    assert calls[0][0] == "redirect@example.org"
    assert calls[0][1].startswith("[STAGING → admin.b@example.org]")
