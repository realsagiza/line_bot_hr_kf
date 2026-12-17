"""
Read-only check of LINE accounts against the HR register (database employee_db).

It only supplies badges for the access page: it never changes the HR data or the access list,
and any failure returns None. Set HR_MONGODB_URI to switch it on. This is a different server from
MONGODB_URI, and should be a user that can only read.
"""
import logging
import os
import threading
import unicodedata

from pymongo import MongoClient

logger = logging.getLogger(__name__)

_client = None
_client_lock = threading.Lock()


def _database():
    global _client
    uri = os.environ.get("HR_MONGODB_URI")
    if not uri:
        return None
    with _client_lock:
        if _client is None:
            _client = MongoClient(uri, serverSelectionTimeoutMS=2500, timeoutMS=4000, maxPoolSize=2,
                                  readPreference="secondaryPreferred", appname="money-access-page")
    return _client["employee_db"]


def _key(name):
    """The two collections share no id, only the full name, spaced differently."""
    return "".join(unicodedata.normalize("NFC", name).split()) if isinstance(name, str) else ""


def _status(flags):
    if any(flag is True for flag in flags):
        return "active"  # someone who left and came back has an old record too
    if all(flag is False for flag in flags):
        return "left"
    return "unknown"  # is_active missing or not a boolean: do not guess


def lookup(user_ids):
    """Return {id: {"status": active|left|not_found|unknown, "name"}}, or None if HR cannot be read."""
    try:
        db = _database()
        if db is None:
            return None
        names = {}
        for row in db["liff_registrations"].find(
                {"liff_id": {"$in": list(user_ids)}}, {"_id": 0, "liff_id": 1, "employee_name": 1}):
            if _key(row.get("employee_name")):
                names.setdefault(row["liff_id"], []).append(row["employee_name"])
        flags = {}
        for row in db["employees"].find({}, {"_id": 0, "first_name": 1, "last_name": 1, "is_active": 1}):
            key = _key(row.get("first_name")) + _key(row.get("last_name"))
            flags.setdefault(key, []).append(row.get("is_active"))
        if not flags:
            return None  # an empty register means something is wrong, not that everyone is missing
        result = {}
        for uid in user_ids:
            matches = [(name, flags[_key(name)]) for name in names.get(uid, []) if _key(name) in flags]
            if matches:
                result[uid] = {"status": _status([f for _, found in matches for f in found]),
                               "name": " ".join(matches[-1][0].split())}
            else:
                registered = names.get(uid)
                result[uid] = {"status": "not_found",
                               "name": " ".join(registered[-1].split()) if registered else None}
        return result
    except Exception as e:  # nothing about HR may break the page; the text could contain the password
        logger.error("HR lookup failed: %s", type(e).__name__)
        return None
