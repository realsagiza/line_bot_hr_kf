"""Access control for the cash pages. No network: LINE, MongoDB and the cash machine are mocked."""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

TMP = tempfile.mkdtemp()
os.environ["MONEY_INSTANCE_DIR"] = TMP
os.environ.setdefault("LINE_CHANNEL_SECRET", "test")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "app"))

import access_store  # noqa: E402
import approved_requests as ar  # noqa: E402
import money_auth  # noqa: E402
from main import app  # noqa: E402

STAFF, BOSS, STRANGER = "U" + "a" * 32, "U" + "b" * 32, "U" + "c" * 32
BASE = "https://app.example.test"


def set_access(staff, approvers):
    with open(os.path.join(TMP, "access.json"), "w") as f:
        json.dump({"staff": staff, "approvers": approvers}, f)


def line(user_id, client_id=money_auth.LIFF_CHANNEL_ID, expires=100, status=200):
    def get(url, **kw):
        if "verify" in url:
            return MagicMock(status_code=status, json=lambda: {"client_id": client_id, "expires_in": expires})
        return MagicMock(status_code=200, json=lambda: {"userId": user_id, "displayName": "Real Name"})
    return get


class MoneyAuthTest(unittest.TestCase):
    def setUp(self):
        # Another test file may have loaded the app first: never touch the real instance folder.
        p = patch.object(access_store, "INSTANCE_DIR", TMP)
        p.start()
        self.addCleanup(p.stop)
        set_access({STAFF: "staff"}, {BOSS: "boss"})
        self.c = app.test_client()
        for target in ("requests_collection", "deposit_requests_collection", "transactions_collection"):
            p = patch.object(ar, target)
            setattr(self, target, p.start())
            self.addCleanup(p.stop)
        self.requests_collection.find.return_value.sort.return_value = []
        self.deposit_requests_collection.find.return_value.sort.return_value = []
        p = patch.object(ar.requests, "post")
        self.machine_post = p.start()
        self.addCleanup(p.stop)

    def login(self, user_id, **kw):
        with patch.object(money_auth.http, "get", side_effect=line(user_id, **kw)):
            return self.c.post("/money/api/session", json={"access_token": "t"}, base_url=BASE)

    def call(self, method, path, **kw):
        return self.c.open(path, method=method, base_url=BASE, **kw)

    def test_every_route_is_denied_without_login(self):
        checked = 0
        for rule in app.url_map.iter_rules():
            if rule.endpoint in money_auth.PUBLIC_ENDPOINTS:
                continue
            path = rule.rule.replace("<request_id>", "x")
            for method in rule.methods - {"OPTIONS", "HEAD"}:
                r = self.call(method, path, json={"user_id": BOSS, "userId": BOSS})
                self.assertIn(r.status_code, (303, 401), (method, path))
                checked += 1
        self.assertGreaterEqual(checked, 17)
        self.machine_post.assert_not_called()
        self.requests_collection.update_one.assert_not_called()
        self.requests_collection.find_one.assert_not_called()

    def test_public_endpoints_are_exactly_these(self):
        self.assertEqual(money_auth.PUBLIC_ENDPOINTS, {
            "static", "webhook", "money_auth.create_session", "approved_requests.money_liff_home"})
        self.assertEqual(self.call("GET", "/money/liff").status_code, 200)

    def test_bad_tokens_rejected(self):
        self.assertEqual(self.login(BOSS, client_id="999").status_code, 401)  # another LINE app's token
        self.assertEqual(self.login(BOSS, expires=0).status_code, 401)
        self.assertEqual(self.login(BOSS, status=400).status_code, 401)
        self.assertEqual(self.login(BOSS, status=500).status_code, 503)
        for body in ({}, [], {"access_token": 5}, {"access_token": ""}):
            self.assertEqual(self.call("POST", "/money/api/session", json=body).status_code, 400)
        self.assertEqual(self.call("GET", "/money/approved-requests").status_code, 401)

    def test_stranger_with_real_line_account_rejected(self):
        r = self.login(STRANGER)
        self.assertEqual(r.status_code, 403)
        self.assertIn(STRANGER, r.get_json()["message"])
        self.assertEqual(self.call("GET", "/money/inventory").status_code, 401)

    def test_staff_cannot_approve(self):
        self.assertFalse(self.login(STAFF).get_json()["is_approver"])
        self.assertEqual(self.call("GET", "/money/request-status").status_code, 200)
        self.assertEqual(self.call("GET", "/money/approved-requests").status_code, 403)
        for path in ("approve", "approve-manual", "reject"):
            self.assertEqual(self.call("POST", f"/money/{path}/x").status_code, 403)
        self.machine_post.assert_not_called()
        self.requests_collection.update_one.assert_not_called()

    def test_approver_can_open_list_and_reject_under_own_name(self):
        self.assertTrue(self.login(BOSS).get_json()["is_approver"])
        self.assertEqual(self.call("GET", "/money/approved-requests").status_code, 200)
        r = self.call("POST", "/money/reject/x", data={"approver_name": "Forged"}, headers={"Origin": BASE})
        self.assertEqual(r.status_code, 302)
        update = self.requests_collection.update_one.call_args[0][1]
        self.assertEqual(update["$push"]["status_history"]["by"], "Real Name")

    def test_request_records_real_user_not_the_one_in_the_body(self):
        self.login(STAFF)
        r = self.call("POST", "/money/api/withdraw-request", json={
            "userId": BOSS, "displayName": "Forged", "amount": "100", "reason": "ice", "location": "โนนิโกะ"})
        self.assertEqual(r.status_code, 200, r.get_json())
        doc = self.requests_collection.insert_one.call_args[0][0]
        self.assertEqual(doc["user_id"], STAFF)
        self.assertNotIn("Forged", json.dumps(doc, ensure_ascii=False, default=str))

    def test_staff_deposit_end_and_direct_withdraw_reach_machine(self):
        self.login(STAFF)
        self.requests_collection.aggregate.return_value = []
        self.machine_post.return_value.json.return_value = {"success": True, "transaction_status": "success"}
        self.call("POST", "/money/api/withdraw-direct",
                  json={"user_id": "x", "location": "โนนิโกะ", "denominations": {"10000": 1}})
        self.call("POST", "/money/api/replenishment-end",
                  json={"deposit_id": "d", "session_id": "s", "reason_code": "change", "location": "โนนิโกะ", "amount": 5})
        self.assertEqual([c[0][0] for c in self.machine_post.call_args_list],
                         ["http://10.0.0.14:5000/cashout/request", "http://10.0.0.14:5000/replenishment/end"])

    def test_removed_user_loses_access_at_once(self):
        self.login(BOSS)
        set_access({STAFF: "staff"}, {})
        self.assertEqual(self.call("POST", "/money/approve/x").status_code, 403)

    def test_missing_or_broken_access_file_denies_all(self):
        self.login(BOSS)
        for content in ("{broken", "[]", '{"approvers": 5}'):
            with open(os.path.join(TMP, "access.json"), "w") as f:
                f.write(content)
            self.assertEqual(self.call("GET", "/money/approved-requests").status_code, 403)

    def test_other_site_cannot_post(self):
        self.login(BOSS)
        r = self.call("POST", "/money/approve/x", headers={"Origin": "https://evil.example"})
        self.assertEqual(r.status_code, 403)
        self.requests_collection.find_one.assert_not_called()

    def test_forged_cookie_rejected(self):
        self.c.set_cookie("money_session", "eyJtb25leV91c2VyIjp7ImlkIjoieCJ9fQ.x.y", domain="app.example.test", path="/money")
        self.assertEqual(self.call("GET", "/money/inventory").status_code, 401)

    def test_cookie_flags(self):
        cookie = self.login(STAFF).headers["Set-Cookie"]
        for flag in ("Secure", "HttpOnly", "SameSite=Lax", "Path=/money"):
            self.assertIn(flag, cookie)

    def test_proxy_only_reaches_known_machines(self):
        self.login(STAFF)
        with patch.object(ar.requests, "get") as get:
            get.return_value.json.return_value = {"amount_baht": 20}
            r = self.call("GET", "/money/api/socket-latest-proxy?branch_base_url=http://10.0.0.2:27017")
            self.assertEqual(r.status_code, 400)
            get.assert_not_called()
            r = self.call("GET", "/money/api/socket-latest-proxy?branch_base_url=http://10.0.0.15:5000")
            self.assertEqual(r.get_json()["amount_baht"], 20)


if __name__ == "__main__":
    unittest.main()
