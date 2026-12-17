"""
The list of who may use the cash pages, and every change to it.

Both the web page and manage_money_access.py go through this file, so the same rules hold for both:
changes happen one at a time under a lock, the last owner cannot be removed, and each change is
written to the history.

Files in `instance/` (not in Git, 0600):
  access.json    {"owners": {"U...": "name"}, "approvers": {...}, "staff": {...}}
  pending.json   people who opened the page without access: {"U...": {"name", "status", "at"}}
  history.jsonl  one JSON object per change, only ever appended to
"""
import fcntl
import json
import os
import re
import tempfile
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone

INSTANCE_DIR = os.environ.get(
    "MONEY_INSTANCE_DIR",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "instance"),
)

GROUPS = {"owner": "owners", "approver": "approvers", "staff": "staff"}  # highest role first
USER_ID = re.compile(r"U[0-9a-f]{32}")

MAX_WAITING = 50
MAX_DECLINED = 100
PENDING_DAYS = 30
PENDING_REFRESH_SECONDS = 3600
LOCK_TIMEOUT_SECONDS = 5


class AccessError(Exception):
    """The list cannot be read or written."""


class ChangeRefused(Exception):
    """The change is not allowed. The message is shown to the person who asked for it."""


def _path(name):
    return os.path.join(INSTANCE_DIR, name)


def _now():
    return datetime.now(timezone.utc)


def clean_name(name):
    """LINE names are chosen by the user: drop control and text-direction characters, limit length."""
    text = "".join(c for c in str(name or "") if not unicodedata.category(c).startswith("C"))
    return " ".join(text.split())[:60] or "(ไม่มีชื่อ)"


@contextmanager
def _locked():
    try:
        os.makedirs(INSTANCE_DIR, mode=0o700, exist_ok=True)
        lock_fd = os.open(_path("access.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:
        raise AccessError(f"cannot open the lock file: {type(e).__name__}") from e
    with open(lock_fd, "r+") as f:
        deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise AccessError("access list is locked by another process") from None
                time.sleep(0.05)
        yield  # closing the file releases the lock


def _write_json(name, data):
    fd, tmp = tempfile.mkstemp(dir=INSTANCE_DIR, prefix=name + ".")  # created with mode 0600
    try:
        with open(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, _path(name))
    except BaseException:
        os.unlink(tmp)
        raise


def read_access():
    """Return {"owners": {}, "approvers": {}, "staff": {}}. Raise AccessError on any problem."""
    try:
        with open(_path("access.json"), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise AccessError(f"cannot read access.json: {type(e).__name__}") from e
    if not isinstance(data, dict):
        raise AccessError("access.json is not an object")
    result = {}
    for group in GROUPS.values():
        people = data.get(group, {})
        if not isinstance(people, dict) or not all(isinstance(n, str) for n in people.values()):
            raise AccessError(f"access.json: bad group {group}")
        result[group] = dict(people)
    return result


def role_of(access, user_id):
    return next((role for role, group in GROUPS.items() if user_id in access[group]), None)


def _name_of(access, user_id):
    role = role_of(access, user_id)
    return access[GROUPS[role]][user_id] if role else None


def list_people():
    """Everyone with access, highest role first."""
    access = read_access()
    people = []
    for role, group in GROUPS.items():
        people += [{"id": uid, "name": name, "role": role}
                   for uid, name in access[group].items() if role_of(access, uid) == role]
    return people


def _append_history(entry):
    """Append one line and return the old file size, so a failed change can be undone."""
    with open(os.open(_path("history.jsonl"), os.O_RDWR | os.O_CREAT, 0o600), "r+b") as f:
        size = f.seek(0, os.SEEK_END)
        line = json.dumps(entry, ensure_ascii=False).encode() + b"\n"
        if size:
            f.seek(size - 1)
            if f.read(1) != b"\n":  # an earlier write was cut short
                line = b"\n" + line
        f.seek(size)
        f.write(line)
        f.flush()
        os.fsync(f.fileno())
    return size


def read_history(limit=None):
    """Newest first. Unreadable lines are skipped."""
    try:
        with open(_path("history.jsonl"), encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return []
    entries = []
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
            if len(entries) == limit:
                break
    return entries


def _actor(access, by_id, by_name):
    """Who makes this change. A page user must still be an owner now that we hold the lock."""
    if by_id is None:
        return {"by_id": None, "by_name": by_name}
    if role_of(access, by_id) != "owner":
        raise ChangeRefused("คุณไม่มีสิทธิ์จัดการรายชื่อแล้ว")
    return {"by_id": by_id, "by_name": _name_of(access, by_id)}


def change_role(user_id, new_role, *, by_id=None, by_name="คำสั่งบนเซิร์ฟเวอร์",
                name=None, expected=None, from_pending=False, create=False):
    """
    Give user_id a role, or remove them when new_role is None.

    by_id     the signed-in owner; None means the command line
    name      name for the list; keeps the current one when omitted
    expected  the role the caller saw on screen; refuse if it has changed since
    """
    if not USER_ID.fullmatch(user_id or ""):
        raise ChangeRefused("รหัสผู้ใช้ไม่ถูกต้อง")
    if new_role is not None and new_role not in GROUPS:
        raise ChangeRefused("สิทธิ์ที่เลือกไม่ถูกต้อง")
    with _locked():
        if create and not os.path.exists(_path("access.json")):
            access = {group: {} for group in GROUPS.values()}
        else:
            access = read_access()  # a broken file stops here instead of being overwritten
        actor = _actor(access, by_id, by_name)
        old_role, old_name = role_of(access, user_id), _name_of(access, user_id)
        pending = _read_pending()
        if from_pending:
            if old_role:
                raise ChangeRefused("คนนี้มีสิทธิ์อยู่แล้ว")
            if user_id not in pending:
                raise ChangeRefused("ไม่พบคำขอนี้แล้ว กรุณาโหลดหน้าใหม่")
            name = pending[user_id]["name"]
        elif expected is not None and old_role != expected:
            raise ChangeRefused("ข้อมูลของคนนี้เปลี่ยนไปแล้ว กรุณาตรวจสอบอีกครั้ง")
        new_name = name or old_name
        if old_role is None and (new_role is None or not new_name):
            raise ChangeRefused("ไม่พบคนนี้ในรายชื่อ")
        if old_role == "owner" and new_role != "owner" and len(access["owners"]) == 1:
            raise ChangeRefused("ต้องมีเจ้าของระบบอย่างน้อย 1 คน จึงลบหรือลดสิทธิ์คนนี้ไม่ได้")
        if (old_role, old_name) == (new_role, new_name):
            return

        for group in access.values():
            group.pop(user_id, None)
        if new_role:
            access[GROUPS[new_role]][user_id] = new_name
        action = "remove" if new_role is None else "add" if old_role is None else "change"
        try:
            # History first: a change must never take effect without a record of it.
            size = _append_history({
                "at": _now().isoformat(timespec="seconds"), **actor, "action": action,
                "user_id": user_id, "name": new_name, "from": old_role, "to": new_role})
            try:
                _write_json("access.json", access)
            except OSError:
                os.truncate(_path("history.jsonl"), size)
                raise
        except OSError as e:
            raise AccessError(f"cannot save the access list: {type(e).__name__}") from e
        if pending.pop(user_id, None):
            try:
                _write_json("pending.json", pending)
            except OSError:
                pass  # people who have access are hidden from the pending list anyway


# --- people waiting for access ---

def _read_pending():
    """Never fails: losing this file only means people have to open the page again."""
    try:
        with open(_path("pending.json"), encoding="utf-8") as f:
            data = json.load(f)
        oldest = _now().timestamp() - PENDING_DAYS * 86400
        return {uid: p for uid, p in data.items()
                if USER_ID.fullmatch(uid) and isinstance(p["name"], str)
                and p["status"] in ("waiting", "declined") and p["at"] > oldest}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}


def list_pending():
    """Return (waiting, declined), newest first, without people who have access by now."""
    access = read_access()
    people = [{"id": uid, **p} for uid, p in _read_pending().items() if not role_of(access, uid)]
    people.sort(key=lambda p: p["at"], reverse=True)
    return ([p for p in people if p["status"] == "waiting"],
            [p for p in people if p["status"] == "declined"])


def add_pending(user_id, name):
    """Remember someone LINE has verified but who has no access. Return "waiting", "declined" or "full"."""
    if not USER_ID.fullmatch(user_id or ""):
        return "full"
    with _locked():
        pending = _read_pending()
        known = pending.get(user_id)
        if known and known["status"] == "declined":
            return "declined"
        now = int(_now().timestamp())
        if known and now - known["at"] < PENDING_REFRESH_SECONDS:
            return "waiting"
        if not known and sum(p["status"] == "waiting" for p in pending.values()) >= MAX_WAITING:
            return "full"
        pending[user_id] = {"name": clean_name(name), "status": "waiting", "at": now}
        _write_json("pending.json", pending)
        return "waiting"


def decline_pending(user_id, *, by_id):
    with _locked():
        access = read_access()
        actor = _actor(access, by_id, None)
        pending = _read_pending()
        person = pending.get(user_id)
        if not person or person["status"] != "waiting" or role_of(access, user_id):
            raise ChangeRefused("ไม่พบคำขอนี้แล้ว กรุณาโหลดหน้าใหม่")
        pending[user_id] = {**person, "status": "declined", "at": int(_now().timestamp())}
        declined = sorted((p["at"], uid) for uid, p in pending.items() if p["status"] == "declined")
        for _, uid in declined[:-MAX_DECLINED]:
            del pending[uid]
        try:
            size = _append_history({
                "at": _now().isoformat(timespec="seconds"), **actor, "action": "decline",
                "user_id": user_id, "name": person["name"], "from": None, "to": None})
            try:
                _write_json("pending.json", pending)
            except OSError:
                os.truncate(_path("history.jsonl"), size)
                raise
        except OSError as e:
            raise AccessError(f"cannot save the pending list: {type(e).__name__}") from e
