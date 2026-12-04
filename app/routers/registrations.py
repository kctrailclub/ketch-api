import logging
import secrets
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request, status
from pydantic import BaseModel, EmailStr, StrictBool, ValidationError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import get_current_admin
from app.core.email import send_invite_email, send_registration_confirmation
from app.core.audit import log_action
from app.core.retention import run_registration_retention
from app.core.waiver_url import get_waiver_signup_url
from app.models.models import Household, RegistrationRequest, User

log = logging.getLogger(__name__)

router = APIRouter(prefix="/registrations", tags=["registrations"])

_rate_cache: dict = {}
RATE_LIMIT  = 3
RATE_WINDOW = 3600

DISPOSABLE_DOMAINS = {
    "mailinator.com", "tempmail.com", "guerrillamail.com", "10minutemail.com",
    "throwam.com", "yopmail.com", "trashmail.com", "fakeinbox.com",
    "sharklasers.com", "spam4.me",
}


# Column sizes (models.py). Values above them are refused, never cut short (SR-20, SR-25).
NAME_MAX    = 100
PHONE_MAX   = 20
ADDRESS_MAX = 255

MSG_ADDRESS_REQUIRED  = "Household address is required."
MSG_ADDRESS_TOO_LONG  = f"Household address must be {ADDRESS_MAX} characters or fewer."
MSG_ADDRESS_ONE_LINE  = "Household address must be on one line."


class RegistrationSubmitRequest(BaseModel):
    firstname: str
    lastname:  str
    email:     EmailStr
    phone:     str = ""
    household_address: str | None = None
    under_18:  StrictBool = False   # SR-20: boolean only; "yes" / 1 are refused


def _is_single_line(value: str) -> bool:
    """False if the value holds a control character (CR, LF, NUL, TAB...) or a line /
    paragraph separator (FR-7, SR-20)."""
    return not any(unicodedata.category(ch) in ("Cc", "Zl", "Zp") for ch in value)


def _clean_address(raw: str | None, *, required: bool) -> str | None:
    """Trim and check an address. Returns None for blank when not required."""
    value = (raw or "").strip()
    if not value:
        if required:
            raise HTTPException(status_code=422, detail=MSG_ADDRESS_REQUIRED)
        return None
    if not _is_single_line(value):
        raise HTTPException(status_code=422, detail=MSG_ADDRESS_ONE_LINE)
    # len() counts code points, as MySQL VARCHAR(255) utf8mb4 counts characters.
    if len(value) > ADDRESS_MAX:
        raise HTTPException(status_code=422, detail=MSG_ADDRESS_TOO_LONG)
    return value


def _validate_submission(raw: dict[str, Any]) -> RegistrationSubmitRequest:
    """Validate the public form body inside the handler, after the honeypot check
    (NFR-2a / SR-23), and answer with a plain-string `detail` (UX Recommendation §4.6)."""
    try:
        payload = RegistrationSubmitRequest.model_validate(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        field = first["loc"][0] if first.get("loc") else ""
        messages = {
            "firstname": "First name is required.",
            "lastname":  "Last name is required.",
            "email":     "Please enter a valid email address.",
            "phone":     "Phone must be text.",
            "household_address": MSG_ADDRESS_REQUIRED,
            "under_18":  "Under 18 must be true or false.",
        }
        raise HTTPException(status_code=422, detail=messages.get(field, "Please check the form and try again."))

    payload.firstname = payload.firstname.strip()
    payload.lastname  = payload.lastname.strip()
    payload.phone     = (payload.phone or "").strip()
    # SEC-0043 field limits (SR-25): blank and length rules for the existing fields.
    if not payload.firstname:
        raise HTTPException(status_code=422, detail="First name is required.")
    if not payload.lastname:
        raise HTTPException(status_code=422, detail="Last name is required.")
    if len(payload.firstname) > NAME_MAX:
        raise HTTPException(status_code=422, detail=f"First name must be {NAME_MAX} characters or fewer.")
    if len(payload.lastname) > NAME_MAX:
        raise HTTPException(status_code=422, detail=f"Last name must be {NAME_MAX} characters or fewer.")
    if len(payload.phone) > PHONE_MAX:
        raise HTTPException(status_code=422, detail=f"Phone must be {PHONE_MAX} characters or fewer.")
    if len(payload.email) > 255:
        raise HTTPException(status_code=422, detail="Please enter a valid email address.")
    payload.household_address = _clean_address(payload.household_address, required=True)
    return payload


def _check_rate_limit(ip: str):
    now = datetime.utcnow().timestamp()
    window_start = now - RATE_WINDOW
    hits = _rate_cache.get(ip, [])
    hits = [t for t in hits if t > window_start]
    if len(hits) >= RATE_LIMIT:
        raise HTTPException(status_code=429, detail="Too many registration attempts. Please try again later.")
    hits.append(now)
    _rate_cache[ip] = hits


@router.post("/", status_code=status.HTTP_201_CREATED)
def submit_registration(
    request: Request,
    raw: dict[str, Any] = Body(...),
    db: Session = Depends(get_db),
):
    # The current waiver link goes back in the response so the confirmation screen and the
    # email read the same value at the same moment (NFR-1, SR-19: no new public route).
    accepted = {"detail": "Registration received", "waiver_signup_url": get_waiver_signup_url(db)}

    # NFR-2a / SR-23: the honeypot answers first, before any validation, with exactly the
    # accepted response; it stores nothing, sends nothing and is not rate-limited.
    if raw.get("honeypot"):
        return accepted

    payload = _validate_submission(raw)

    ip = request.client.host
    _check_rate_limit(ip)

    domain = payload.email.split("@")[-1].lower()
    if domain in DISPOSABLE_DOMAINS:
        raise HTTPException(status_code=400, detail="Please use a permanent email address.")

    if db.query(User).filter(User.email == payload.email).first():
        raise HTTPException(status_code=400, detail="An account with this email already exists.")

    existing = db.query(RegistrationRequest).filter(
        RegistrationRequest.email == payload.email,
        RegistrationRequest.status == "pending",
    ).first()
    if existing:
        raise HTTPException(status_code=400, detail="A registration request for this email is already pending.")

    reg = RegistrationRequest(
        firstname=payload.firstname,
        lastname=payload.lastname,
        email=payload.email,
        phone=payload.phone,
        household_address=payload.household_address,
        under_18=int(payload.under_18),
    )
    db.add(reg)
    db.commit()

    try:
        send_registration_confirmation(payload.email, payload.firstname, accepted["waiver_signup_url"])
    except Exception:
        pass  # Don't block registration if email fails

    return accepted


@router.get("/")
def list_registrations(
    db: Session = Depends(get_db),
    _admin: User = Depends(get_current_admin),
):
    reqs = db.query(RegistrationRequest).filter(
        RegistrationRequest.status == "pending"
    ).order_by(RegistrationRequest.created).all()
    return [
        {
            "request_id": r.request_id,
            "firstname":  r.firstname,
            "lastname":   r.lastname,
            "email":      r.email,
            "phone":      r.phone,
            # Admin-only (SR-9), pending-only (SR-10). None = not submitted or cleared (FR-9, FR-24).
            "household_address": r.household_address,
            "under_18":   None if r.under_18 is None else bool(r.under_18),
            "created":    r.created,
        }
        for r in reqs
    ]


class ApproveRequest(BaseModel):
    household_id: int | None = None        # existing household
    create_household: bool = False          # explicitly create new
    waiver: str | None = None              # ISO date string for waiver
    household_address: str | None = None   # address for newly created household (SR-22 rules)
    youth: bool | None = None               # FR-16: final Youth value; omitted = not youth (as before)


def _clear_request_personal_data(reg: RegistrationRequest) -> None:
    """FR-19 / SR-1: on every transition to rejected, in the same transaction."""
    reg.household_address = None
    reg.under_18 = None


@router.post("/{request_id}/approve")
def approve_registration(
    request_id: int,
    body: ApproveRequest = ApproveRequest(),
    db: Session = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    reg = db.get(RegistrationRequest, request_id)
    if not reg or reg.status != "pending":
        raise HTTPException(status_code=404, detail="Registration request not found")

    # SR-22: validate the admin's edit before anything changes, so a refusal leaves the
    # request pending. Only used for Create new (FR-12, unchanged rule below).
    hh_address = _clean_address(body.household_address, required=False)

    if db.query(User).filter(User.email == reg.email).first():
        reg.status = "rejected"
        _clear_request_personal_data(reg)
        reg.reviewed_by = admin.user_id
        reg.reviewed_at = datetime.utcnow()
        db.commit()
        raise HTTPException(status_code=400, detail="An account with this email already exists.")

    token   = secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(hours=settings.invite_token_expire_hours)

    # Household assignment: existing, create new, or none
    household_id = body.household_id
    if not household_id and body.create_household:
        last_hh = db.query(Household).order_by(Household.household_id.desc()).first()
        next_hh_id = (last_hh.household_id + 1) if last_hh else 1
        hh = Household(household_code=f"HH-{next_hh_id:04d}", name=reg.lastname, address=hh_address or "")
        db.add(hh)
        db.flush()
        log_action(db, user_id=admin.user_id, action="auto_create", entity_type="household",
            entity_id=hh.household_id,
            details={"summary": f"Auto-created household '{reg.lastname}' for registration approval"})
        household_id = hh.household_id
        new_hh = hh
    else:
        new_hh = None

    from datetime import date as date_type
    user = User(
        firstname=reg.firstname,
        lastname=reg.lastname,
        email=reg.email,
        phone=reg.phone,
        password_hash="",
        is_admin=0,
        is_active=1,
        waiver=date_type.fromisoformat(body.waiver) if body.waiver else None,
        youth=1 if body.youth else 0,
        household_id=household_id,
        invite_token=token,
        invite_expires=expires,
    )
    db.add(user)
    db.flush()

    # Set primary contact on newly created household
    if new_hh:
        new_hh.primary_user_id = user.user_id

    reg.status      = "approved"
    reg.reviewed_by = admin.user_id
    reg.reviewed_at = datetime.utcnow()
    log_action(db, user_id=admin.user_id, action="approve", entity_type="registration", entity_id=request_id,
        details={"summary": f"Approved registration for {reg.firstname} {reg.lastname} ({reg.email})"})
    db.commit()
    db.refresh(user)

    email_sent = True
    try:
        send_invite_email(user.email, user.firstname, token)
    except Exception:
        email_sent = False

    if email_sent:
        return {"detail": "Account created and invite sent to " + user.email}
    else:
        return {"detail": "Account created for " + user.email + ". Invite email could not be sent (SMTP not configured). Use the Resend button to send the invite once SMTP is set up."}


@router.post("/{request_id}/reject")
def reject_registration(
    request_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    reg = db.get(RegistrationRequest, request_id)
    if not reg or reg.status != "pending":
        raise HTTPException(status_code=404, detail="Registration request not found")

    reg.status      = "rejected"
    _clear_request_personal_data(reg)
    reg.reviewed_by = admin.user_id
    reg.reviewed_at = datetime.utcnow()
    log_action(db, user_id=admin.user_id, action="reject", entity_type="registration", entity_id=request_id,
        details={"summary": f"Rejected registration for {reg.firstname} {reg.lastname} ({reg.email})"})
    db.commit()
    return {"detail": "Registration request rejected"}


# ---------------------------------------------------------------------------
# Retention (DEC-0029). The scheduler runs it daily and shortly after startup
# (app/main.py). This route lets an admin, or the Tester on staging, run it now
# (Requirements §6 retention note: "the SA provides a way to trigger ... the next
# retention run"). It only does what the next scheduled run would do.
# ---------------------------------------------------------------------------

@router.post("/retention/run")
def run_retention_now(
    simulate_failure: bool = False,
    db: Session = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    if simulate_failure and settings.environment.strip().lower() == "production":
        raise HTTPException(status_code=400, detail="The failure test hook is disabled in production.")
    try:
        counts = run_registration_retention(
            db, actor_user_id=admin.user_id, trigger="manual", simulate_failure=simulate_failure,
        )
    except Exception:
        log.exception("Registration retention run (manual) failed")
        raise HTTPException(status_code=500, detail="Retention run failed; see the application log.")
    return {"detail": "Retention run complete", **counts}
