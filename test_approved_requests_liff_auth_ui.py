import os
import unittest

TEMPLATES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app", "templates")


def read(name):
    with open(os.path.join(TEMPLATES, name), encoding="utf-8") as f:
        return f.read()


class TestMoneySignInUi(unittest.TestCase):
    def test_sign_in_page_has_loading_and_fallback(self):
        html = read("money_login.html")
        self.assertIn('id="auth-loading"', html)
        self.assertIn("กำลังตรวจสอบสิทธิ์ผู้ใช้งาน", html)
        self.assertIn("LIFF initialization failed", html)
        self.assertIn("ไม่สามารถตรวจสอบสิทธิ์ผู้ใช้งานได้", html)

    def test_approver_list_is_not_in_the_browser(self):
        for name in ("approved_requests.html", "money_liff.html"):
            self.assertNotRegex(read(name), r"U[0-9a-f]{32}")


if __name__ == "__main__":
    unittest.main()
