"""Waiver Sign-up Page URL: validation, allow-list and safe read (BL-0061).

Requirements v1.2.0 FR-1, FR-4, FR-5a, FR-5b, FR-5d; Security Review v1.1.0 SR-14,
SR-15, SR-16; DEC-0030. The value is stored in the `settings` table under
WAIVER_SIGNUP_URL_KEY. Any admin may change the path; only a developer changes the
host allow-list, which is why it is a code constant and not a setting or an env var.

The server never fetches the URL (SR-14: no SSRF, no "test link").
"""
import ipaddress
import logging
import unicodedata
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from app.models.models import Setting

log = logging.getLogger(__name__)

WAIVER_SIGNUP_URL_KEY = "waiver_signup_url"

# FR-1 initial value (champion, verbatim, 2026-12-03). Also the read-time fallback (FR-5d).
WAIVER_SIGNUP_URL_DEFAULT = "https://ken-carylranch.org/trail-club-signup-and-volunteer-waiver/"

# FR-5b / SR-15 / DEC-0030. Developer-maintained: change here, review, deploy.
WAIVER_URL_ALLOWED_HOSTS = ("ken-carylranch.org", "www.ken-carylranch.org")

WAIVER_URL_MAX_LENGTH = 500

_NOT_SAVED = "Nothing was saved; the previous address is still in use."

MSG_BLANK = f"Enter the waiver sign-up page address. {_NOT_SAVED}"
MSG_NOT_HTTPS = f"The address must start with https://. {_NOT_SAVED}"
MSG_TOO_LONG = f"The address must be {WAIVER_URL_MAX_LENGTH} characters or fewer. {_NOT_SAVED}"
MSG_BAD_CHARS = (
    "The address must not contain spaces, line breaks, control characters or a backslash. "
    f"{_NOT_SAVED}"
)
MSG_USERINFO = f"The address must not contain a user name or an @ before the site name. {_NOT_SAVED}"
MSG_NO_HOST = f"The address must include a site name after https://. {_NOT_SAVED}"
MSG_IP_HOST = f"The address must use a site name, not an IP address. {_NOT_SAVED}"
MSG_PORT = f"The address must not name a port other than 443. {_NOT_SAVED}"
MSG_HOST_NOT_ALLOWED = (
    "The address must be a page on "
    + " or ".join(WAIVER_URL_ALLOWED_HOSTS)
    + f". {_NOT_SAVED}"
)


class WaiverUrlError(ValueError):
    """The value fails FR-5a / FR-5b. str(exc) is the admin-facing message."""


def _has_forbidden_char(value: str) -> bool:
    for ch in value:
        if ch == "\\" or ch.isspace():
            return True
        # Cc = control (incl. NUL, CR, LF, TAB, DEL); Cf = invisible format characters
        # (zero-width space, bidi overrides); Zl / Zp = line and paragraph separators.
        if unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp", "Zs"):
            return True
    return False


def validate_waiver_url(raw: str | None) -> str:
    """Return the trimmed value if it passes FR-5a / FR-5b, else raise WaiverUrlError.

    Leading and trailing whitespace is trimmed first (UX Recommendation §7.3); whitespace
    anywhere inside is refused.
    """
    value = (raw or "").strip()
    if not value:
        raise WaiverUrlError(MSG_BLANK)
    # Exactly the https scheme, written as such (refuses http://, javascript:, data:, no scheme).
    if not value.startswith("https://"):
        raise WaiverUrlError(MSG_NOT_HTTPS)
    if len(value) > WAIVER_URL_MAX_LENGTH:
        raise WaiverUrlError(MSG_TOO_LONG)
    if _has_forbidden_char(value):
        raise WaiverUrlError(MSG_BAD_CHARS)

    try:
        parts = urlsplit(value)
    except ValueError:
        raise WaiverUrlError(MSG_NO_HOST)
    if parts.scheme != "https":
        raise WaiverUrlError(MSG_NOT_HTTPS)

    netloc = parts.netloc
    if "@" in netloc:
        raise WaiverUrlError(MSG_USERINFO)
    if not netloc:
        raise WaiverUrlError(MSG_NO_HOST)
    if netloc.startswith("["):
        raise WaiverUrlError(MSG_IP_HOST)

    host, sep, port = netloc.rpartition(":") if ":" in netloc else (netloc, "", "")
    host = host.lower()
    if not host:
        raise WaiverUrlError(MSG_NO_HOST)
    if sep and port != "443":
        raise WaiverUrlError(MSG_PORT)
    try:
        ipaddress.ip_address(host)
        is_ip = True
    except ValueError:
        is_ip = False
    if is_ip:
        raise WaiverUrlError(MSG_IP_HOST)
    # Non-ASCII look-alike hosts and every other host fail here (exact match only).
    if host not in WAIVER_URL_ALLOWED_HOSTS:
        raise WaiverUrlError(MSG_HOST_NOT_ALLOWED)
    return value


def get_stored_waiver_url(db: Session) -> str | None:
    row = db.query(Setting).filter(Setting.key == WAIVER_SIGNUP_URL_KEY).first()
    return row.value if row else None


def get_waiver_signup_url(db: Session) -> str:
    """The URL to show applicants: the stored value re-validated at read time (SR-16).

    Falls back to the FR-1 initial value, and logs, when the setting is missing or fails
    validation (FR-5d). Never returns a blank value or the bare Ranch home page.
    """
    try:
        stored = get_stored_waiver_url(db)
    except Exception as exc:  # unreadable settings table: fall back, do not block the applicant
        log.error("waiver_signup_url could not be read (%s); using the built-in default", type(exc).__name__)
        return WAIVER_SIGNUP_URL_DEFAULT
    if stored is None:
        log.warning("waiver_signup_url setting is not set; using the built-in default")
        return WAIVER_SIGNUP_URL_DEFAULT
    try:
        return validate_waiver_url(stored)
    except WaiverUrlError as exc:
        log.error(
            "Stored waiver_signup_url failed validation at read time (%s); using the built-in default",
            str(exc).split(".")[0],
        )
        return WAIVER_SIGNUP_URL_DEFAULT


# Guard: the built-in default must itself be valid, or the fallback would be unsafe.
validate_waiver_url(WAIVER_SIGNUP_URL_DEFAULT)
