"""
The "จัดการสิทธิ์" page. money_auth.guard() lets only owners reach anything in this blueprint.

Who is making a change always comes from the session (current_user), never from the request.
Owners can only be appointed with manage_money_access.py, not from this page.
"""
import logging

from flask import Blueprint, jsonify, render_template, request

import access_store
import hr_lookup
from access_store import AccessError, ChangeRefused
from money_auth import current_user

logger = logging.getLogger(__name__)

money_access_bp = Blueprint("money_access", __name__)

HISTORY_SHOWN = 100


def _error(message, code):
    return jsonify({"status": "error", "message": message}), code


@money_access_bp.errorhandler(ChangeRefused)
def _refused(e):
    return _error(str(e), 409)


@money_access_bp.errorhandler(AccessError)
def _broken(e):
    logger.error("access list: %s", e)
    return _error("อ่านหรือบันทึกรายชื่อไม่ได้ ยังไม่มีการเปลี่ยนแปลง กรุณาลองใหม่", 503)


def _body():
    data = request.get_json(silent=True)
    data = {k: v for k, v in data.items() if isinstance(v, str)} if isinstance(data, dict) else {}
    if "user_id" not in data:
        raise ChangeRefused("คำขอไม่ถูกต้อง")
    return data


@money_access_bp.route("/money/access", methods=["GET"])
def access_page():
    return render_template("money_access.html")


@money_access_bp.route("/money/api/access", methods=["GET"])
def access_data():
    history = access_store.read_history()
    removed = {}
    for entry in history:
        if entry.get("action") == "remove":
            removed.setdefault(entry.get("user_id"), entry.get("at"))
    waiting, declined = access_store.list_pending()
    for person in waiting + declined:
        person["removed_at"] = removed.get(person["id"])
    return jsonify({
        "me": current_user()["id"],
        "people": access_store.list_people(),
        "waiting": waiting,
        "declined": declined,
        "history": history[:HISTORY_SHOWN],
    })


@money_access_bp.route("/money/api/access/hr", methods=["GET"])
def access_hr():
    """Separate from the list, so a slow or broken HR database never delays it."""
    waiting, declined = access_store.list_pending()
    ids = [p["id"] for p in access_store.list_people() + waiting + declined]
    result = hr_lookup.lookup(ids)
    return jsonify({"available": result is not None, "people": result or {}})


@money_access_bp.route("/money/api/access/role", methods=["POST"])
def set_role():
    data = _body()
    if data.get("role") not in ("staff", "approver") or data.get("from") not in access_store.GROUPS:
        raise ChangeRefused("สิทธิ์ที่เลือกไม่ถูกต้อง")
    access_store.change_role(data["user_id"], data["role"], expected=data["from"], by_id=current_user()["id"])
    return jsonify({"status": "ok"})


@money_access_bp.route("/money/api/access/remove", methods=["POST"])
def remove():
    data = _body()
    if data.get("from") not in access_store.GROUPS:
        raise ChangeRefused("คำขอไม่ถูกต้อง")
    access_store.change_role(data["user_id"], None, expected=data["from"], by_id=current_user()["id"])
    return jsonify({"status": "ok"})


@money_access_bp.route("/money/api/access/accept", methods=["POST"])
def accept():
    data = _body()
    if data.get("role") not in ("staff", "approver"):
        raise ChangeRefused("สิทธิ์ที่เลือกไม่ถูกต้อง")
    access_store.change_role(data["user_id"], data["role"], from_pending=True, by_id=current_user()["id"])
    return jsonify({"status": "ok"})


@money_access_bp.route("/money/api/access/decline", methods=["POST"])
def decline():
    access_store.decline_pending(_body()["user_id"], by_id=current_user()["id"])
    return jsonify({"status": "ok"})
