"""BL-0055 (ENVIRONMENT required) and BL-0056 (web push only in production).

No database or network: Settings is constructed with explicit kwargs and an empty env,
and webpush / the DB session are replaced with fakes.
"""
import logging

import pytest
from pydantic import ValidationError

from app.core import push as push_mod
from app.core.config import Settings, settings

BASE = dict(database_url="sqlite://", secret_key="x" * 64, frontend_url="http://t")


@pytest.fixture
def clean_env(monkeypatch):
    # Settings reads os.environ and .env; remove ENVIRONMENT and ignore any .env file.
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.setitem(Settings.model_config, "env_file", None)


def test_missing_environment_fails_settings_construction(clean_env):
    with pytest.raises(ValidationError) as exc:
        Settings(**BASE)
    assert "environment" in str(exc.value).lower()


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_environment_fails(clean_env, blank):
    with pytest.raises(ValidationError):
        Settings(environment=blank, **BASE)


@pytest.mark.parametrize("value", ["production", "staging", "Production", "typo"])
def test_nonblank_environment_accepted_unmodified(clean_env, value):
    # Not an enum on purpose: other values are non-production and fail safe in the guards.
    assert Settings(environment=value, **BASE).environment == value


def test_environment_read_from_env_var(clean_env, monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    assert Settings(**BASE).environment == "production"


# ---- BL-0056 ----

class _Sub:
    subscription_id = 1
    endpoint = "https://push.invalid/e"
    p256dh = "k"
    auth = "a"


class _FakeDB:
    def query(self, *_):
        return self

    def filter(self, *_):
        return self

    def all(self):
        return [_Sub()]


@pytest.fixture
def webpush_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(push_mod, "webpush", lambda **kw: calls.append(kw))
    monkeypatch.setattr(settings, "vapid_private_key", "priv")
    monkeypatch.setattr(settings, "vapid_public_key", "pub")
    monkeypatch.setattr(push_mod, "_blocked_logged", False)
    return calls


@pytest.mark.parametrize("env", ["staging", "", "prod", "development"])
def test_push_is_noop_outside_production(monkeypatch, webpush_calls, env):
    monkeypatch.setattr(settings, "environment", env)
    assert push_mod.send_push_to_user(_FakeDB(), 1, "t", "b") == 0
    assert webpush_calls == []


def test_push_noop_logs_once_at_warning(monkeypatch, webpush_calls, caplog):
    monkeypatch.setattr(settings, "environment", "staging")
    with caplog.at_level(logging.WARNING, logger=push_mod.log.name):
        push_mod.send_push_to_user(_FakeDB(), 1, "t", "b")
        push_mod.send_push_to_user(_FakeDB(), 1, "t", "b")
    blocked = [r for r in caplog.records if "PUSH BLOCKED" in r.getMessage()]
    assert len(blocked) == 1 and blocked[0].levelno == logging.WARNING


def test_push_sends_in_production(monkeypatch, webpush_calls):
    monkeypatch.setattr(settings, "environment", "production")
    assert push_mod.send_push_to_user(_FakeDB(), 1, "t", "b") == 1
    assert len(webpush_calls) == 1
    assert webpush_calls[0]["subscription_info"]["endpoint"] == _Sub.endpoint


def test_push_production_match_is_case_and_whitespace_insensitive_like_email(monkeypatch, webpush_calls):
    monkeypatch.setattr(settings, "environment", " Production ")
    assert push_mod.send_push_to_user(_FakeDB(), 1, "t", "b") == 1
