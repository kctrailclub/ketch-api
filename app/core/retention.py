"""Registration request retention (EP-0069; DEC-0029; SEC-0044).

Requirements v1.2.0 FR-19 – FR-25; Security Review v1.1.0 SR-1 – SR-7.

Periods (DEC-0029): the household address and Under 18 answer are cleared at rejection
(done in the router, same transaction as the status change) and 30 days after approval;
a request pending 90 days is cleared and rejected by the system; a rejected request is
deleted 90 days after it was rejected. Existing rows are included (SR-6, FR-20, FR-22).

Design notes (ADR-0007):
- Every step is a set-based UPDATE / DELETE whose WHERE clause excludes rows already
  handled, so a second run changes nothing (FR-23 idempotent) and a run after downtime
  catches up on everything past due.
- One transaction per run; one audit entry per run that changes anything, counts only
  (FR-25 / SR-7). Nothing personal is logged (FR-26 / SR-12).
- If more than one API instance runs the job at the same moment, the second run finds
  nothing left to do (or a smaller count); correctness does not depend on a lock.
- Clearing uses NULL, i.e. the value is removed from the row, not hidden (FR-24 / SR-5).
  Backups are out of scope (SR-8 / NFR-5).
"""
import logging
from datetime import datetime, timedelta

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.audit import log_action
from app.models.models import RegistrationRequest

log = logging.getLogger(__name__)

APPROVED_CLEAR_DAYS = 30
PENDING_EXPIRE_DAYS = 90
REJECTED_DELETE_DAYS = 90

# Recorded on a request the system rejects (FR-22: reason "no decision within 90 days").
SYSTEM_EXPIRY_NOTE = "no decision within 90 days"


class SimulatedRetentionFailure(RuntimeError):
    """Raised only by the non-production test hook (AC-30 / ST-4)."""


def _has_personal_data():
    return or_(
        RegistrationRequest.household_address.isnot(None),
        RegistrationRequest.under_18.isnot(None),
    )


def run_registration_retention(
    db: Session,
    *,
    now: datetime | None = None,
    actor_user_id: int | None = None,
    trigger: str = "scheduled",
    simulate_failure: bool = False,
) -> dict:
    """Apply DEC-0029 once and commit. Returns the counts. Raises on failure (rolled back).

    `now` is naive UTC, matching how `created` / `reviewed_at` are written
    (`datetime.utcnow()` in models.py and registrations.py).
    """
    now = now or datetime.utcnow()
    try:
        # FR-22: pending > 90 days -> cleared and rejected by the system.
        rejected = (
            db.query(RegistrationRequest)
            .filter(
                RegistrationRequest.status == "pending",
                RegistrationRequest.created < now - timedelta(days=PENDING_EXPIRE_DAYS),
            )
            .update(
                {
                    RegistrationRequest.status: "rejected",
                    RegistrationRequest.household_address: None,
                    RegistrationRequest.under_18: None,
                    RegistrationRequest.reviewed_by: None,
                    RegistrationRequest.reviewed_at: now,
                    RegistrationRequest.review_note: SYSTEM_EXPIRY_NOTE,
                },
                synchronize_session=False,
            )
        )

        # FR-21: approved > 30 days -> address and Under 18 answer cleared.
        cleared_approved = (
            db.query(RegistrationRequest)
            .filter(
                RegistrationRequest.status == "approved",
                RegistrationRequest.reviewed_at < now - timedelta(days=APPROVED_CLEAR_DAYS),
                _has_personal_data(),
            )
            .update(
                {RegistrationRequest.household_address: None, RegistrationRequest.under_18: None},
                synchronize_session=False,
            )
        )

        # FR-19 safety net: a rejected row should never hold these values (the router clears
        # them at rejection). Catches rows written by any path that missed it.
        cleared_rejected = (
            db.query(RegistrationRequest)
            .filter(RegistrationRequest.status == "rejected", _has_personal_data())
            .update(
                {RegistrationRequest.household_address: None, RegistrationRequest.under_18: None},
                synchronize_session=False,
            )
        )

        if simulate_failure:
            raise SimulatedRetentionFailure("simulated retention failure (non-production test hook)")

        # FR-20: rejected > 90 days after rejection -> the whole row is deleted. Rows from
        # before this change have reviewed_at set by both reject paths; `created` is only a
        # fallback for a row that somehow has none. Audit rows are not touched.
        deleted = (
            db.query(RegistrationRequest)
            .filter(
                RegistrationRequest.status == "rejected",
                func.coalesce(RegistrationRequest.reviewed_at, RegistrationRequest.created)
                < now - timedelta(days=REJECTED_DELETE_DAYS),
            )
            .delete(synchronize_session=False)
        )

        counts = {
            "rejected": rejected,
            "cleared": cleared_approved + cleared_rejected,
            "deleted": deleted,
        }
        if any(counts.values()):
            log_action(
                db,
                user_id=actor_user_id,
                action="retention",
                entity_type="registration",
                details={
                    "summary": (
                        f"Registration retention run ({trigger}): {counts['rejected']} expired and "
                        f"rejected, {counts['cleared']} cleared, {counts['deleted']} deleted"
                    ),
                    **counts,
                    "trigger": trigger,
                },
            )
        db.commit()
        db.expire_all()
    except Exception:
        db.rollback()
        raise

    if any(counts.values()):
        log.info(
            "Registration retention run (%s): rejected=%d cleared=%d deleted=%d",
            trigger, counts["rejected"], counts["cleared"], counts["deleted"],
        )
    return counts


def run_registration_retention_job(trigger: str = "scheduled") -> None:
    """APScheduler entry point: own session, never raises, logs failure (FR-23 / SR-4)."""
    from app.core.database import SessionLocal

    db = SessionLocal()
    try:
        run_registration_retention(db, trigger=trigger)
    except Exception:
        # The statements carry only dates and status strings, so the traceback holds no
        # personal data (FR-26).
        log.exception("Registration retention run (%s) failed", trigger)
    finally:
        db.close()
