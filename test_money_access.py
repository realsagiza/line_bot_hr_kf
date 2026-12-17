"""The access-management page, its list, history and HR badges. No network: LINE and MongoDB are mocked."""
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

DIR = tempfile.mkdtemp()
os.environ.setdefault("MONEY_INSTANCE_DIR", DIR)  # where main.py creates its session key
os.environ.setdefault("LINE_CHANNEL_SECRET", "test")
APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app")
sys.path.insert(0, APP)

import access_store as store  # noqa: E402
import hr_lookup  # noqa: E402
import money_auth  # noqa: E402
from main import app  # noqa: E402

BASE = "https://app.example.test"


def uid(n):
    return f"U{n:032x}"


OWNER, OWNER2, BOSS, STAFF, STRANGER = (uid(n) for n in range(1, 6))
WRITES = {
    "role": {"user_id": STAFF, "from": "staff", "role": "approver"},
    "remove": {"user_id": STAFF, "from": "staff"},
    "accept": {"user_id": STRANGER, "role": "approver"},
    "decline": {"user_id": STRANGER},
}


def path(name):
    return os.path.join(DIR, name)


def write(name, content):
    with open(path(name), "w", encoding="utf-8") as f:
        f.write(content if isinstance(content, str) else json.dumps(content))


def read(name):
    with open(path(name), encoding="utf-8") as f:
        return f.read()


class Base(unittest.TestCase):
    def setUp(self):
        # Another test file may have loaded the app first: never touch the real instance folder.
        p = patch.object(store, "INSTANCE_DIR", DIR)
        p.start()
        self.addCleanup(p.stop)
        for name in os.listdir(DIR):
            os.unlink(path(name))
        write("access.json", {"owners": {OWNER: "ตาม"}, "approvers": {BOSS: "boss"}, "staff": {STAFF: "staff"}})
        self.c = app.test_client()

    def login(self, user_id, name="Line Name", client=None):
        def get(url, **kw):
            if "verify" in url:
                return MagicMock(status_code=200, json=lambda: {
                    "client_id": money_auth.LIFF_CHANNEL_ID, "expires_in": 100})
            return MagicMock(status_code=200, json=lambda: {"userId": user_id, "displayName": name})
        with patch.object(money_auth.http, "get", side_effect=get):
            return (client or self.c).post("/money/api/session", json={"access_token": "t"}, base_url=BASE)

    def post(self, action, body, **kw):
        return self.c.post("/money/api/access/" + action, json=body, base_url=BASE, **kw)

    def get(self, url="/money/api/access"):
        return self.c.get(url, base_url=BASE)


class OwnerOnlyTest(Base):
    def test_staff_and_approvers_are_refused_everywhere(self):
        store.add_pending(STRANGER, "stranger")
        before = read("access.json"), read("pending.json")
        rules = [r for r in app.url_map.iter_rules() if r.endpoint.startswith("money_access.")]
        self.assertEqual(len(rules), 7)
        for user in (STAFF, BOSS):
            self.login(user)
            for rule in rules:
                for method in rule.methods - {"OPTIONS", "HEAD"}:
                    body = {**WRITES.get(rule.rule.rsplit("/", 1)[1], {}), "by_id": OWNER, "me": OWNER}
                    r = self.c.open(rule.rule, method=method, json=body, base_url=BASE)
                    self.assertEqual(r.status_code, 403, (user, rule.rule))
        self.assertEqual((read("access.json"), read("pending.json")), before)
        self.assertFalse(os.path.exists(path("history.jsonl")))

    def test_owner_is_also_approver_and_others_are_not_told_they_are_owner(self):
        answer = self.login(OWNER).get_json()
        self.assertTrue(answer["is_owner"] and answer["is_approver"])
        self.assertEqual(self.get("/money/access").status_code, 200)
        answer = self.login(BOSS).get_json()
        self.assertFalse(answer["is_owner"])
        self.assertNotIn("waiting_count", answer)

    def test_page_asks_for_login_first(self):
        self.assertEqual(self.get("/money/access").status_code, 401)

    def test_other_site_cannot_write(self):
        self.login(OWNER)
        for action, body in WRITES.items():
            self.assertEqual(self.post(action, body, headers={"Origin": "https://evil.example"}).status_code, 403)
        self.assertEqual(store.role_of(store.read_access(), STAFF), "staff")

    def test_removed_owner_loses_the_page_at_once(self):
        store.change_role(OWNER2, "owner", name="two")
        self.login(OWNER2)
        self.assertEqual(self.get().status_code, 200)
        store.change_role(OWNER2, "approver")
        self.assertEqual(self.get().status_code, 403)
        self.assertEqual(self.post("remove", WRITES["remove"]).status_code, 403)

    def test_owner_removed_after_the_guard_ran_is_still_refused(self):
        with self.assertRaises(store.ChangeRefused):
            store.change_role(STAFF, "approver", by_id=BOSS)
        store.add_pending(STRANGER, "x")
        with self.assertRaises(store.ChangeRefused):
            store.decline_pending(STRANGER, by_id=BOSS)

    def test_broken_or_missing_list_denies_owner_and_is_not_overwritten(self):
        self.login(OWNER)
        for content in ("{broken", "[]", '{"owners": 5}', '{"owners": {"%s": 1}}' % OWNER,
                        '{"owners": {"%s": "x"}, "staff": []}' % OWNER):
            write("access.json", content)
            self.assertEqual(self.get().status_code, 403, content)
            self.assertEqual(self.post("remove", WRITES["remove"]).status_code, 403)
            with self.assertRaises(store.AccessError):
                store.change_role(STAFF, None)
            self.assertEqual(read("access.json"), content)
        os.unlink(path("access.json"))
        self.assertEqual(self.get().status_code, 403)
        with self.assertRaises(store.AccessError):
            store.change_role(STAFF, None)

    def test_list_without_owners_still_works_for_everyone_else(self):
        write("access.json", {"staff": {STAFF: "s"}, "approvers": {BOSS: "b"}})  # today's file
        self.assertTrue(self.login(BOSS).get_json()["is_approver"])
        self.assertEqual(self.get("/money/access").status_code, 403)


class ChangesTest(Base):
    def test_change_role_and_remove_are_recorded_under_the_session_user(self):
        self.login(OWNER, name="Changed Line Name")
        self.assertEqual(self.post("role", {**WRITES["role"], "by_id": BOSS, "by_name": "Forged"}).status_code, 200)
        self.assertEqual(store.read_access()["approvers"][STAFF], "staff")
        self.assertEqual(self.post("remove", {"user_id": STAFF, "from": "approver"}).status_code, 200)
        history = self.get().get_json()["history"]
        self.assertEqual([(h["action"], h["from"], h["to"]) for h in history],
                         [("remove", "approver", None), ("change", "staff", "approver")])
        self.assertTrue(all((h["by_id"], h["by_name"], h["user_id"]) == (OWNER, "ตาม", STAFF) for h in history))

    def test_page_cannot_appoint_an_owner(self):
        store.add_pending(STRANGER, "x")
        self.login(OWNER)
        self.assertEqual(self.post("role", {**WRITES["role"], "role": "owner"}).status_code, 409)
        self.assertEqual(self.post("accept", {"user_id": STRANGER, "role": "owner"}).status_code, 409)
        self.assertEqual(list(store.read_access()["owners"]), [OWNER])

    def test_last_owner_cannot_be_removed_or_demoted(self):
        self.login(OWNER)
        self.assertEqual(self.post("remove", {"user_id": OWNER, "from": "owner"}).status_code, 409)
        self.assertEqual(self.post("role", {"user_id": OWNER, "from": "owner", "role": "approver"}).status_code, 409)
        store.change_role(OWNER2, "owner", name="two")
        self.assertEqual(self.post("remove", {"user_id": OWNER2, "from": "owner"}).status_code, 200)
        self.assertEqual(list(store.read_access()["owners"]), [OWNER])

    def test_stale_screen_is_refused(self):
        self.login(OWNER)
        store.change_role(STAFF, "approver")
        self.assertEqual(self.post("remove", WRITES["remove"]).status_code, 409)
        self.assertEqual(store.role_of(store.read_access(), STAFF), "approver")

    def test_bad_input_changes_nothing(self):
        self.login(OWNER)
        before = read("access.json")
        for action in WRITES:
            for body in ([], {}, {"user_id": 5}, {"user_id": "x", "from": "staff", "role": "staff"},
                         {"user_id": uid(99), "from": "staff", "role": "staff"},
                         {"user_id": STAFF, "from": [], "role": "x"}):
                self.assertEqual(self.post(action, body).status_code, 409, (action, body))
        self.assertEqual(read("access.json"), before)

    def test_failed_save_changes_neither_list_nor_history(self):
        store.change_role(STAFF, "approver")
        before = read("access.json"), read("history.jsonl")
        self.login(OWNER)
        with patch.object(store.os, "replace", side_effect=OSError):
            self.assertEqual(self.post("remove", {"user_id": STAFF, "from": "approver"}).status_code, 503)
        with patch.object(store, "_append_history", side_effect=OSError):
            self.assertEqual(self.post("remove", {"user_id": STAFF, "from": "approver"}).status_code, 503)
        self.assertEqual((read("access.json"), read("history.jsonl")), before)
        self.assertEqual([n for n in os.listdir(DIR) if n.startswith("access.json.")], [])

    def test_damaged_history_line_is_skipped_and_not_merged(self):
        write("history.jsonl", '{"action": "add"}\n{"cut off')
        store.change_role(STAFF, None)
        self.assertEqual([h["action"] for h in store.read_history()], ["remove", "add"])

    def test_files_are_private(self):
        store.add_pending(STRANGER, "x")
        store.change_role(STAFF, None)
        for name in ("access.json", "history.jsonl", "pending.json", "access.lock"):
            self.assertEqual(os.stat(path(name)).st_mode & 0o777, 0o600, name)


class CliAndConcurrencyTest(Base):
    def cli(self, *args):
        return subprocess.run([sys.executable, os.path.join(APP, "manage_money_access.py"), *args],
                              env={**os.environ, "MONEY_INSTANCE_DIR": DIR, "PYTHONIOENCODING": "utf-8"},
                              capture_output=True, text=True, encoding="utf-8")

    def test_cli_commands(self):
        new = uid(50)
        self.assertEqual(self.cli("add", new, "ใหม่").returncode, 0)
        self.assertEqual(store.read_access()["staff"][new], "ใหม่")
        self.assertEqual(self.cli("add", new, "ใหม่", "--approver").returncode, 0)
        self.assertEqual(self.cli("--by", "admin", "role", new, "owner").returncode, 0)
        self.assertEqual(store.role_of(store.read_access(), new), "owner")
        self.assertEqual(self.cli("remove", OWNER).returncode, 0)
        for args in (("remove", new), ("role", new, "staff"), ("add", new, "x"), ("add", "Ubad", "x"),
                     ("remove", uid(77))):
            self.assertEqual(self.cli(*args).returncode, 1, args)
        self.assertEqual(list(store.read_access()["owners"]), [new])
        self.assertIn("admin: change", self.cli("history").stdout)
        self.assertIn(new, self.cli("list").stdout)

    def test_cli_creates_a_first_list_but_never_replaces_a_broken_one(self):
        write("access.json", "{broken")
        self.assertEqual(self.cli("add", STAFF, "x").returncode, 1)
        self.assertEqual(read("access.json"), "{broken")
        os.unlink(path("access.json"))
        self.assertEqual(self.cli("add", OWNER, "x", "--owner").returncode, 0)
        self.assertEqual(list(store.read_access()["owners"]), [OWNER])

    def test_page_and_cli_at_the_same_time_lose_nothing(self):
        errors = []

        def web(start):
            try:
                for n in range(start, start + 20):
                    store.change_role(uid(n), "staff", name=str(n), by_id=OWNER)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=web, args=(s,)) for s in (1000, 2000, 3000)]
        for t in threads:
            t.start()
        for n in range(4000, 4005):
            self.assertEqual(self.cli("add", uid(n), str(n)).returncode, 0)
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(store.read_access()["staff"]), 1 + 60 + 5)
        self.assertEqual(len(store.read_history()), 65)

    def test_two_owners_removing_each_other_leaves_one(self):
        for _ in range(10):
            write("access.json", {"owners": {OWNER: "1", OWNER2: "2"}})

            def remove(target, by):
                try:
                    store.change_role(target, None, by_id=by)
                except store.ChangeRefused:
                    pass
            threads = [threading.Thread(target=remove, args=a) for a in ((OWNER, OWNER2), (OWNER2, OWNER))]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(len(store.read_access()["owners"]), 1)

    def test_stuck_lock_gives_an_error_instead_of_hanging(self):
        self.login(OWNER)
        with patch.object(store, "LOCK_TIMEOUT_SECONDS", 0.1), store._locked():
            self.assertEqual(self.post("remove", WRITES["remove"]).status_code, 503)


class PendingTest(Base):
    def test_stranger_waits_without_getting_access_then_is_accepted(self):
        visitor = app.test_client()
        r = self.login(STRANGER, name="สมชาย", client=visitor)
        self.assertEqual((r.status_code, r.get_json()["access_request"]), (403, "waiting"))
        self.assertEqual(visitor.get("/money/inventory", base_url=BASE).status_code, 401)
        self.assertEqual(self.login(OWNER).get_json()["waiting_count"], 1)
        self.assertEqual([p["name"] for p in self.get().get_json()["waiting"]], ["สมชาย"])
        self.assertEqual(self.post("accept", {"user_id": STRANGER, "role": "staff", "name": "Forged"}).status_code, 200)
        self.assertEqual(store.read_access()["staff"][STRANGER], "สมชาย")
        self.assertEqual(self.get().get_json()["waiting"], [])
        self.assertEqual(self.login(STRANGER, client=visitor).status_code, 200)

    def test_cannot_accept_someone_who_never_asked_or_already_has_access(self):
        self.login(OWNER)
        self.assertEqual(self.post("accept", {"user_id": STRANGER, "role": "staff"}).status_code, 409)
        store.add_pending(STAFF, "x")
        self.assertEqual(self.post("accept", {"user_id": STAFF, "role": "approver"}).status_code, 409)
        self.assertEqual(store.role_of(store.read_access(), STAFF), "staff")

    def test_declined_person_stays_declined_but_can_be_accepted_later(self):
        self.login(STRANGER)
        self.login(OWNER)
        self.assertEqual(self.post("decline", {"user_id": STRANGER}).status_code, 200)
        self.assertEqual(self.post("decline", {"user_id": STRANGER}).status_code, 409)
        self.assertEqual(self.login(STRANGER).get_json()["access_request"], "declined")
        self.login(OWNER)
        data = self.get().get_json()
        self.assertEqual((len(data["waiting"]), len(data["declined"])), (0, 1))
        self.assertEqual(data["history"][0]["action"], "decline")
        self.assertEqual(self.post("accept", {"user_id": STRANGER, "role": "staff"}).status_code, 200)

    def test_strangers_cannot_flood_the_list(self):
        for n in range(100, 100 + store.MAX_WAITING + 20):
            store.add_pending(uid(n), "spam")
        self.assertEqual(len(store.list_pending()[0]), store.MAX_WAITING)
        self.assertEqual(self.login(STRANGER).get_json()["access_request"], "full")
        with patch.object(store, "_write_json") as save:  # coming back again and again writes nothing
            self.assertEqual(store.add_pending(uid(100), "spam"), "waiting")
            save.assert_not_called()

    def test_declined_list_is_limited(self):
        with patch.object(store, "MAX_DECLINED", 3):
            for n in range(100, 106):
                store.add_pending(uid(n), "x")
                store.decline_pending(uid(n), by_id=OWNER)
        self.assertEqual(len(store.list_pending()[1]), 3)

    def test_old_requests_expire(self):
        write("pending.json", {STRANGER: {"name": "x", "status": "waiting", "at": 1000}})
        self.assertEqual(store.list_pending(), ([], []))

    def test_damaged_pending_file_blocks_nobody(self):
        self.login(OWNER)
        for content in ("{broken", "[]", '{"%s": 5}' % STRANGER, '{"%s": {"name": "x"}}' % STRANGER):
            write("pending.json", content)
            self.assertEqual(self.get().status_code, 200, content)

    def test_broken_access_list_does_not_put_employees_on_the_waiting_list(self):
        write("access.json", "{broken")
        self.assertEqual(self.login(STAFF).status_code, 403)
        self.assertFalse(os.path.exists(path("pending.json")))

    def test_login_is_still_refused_cleanly_when_the_request_cannot_be_saved(self):
        with patch.object(store, "_write_json", side_effect=OSError):
            r = self.login(STRANGER)
        self.assertEqual((r.status_code, r.get_json()["access_request"]), (403, "full"))

    def test_removed_person_who_returns_is_marked(self):
        store.change_role(STAFF, None)
        self.login(STAFF)
        self.login(OWNER)
        self.assertTrue(self.get().get_json()["waiting"][0]["removed_at"])

    def test_hostile_names_are_cleaned_and_never_put_in_html(self):
        self.assertEqual(store.clean_name("a‮b\u0000\n c"), "ab c")
        self.assertEqual(len(store.clean_name("x" * 500)), 60)
        self.assertEqual(store.clean_name("​"), "(ไม่มีชื่อ)")
        self.login(STRANGER, name="<img src=x onerror=alert(1)>")
        self.login(OWNER)
        page = self.get("/money/access").get_data(as_text=True)
        self.assertNotIn("onerror", page)
        self.assertIn("application/json", self.get().headers["Content-Type"])
        self.assertNotRegex(page, r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\{\{|\|\s*safe")


class HrTest(Base):
    def lookup(self, registrations, employees):
        db = {"liff_registrations": MagicMock(), "employees": MagicMock()}
        db["liff_registrations"].find.return_value = registrations
        db["employees"].find.return_value = employees
        with patch.object(hr_lookup, "_database", return_value=db):
            result = hr_lookup.lookup([OWNER, BOSS, STAFF, STRANGER])
        for collection in db.values():  # read only: find() and nothing else
            self.assertTrue(all(c[0] == "find" for c in collection.method_calls))
        return result

    def test_left_is_separate_from_not_found(self):
        result = self.lookup(
            [{"liff_id": OWNER, "employee_name": "ตาม  ใจดี"}, {"liff_id": BOSS, "employee_name": "บอส เก่า"},
             {"liff_id": STAFF, "employee_name": "ไม่มี ในทะเบียน"}],
            [{"first_name": "ตาม", "last_name": " ใจดี", "is_active": True},
             {"first_name": "บอส", "last_name": "เก่า", "is_active": False}])
        self.assertEqual([result[u]["status"] for u in (OWNER, BOSS, STAFF, STRANGER)],
                         ["active", "left", "not_found", "not_found"])

    def test_rehired_person_is_active_and_odd_status_is_not_guessed(self):
        result = self.lookup(
            [{"liff_id": OWNER, "employee_name": "ก ข"}, {"liff_id": BOSS, "employee_name": "ค ง"}],
            [{"first_name": "ก", "last_name": "ข", "is_active": False},
             {"first_name": "ก", "last_name": "ข", "is_active": True}, {"first_name": "ค", "last_name": "ง"}])
        self.assertEqual((result[OWNER]["status"], result[BOSS]["status"]), ("active", "unknown"))

    def test_empty_register_counts_as_failure(self):
        self.assertIsNone(self.lookup([], []))

    def test_failure_or_missing_setting_changes_nothing_and_leaks_nothing(self):
        self.login(OWNER)
        before = read("access.json")
        with patch.dict(os.environ):
            os.environ.pop("HR_MONGODB_URI", None)
            self.assertEqual(self.get("/money/api/access/hr").get_json(), {"available": False, "people": {}})
        with patch.object(hr_lookup, "_database", side_effect=RuntimeError("mongodb://u:secret@h")):
            with self.assertLogs("hr_lookup", "ERROR") as logs:
                r = self.get("/money/api/access/hr")
        self.assertEqual((r.status_code, r.get_json()["available"]), (200, False))
        self.assertNotIn("secret", str(logs.output) + r.get_data(as_text=True))
        self.assertEqual(self.get().status_code, 200)
        self.assertEqual(read("access.json"), before)

    def test_no_password_in_the_code(self):
        for name in os.listdir(APP):
            if name.endswith(".py"):
                with open(os.path.join(APP, name), encoding="utf-8") as f:
                    self.assertIsNone(re.search(r"mongodb(\+srv)?://[^\s\"']*:[^\s\"']*@", f.read()), name)


if __name__ == "__main__":
    unittest.main()
