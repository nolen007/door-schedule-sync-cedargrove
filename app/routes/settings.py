from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse

from .. import scheduler
from ..db import SessionLocal
from ..models import User
from ..security import check_new_password, hash_password, login_session, verify_password
from ..settings_store import is_valid_timezone, timezone_choices, update_settings
from ..templating import render
from . import unifi_connect

router = APIRouter(prefix="/settings")


def _page(request: Request, status_code: int = 200, **extra):
    ctx = {
        "zones": timezone_choices(),
        "saved": request.query_params.get("saved"),
        "error": None,
        "pw_error": None,
    }
    ctx.update(extra)
    return render(request, "settings.html", ctx, status_code=status_code)


@router.get("")
def view_settings(request: Request):
    return _page(request)


@router.post("/general")
def save_general(request: Request, timezone: str = Form(""), sync_interval_minutes: int = Form(5)):
    if not is_valid_timezone(timezone) or not 1 <= sync_interval_minutes <= 1440:
        return _page(request, 400, error="Pick a timezone from the list and an interval between 1 and 1440 minutes.")
    update_settings(timezone=timezone, sync_interval_minutes=sync_interval_minutes)
    scheduler.apply_interval_changes()
    return RedirectResponse("/settings?saved=general", status_code=303)


@router.post("/advanced")
def save_advanced(request: Request, public_base_url: str = Form("")):
    url = public_base_url.strip().rstrip("/")
    if url and not url.startswith("https://"):
        return _page(request, 400, error="The public base URL must start with https:// (Google only calls https).")
    update_settings(public_base_url=url or None)
    return RedirectResponse("/settings?saved=advanced", status_code=303)


@router.post("/webhook-token")
def rotate_webhook_token():
    scheduler.rotate_webhook_token()
    return RedirectResponse("/settings?saved=webhook", status_code=303)


@router.post("/password")
def change_password(
    request: Request,
    current_password: str = Form(""),
    new_password: str = Form(""),
    new_password_confirm: str = Form(""),
):
    user = request.state.user
    db = SessionLocal()
    try:
        row = db.get(User, user.id)
        if not verify_password(row.password_hash, current_password):
            return _page(request, 400, pw_error="Current password is wrong.")
        problem = check_new_password(new_password, new_password_confirm)
        if problem:
            return _page(request, 400, pw_error=problem)
        row.password_hash = hash_password(new_password)
        row.session_version = (row.session_version or 1) + 1
        db.commit()
        db.refresh(row)
        db.expunge(row)
    finally:
        db.close()
    login_session(request, row)  # keep this session, end all others
    return RedirectResponse("/settings?saved=password", status_code=303)


# --- UniFi connection (same flow as the wizard) ----------------------------


@router.get("/unifi")
def unifi_form(request: Request):
    return unifi_connect.show_form(request, "/settings/unifi", wizard=False)


@router.post("/unifi/test")
def unifi_test(
    request: Request,
    url: str = Form(""),
    token: str = Form(""),
    tls_mode: str = Form("pin"),
    ca_pem: str = Form(""),
):
    return unifi_connect.test_connection(
        request, "/settings/unifi", False, "/settings?saved=unifi", url, token, tls_mode, ca_pem
    )


@router.post("/unifi/confirm")
def unifi_confirm(request: Request, fingerprint: str = Form(""), trust_new: str = Form("")):
    return unifi_connect.confirm(request, "/settings/unifi", False, "/settings?saved=unifi", fingerprint,
                                 bool(trust_new))
