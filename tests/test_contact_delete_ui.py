"""Customer page: each contact has a Delete button (desktop and phone) that asks
"Delete contact NAME?" and removes only that contact."""
import json
import os
import shutil
import unittest

try:
    from playwright.sync_api import sync_playwright
except Exception:  # pragma: no cover
    sync_playwright = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
BASE = "https://aljex-listener.onrender.com"
IPHONE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1")


@unittest.skipUnless(sync_playwright and CHROME, "needs Playwright and Chrome")
class ContactDeleteUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(executable_path=CHROME, headless=True, args=["--no-sandbox"])
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            cls.html = f.read()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def run_case(self, mobile):
        contacts = [
            {"id": 1, "customer_id": "9000", "name": "ANN KEEP", "phone": "8641111111", "email": "", "is_primary": 1},
            {"id": 2, "customer_id": "9000", "name": "BOB DROP", "phone": "8642222222", "email": "", "is_primary": 0},
        ]
        posted = []
        fix = {
            "/records/customers": [{"data": {"id": "9000", "name": "TEST CO", "city": "GREER", "state": "SC"}}],
            "/records/salesreps": [],
            "/records/loads": [],
        }
        html = self.html

        def handle(route):
            req = route.request
            path = req.url[len(BASE):].split("?")[0]
            if path == "/crm":
                return route.fulfill(status=200, content_type="text/html", body=html)
            if path == "/customer-contacts" and req.method == "GET":
                return route.fulfill(status=200, content_type="application/json", body=json.dumps(contacts))
            if path.startswith("/customer-contacts/") and req.method == "POST":
                body = json.loads(req.post_data or "{}")
                posted.append(body)
                if body.get("action") == "delete":
                    contacts[:] = [c for c in contacts if c["id"] != body.get("contact_id")]
                return route.fulfill(status=200, content_type="application/json", body='{"status":"ok"}')
            if req.method not in ("GET", "HEAD"):
                return route.fulfill(status=405, content_type="application/json", body="{}")
            return route.fulfill(status=200, content_type="application/json", body=json.dumps(fix.get(path, [])))

        kw = {"viewport": {"width": 390, "height": 844}, "user_agent": IPHONE_UA, "is_mobile": True, "has_touch": True} if mobile \
            else {"viewport": {"width": 1400, "height": 1000}}
        ctx = self.browser.new_context(**kw)
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route(BASE + "/**", handle)
        page.goto(BASE + "/crm")
        page.fill("#user-in", "u")
        page.fill("#pass-in", "p")
        page.click(".go-btn")
        page.wait_for_selector("#app-view", state="visible", timeout=30000)
        page.evaluate("() => openCustomerDetail('9000')")
        page.wait_for_timeout(500)
        btns = page.locator(".cp-contact button.contact-delete")
        self.assertEqual(btns.count(), 2)
        for i in range(btns.count()):
            box = btns.nth(i).bounding_box()
            self.assertIsNotNone(box)
            self.assertLessEqual(box["x"] + box["width"], 390 if mobile else 1400)
        page.locator(".cp-contact[data-contact-row='2'] button.contact-delete").click()
        page.wait_for_selector("#confirm-modal.open", timeout=5000)
        self.assertIn("Delete contact Bob Drop?", page.inner_text("#confirm-body"))
        page.click("#confirm-ok")
        page.wait_for_timeout(800)
        self.assertEqual([p.get("action") for p in posted], ["delete"])
        self.assertEqual(posted[0].get("contact_id"), 2)
        self.assertEqual(page.locator(".cp-contact[data-contact-row='2']").count(), 0)
        self.assertEqual(page.locator(".cp-contact[data-contact-row='1']").count(), 1)
        self.assertEqual(errors, [])
        ctx.close()

    def test_desktop(self):
        self.run_case(False)

    def test_phone(self):
        self.run_case(True)


if __name__ == "__main__":
    unittest.main()
