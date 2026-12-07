import warnings

from pydantic import field_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Database
    database_url: str

    # JWT
    secret_key: str
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 60
    refresh_token_expire_days: int = 30

    # Invite tokens
    invite_token_expire_hours: int = 72

    # Email — ZeptoMail (preferred), Resend, or SMTP fallback
    zeptomail_token: str | None = None
    resend_api_key: str | None = None
    email_from: str = "noreply@kctrailclub.org"
    email_from_name: str = "KCTC Volunteer Hours"
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = None

    # Non-production email guard (BL-0038 / RSK-0007). When ENVIRONMENT is anything other
    # than "production", every outbound email is delivered ONLY to this single address, with
    # the intended recipient in the subject. If unset (or invalid) outside production, no
    # email is sent at all. Ignored in production. Env: EMAIL_REDIRECT_TO.
    email_redirect_to: str | None = None

    # App
    app_name: str = "KCTC Volunteer Hours"
    frontend_url: str

    # Push notifications (VAPID)
    vapid_private_key: str | None = None
    vapid_public_key: str | None = None

    # Anthropic (for natural language query)
    anthropic_api_key: str | None = None
    nl_query_daily_limit: int = 50       # max NL Query calls per admin per UTC day
    nl_query_alert_threshold: int = 100  # log a warning when total daily calls (all admins) hits this

    # Strava
    strava_client_id: str | None = None
    strava_client_secret: str | None = None
    strava_webhook_verify_token: str | None = None


    # Request-body cap (SEC-0026): requests whose Content-Length exceeds this are rejected
    # with 413 before routing/parsing. Largest legitimate upload is a GPX file
    # (strava.GPX_MAX_BYTES = 20 MB). Env: MAX_REQUEST_BODY_BYTES.
    max_request_body_bytes: int = 20 * 1024 * 1024

    # Environment: "staging" or "production". REQUIRED, no default (BL-0055): a missing value
    # must fail startup rather than silently behave as production. Controls Swagger docs
    # visibility, the BL-0038 email redirect and the BL-0056 web-push guard, all of which
    # treat only the exact value "production" as production. The value is deliberately not
    # restricted to an enum: any other string is non-production and fails safe (guarded).
    environment: str

    @field_validator("environment")
    @classmethod
    def _environment_not_blank(cls, v: str) -> str:
        # A present-but-empty ENVIRONMENT= would otherwise satisfy "required" and be
        # treated as non-production by the guards without ever being noticed.
        if not v.strip():
            raise ValueError("ENVIRONMENT must not be blank (use 'production' or 'staging')")
        return v

    class Config:
        env_file = ".env"
        extra = "ignore"


_raw = Settings()

# Strip stray whitespace / newlines from the API key (common copy-paste issue)
if _raw.anthropic_api_key:
    _raw.anthropic_api_key = _raw.anthropic_api_key.strip()

# Warn if SECRET_KEY looks weak (common dev defaults)
_WEAK_MARKERS = {"secret", "changeme", "local", "dev", "test", "example", "placeholder"}
if len(_raw.secret_key) < 32 or any(m in _raw.secret_key.lower() for m in _WEAK_MARKERS):
    warnings.warn(
        "SECRET_KEY appears weak — use a random string of 32+ characters in production "
        "(e.g. python -c \"import secrets; print(secrets.token_urlsafe(64))\")",
        stacklevel=1,
    )

settings = _raw
