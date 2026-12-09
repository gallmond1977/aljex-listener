"""Dropdown arrows on parent rows (My Customers, parent page) and the bill-to / no-fake-overdue changes."""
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


def fixtures():
    cust = [("8100", "ARMSTRONG C/O B.B.A."), ("8101", "WAVE- ARMSTRONG"), ("8102", "WAVE- ARMSTRONG BELCAMP"),
            ("8103", "WAVE - BUFFALO"), ("8200", "PLAIN CO")]
    return {
        "/records/customers": [{"data": {"id": c, "name": n, "sales_rep": "", "city": "X", "state": "GA"}} for c, n in cust],
        "/records/salesreps": [],
        "/records/loads": [],
        # parent is on Mitchell's operations list; its locations are on nobody's list
        "/service-assignments": [{"customer_id": "8100", "service_rep": "MITCHELL TUCKER"}],
        "/parent-links": [
            {"customer_id": "8101", "parent_id": "8100", "location_label": "Alpharetta", "source": "manual"},
            {"customer_id": "8102", "parent_id": "8100", "location_label": "Belcamp", "source": "manual"},
        ],
    }


@unittest.skipUnless(sync_playwright and CHROME, "needs Playwright and Chrome")
class DropdownTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fix = fixtures()
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(executable_path=CHROME, headless=True, args=["--no-sandbox"])
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            html = f.read()

        def handle(route):
            req = route.request
            path = req.url[len(BASE):].split("?")[0]
            if path == "/crm":
                return route.fulfill(status=200, content_type="text/html", body=html)
            if req.method == "POST":
                return route.fulfill(status=405, content_type="application/json", body="{}")
            return route.fulfill(status=200, content_type="application/json", body=json.dumps(cls.fix.get(path, [])))

        cls.page = cls.browser.new_page(viewport={"width": 1400, "height": 1000})
        cls.errors = []
        cls.page.on("pageerror", lambda e: cls.errors.append(str(e)))
        cls.page.route(BASE + "/**", handle)
        cls.page.goto(BASE + "/crm")
        cls.page.fill("#user-in", "u")
        cls.page.fill("#pass-in", "p")
        cls.page.click(".go-btn")
        cls.page.wait_for_selector(".day-stat", timeout=30000)
        cls.page.evaluate("() => switchTab('service')")
        cls.page.evaluate("() => { document.getElementById('service-whoami-select').value = 'MITCHELL TUCKER'; renderServiceRoster(); }")

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def test_arrow_shows_even_if_locations_not_on_list_and_collapsed_by_default(self):
        p = self.page
        arrow = p.locator("#service-body tr[data-service-cid='8100'] .pa-expand")
        self.assertEqual(arrow.count(), 1)
        self.assertEqual(arrow.get_attribute("aria-expanded"), "false")
        self.assertFalse(p.is_visible("#service-body tr[data-service-cid='8101']"))
        arrow.click()
        self.assertTrue(p.is_visible("#service-body tr[data-service-cid='8101']"))
        self.assertIn("Alpharetta", p.inner_text("#service-body tr[data-service-cid='8101']"))
        self.assertIn("Belcamp", p.inner_text("#service-body tr[data-service-cid='8102']"))

    def test_parent_page_bill_to_and_dropdown(self):
        p = self.page
        p.evaluate("() => openCustomerDetail('8100')")
        txt = p.inner_text("#customer-page")
        self.assertIn("Bill-to", txt)
        self.assertNotIn("Log call for HQ", txt)
        self.assertNotIn("Headquarters", txt)
        self.assertIn("billed to this account", txt)
        # Gene, 12/9 12:01 PM: the parent page lists its locations open, with no toggle.
        self.assertEqual(p.locator("#pa-section tr.pa-self .pa-expand").count(), 0)
        self.assertTrue(p.is_visible("#pa-section tr.pa-loc-row"))
        status = p.inner_text("#pa-section")
        self.assertNotIn("Overdue follow-up", status)
        self.assertIn("No next call", status)

    def test_no_script_errors(self):
        self.assertEqual(self.errors, [])
