"""Shared helpers for the EP-0069 new-user workflow tests (no MySQL; conftest sqlite)."""
from app.core.security import create_access_token
from app.models import models


def make_user(db, email, *, admin=False, active=True, firstname="Pat", lastname="Admin"):
    u = models.User(
        firstname=firstname, lastname=lastname, email=email, password_hash="x",
        is_admin=1 if admin else 0, is_active=1 if active else 0,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def auth(user):
    return {"Authorization": f"Bearer {create_access_token(user.user_id)}"}


def make_request(db, email="applicant@example.org", **kw):
    r = models.RegistrationRequest(
        firstname=kw.pop("firstname", "Synth"), lastname=kw.pop("lastname", "Applicant"),
        email=email, phone=kw.pop("phone", ""), **kw,
    )
    db.add(r)
    db.commit()
    db.refresh(r)
    return r
