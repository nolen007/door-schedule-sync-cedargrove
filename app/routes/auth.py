from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse

from ..db import SessionLocal
from ..models import User
from ..security import (
    burn_password_check,
    client_ip,
    login_session,
    logout_session,
    record_login,
    safe_next,
    verify_password,
)
from ..templating import render

router = APIRouter()


@router.get("/login")
def login_form(request: Request, next: str = "/"):
    if request.state.user is not None:
        return RedirectResponse(safe_next(next), status_code=303)
    return render(request, "login.html", {"next": safe_next(next), "error": None})


@router.post("/login")
def login(request: Request, username: str = Form(""), password: str = Form(""), next: str = Form("/")):
    limiter = request.app.state.login_limiter
    key = f"login:{client_ip(request)}"
    wait = limiter.reserve(key)
    if wait:
        minutes = max(1, wait // 60)
        return render(
            request,
            "login.html",
            {"next": safe_next(next), "error": f"Too many failed attempts. Try again in about {minutes} minute(s)."},
            status_code=429,
        )
    if not limiter.verifications.acquire(blocking=False):
        limiter.refund(key)  # rejected for load, not a password check: don't use up the client's budget
        return render(request, "login.html", {"next": safe_next(next),
                      "error": "Too many concurrent login requests. Try again shortly."}, status_code=429)
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.username == username.strip().lower()).first()
        ok = user is not None and verify_password(user.password_hash, password)
        if not ok:
            if user is None:
                burn_password_check(password)
            return render(
                request, "login.html", {"next": safe_next(next), "error": "Wrong username or password."},
                status_code=401,
            )
        limiter.reset(key)
        db.expunge(user)
    finally:
        db.close()
        limiter.verifications.release()
    login_session(request, user)
    record_login(user.id)
    return RedirectResponse(safe_next(next), status_code=303)


@router.post("/logout")
def logout(request: Request):
    logout_session(request)
    return RedirectResponse("/login", status_code=303)
