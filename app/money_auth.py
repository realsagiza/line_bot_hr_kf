"""
Server-side access control for every page and API of this app.

The browser proves who it is with a LIFF access token. We check that token with LINE, check the
person against our own staff list, then keep the result in a signed, HttpOnly session cookie.
Never trust a user id or name that arrives in a request body.

Every route is denied unless it is listed in PUBLIC_ENDPOINTS.

Roles: staff may request, approvers may also approve, owners may also decide who has access.
Everything in the money_access blueprint is for owners only.

The list lives in `instance/access.json` (see access_store.py) and is read on every request, so
removing someone takes effect at once. Change it on the /money/access page or with
manage_money_access.py. `instance/session_key` signs the session cookie, created on first start.
"""
import logging
import os
import secrets
from datetime import timedelta
from urllib.parse import urlsplit

import requests as http
from flask import Blueprint, g, jsonify, redirect, render_template, request, session

import access_store
from access_store import INSTANCE_DIR

logger = logging.getLogger(__name__)

LIFF_CHANNEL_ID = "2005595780"  # LINE Login channel that owns LIFF app 2005595780-lYJx1JyJ

PUBLIC_ENDPOINTS = {"static", "webhook", "money_auth.create_session", "approved_requests.money_liff_home"}
APPROVER_ENDPOINTS = {
    "approved_requests.get_approved_requests",
    "approved_requests.approve_request",
    "approved_requests.approve_manual_request",
    "approved_requests.reject_request",
}
PAGE_ENDPOINTS = {
    "approved_requests.get_approved_requests",
    "approved_requests.request_status",
    "approved_requests.deposit_monitor",
    "money_access.access_page",
}
OWNER_BLUEPRINT = "money_access"

money_auth_bp = Blueprint("money_auth", __name__)


class LineUnavailable(Exception):
    pass


def load_access():
    """Return (staff, approvers, owners). Any problem with the file means nobody has access."""
    try:
        access = access_store.read_access()
    except access_store.AccessError as e:
        logger.error("money access list unreadable, denying everyone: %s", e)
        return {}, {}, {}
    owners = access["owners"]
    approvers = {**access["approvers"], **owners}
    return {**access["staff"], **approvers}, approvers, owners


def load_session_key():
    os.makedirs(INSTANCE_DIR, mode=0o700, exist_ok=True)
    path = os.path.join(INSTANCE_DIR, "session_key")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    except FileExistsError:
        pass
    with open(path, encoding="ascii") as f:
        key = f.read().strip()
    if len(key) < 32:
        raise RuntimeError("instance/session_key is too short; delete it and restart")
    return key


def verify_line_token(token):
    """Return {"id", "name"} for a valid token issued to OUR LIFF app, else None."""
    try:
        r = http.get("https://api.line.me/oauth2/v2.1/verify", params={"access_token": token}, timeout=8)
        if r.status_code >= 500:
            raise LineUnavailable()
        info = r.json() if r.status_code == 200 else {}
        # Without the channel check, a token from anybody's LINE app would be accepted.
        if info.get("client_id") != LIFF_CHANNEL_ID or int(info.get("expires_in") or 0) <= 0:
            return None
        p = http.get("https://api.line.me/v2/profile", headers={"Authorization": f"Bearer {token}"}, timeout=8)
        if p.status_code >= 500:
            raise LineUnavailable()
        profile = p.json() if p.status_code == 200 else {}
    except (http.exceptions.RequestException, ValueError) as e:
        # Do not log the exception text: it contains the URL, and so the token.
        logger.error("LINE token check failed: %s", type(e).__name__)
        raise LineUnavailable() from None
    if not profile.get("userId"):
        return None
    return {"id": profile["userId"], "name": profile.get("displayName") or profile["userId"]}


def current_user():
    return getattr(g, "money_user", None)


def current_approver_name():
    user = current_user()
    return user["name"] if user else "approver_ui"


def _deny(message, code, **extra):
    # Both response shapes are used by the existing pages.
    return jsonify({"status": "error", "success": False, "message": message, "error": message, **extra}), code


def _same_origin():
    origin = request.headers.get("Origin")
    return origin is None or urlsplit(origin).netloc == request.host


@money_auth_bp.route("/money/api/session", methods=["POST"])
def create_session():
    if not _same_origin():
        return _deny("คำขอไม่ถูกต้อง", 403)
    data = request.get_json(silent=True)
    token = data.get("access_token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token or len(token) > 4096:
        return _deny("ไม่พบข้อมูลยืนยันตัวตนจาก LINE กรุณาเปิดผ่าน LINE", 400)
    session.clear()
    try:
        user = verify_line_token(token)
    except LineUnavailable:
        return _deny("ตรวจสอบตัวตนกับ LINE ไม่ได้ชั่วคราว กรุณาลองใหม่", 503)
    if not user:
        return _deny("ยืนยันตัวตนกับ LINE ไม่สำเร็จ กรุณาปิดแล้วเปิดหน้านี้ใหม่", 401)
    staff, approvers, owners = load_access()
    if user["id"] not in staff:
        logger.warning("money access denied, not on staff list: %s (%s)", user["id"], user["name"])
        return _deny_and_ask_owner(user, list_is_readable=bool(staff))
    session.permanent = True
    session["money_user"] = user
    result = {"status": "ok", "is_approver": user["id"] in approvers, "is_owner": user["id"] in owners}
    if result["is_owner"]:
        try:
            result["waiting_count"] = len(access_store.list_pending()[0])
        except access_store.AccessError:
            result["waiting_count"] = 0
    return jsonify(result)


def _deny_and_ask_owner(user, list_is_readable):
    """Put this LINE account on the owner's waiting list. It gets no access either way."""
    state = "full"
    if list_is_readable:  # otherwise every real employee would land on the waiting list
        try:
            state = access_store.add_pending(user["id"], user["name"])
        except (OSError, access_store.AccessError) as e:
            logger.error("could not save access request: %s", type(e).__name__)
    message = {
        "waiting": "บัญชี LINE นี้ยังไม่มีสิทธิ์ใช้งาน ระบบส่งคำขอให้เจ้าของระบบแล้ว กรุณารอการอนุมัติ",
        "declined": "เจ้าของระบบไม่ได้อนุมัติคำขอใช้งานของบัญชี LINE นี้ หากคิดว่าผิดพลาด กรุณาติดต่อเจ้าของระบบ",
        "full": "บัญชี LINE นี้ยังไม่มีสิทธิ์ใช้งาน กรุณาแจ้งผู้ดูแลระบบ",
    }[state]
    return _deny(f"{message} (User ID: {user['id']})", 403, access_request=state)


def guard():
    """before_request hook: default deny for every route of this app."""
    if request.endpoint is None or request.endpoint in PUBLIC_ENDPOINTS:
        return None  # unknown URLs fall through to the normal 404/405
    if request.method not in ("GET", "HEAD", "OPTIONS") and not _same_origin():
        return _deny("คำขอไม่ถูกต้อง", 403)

    is_page = request.endpoint in PAGE_ENDPOINTS
    needs_approver = request.endpoint in APPROVER_ENDPOINTS
    needs_owner = request.blueprint == OWNER_BLUEPRINT
    user = session.get("money_user")
    if not user:
        if is_page:
            return render_template("money_login.html"), 401
        if needs_approver:  # form post after the session expired: sign in again, nothing is approved
            return redirect("/money/approved-requests", code=303)
        return _deny("หมดเวลาเข้าใช้งาน กรุณาปิดแล้วเปิดหน้านี้ใหม่ผ่าน LINE", 401)

    staff, approvers, owners = load_access()
    if user.get("id") not in (owners if needs_owner else approvers if needs_approver else staff):
        if is_page:
            return render_template("money_no_access.html", user_id=user.get("id")), 403
        return _deny("บัญชีนี้ไม่มีสิทธิ์ทำรายการนี้", 403)
    g.money_user = user
    return None


def init_app(app):
    app.secret_key = load_session_key()
    app.config.update(
        SESSION_COOKIE_NAME="money_session",
        SESSION_COOKIE_PATH="/money",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    )
    app.register_blueprint(money_auth_bp)
    app.before_request(guard)

    @app.after_request
    def no_store(response):
        if request.path.startswith("/money"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response
