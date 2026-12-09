"""Parent dropdown opens/closes with a real click everywhere, including My Day lists
whose sub-rows are locations (regression: PR #59 made the Overdue list throw on a
location sub-row, so the click looked dead). The control is a text button
"Show N locations" / "Hide locations"."""
import json
import os
import shutil
import unittest
from datetime import date, datetime, timedelta, timezone

try:
    from playwright.sync_api import sync_playwright
except Exception:  # pragma: no cover
    sync_playwright = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
BASE = "https://aljex-listener.onrender.com"


def d(days_ago):
    return (date.today() - timedelta(days=days_ago)).isoformat()


def build_fixtures():
    customers = [
        ("9000", "BBC PARENT", "MT"),
        ("9001", "BBC LOC ONE", "MT"),
        ("9002", "BBC LOC TWO", "MT"),
        ("9100", "PLAIN CO", "MT"),
    ]
    loads = []
    n = [1]
    for cid in ("9000", "9001", "9002", "9100"):
        for ago in (60, 50, 40):
            n[0] += 1
            loads.append({"data": {"id": str(n[0]), "customer_id": cid, "delivery_date": d(ago), "pickup_date": d(ago)}})
    return {
        "/records/customers": [{"data": {"id": c, "name": nm, "sales_rep": rep, "city": "HALEYVILLE", "state": "AL"}} for c, nm, rep in customers],
        "/records/salesreps": [{"data": {"salesrep_id": "MT", "salesrep_name": "MITCHELL TUCKER"}}],
        "/records/loads": loads,
        # scheduled next calls in the past -> Overdue next calls
        "/service-notes": [
            {"customer_id": "9000", "next_touch_date": d(5), "last_touched": "", "next_action": "", "notes": "call"},
            {"customer_id": "9100", "next_touch_date": d(3), "last_touched": "", "next_action": "", "notes": ""},
        ],
        "/note-history": [
            {"id": 1, "customer_id": "9000", "created_by": "MITCHELL TUCKER", "created_at": datetime.now(timezone.utc).isoformat(), "note": "Talked"},
        ],
        "/parent-links": [
            {"customer_id": "9001", "parent_id": "9000", "location_label": "Loc One", "source": "manual"},
            {"customer_id": "9002", "parent_id": "9000", "location_label": "Loc Two", "source": "manual"},
        ],
    }


@unittest.skipUnless(sync_playwright and CHROME, "needs Playwright and Chrome")
class DropdownClickTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fix = build_fixtures()
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(executable_path=CHROME, headless=True, args=["--no-sandbox"])
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            html = f.read()

        def handle(route):
            req = route.request
            path = req.url[len(BASE):].split("?")[0]
            if path == "/crm":
                return route.fulfill(status=200, content_type="text/html", body=html)
            if req.method not in ("GET", "HEAD"):
                return route.fulfill(status=405, content_type="application/json", body="{}")
            return route.fulfill(status=200, content_type="application/json", body=json.dumps(cls.fix.get(path, [])),
                                 headers={"Access-Control-Allow-Origin": "*"})

        cls.page = cls.browser.new_page(viewport={"width": 1400, "height": 1000})
        cls.errors = []
        cls.page.on("pageerror", lambda e: cls.errors.append(str(e)))
        cls.page.route(BASE + "/**", handle)
        cls.page.goto(BASE + "/crm")
        cls.page.fill("#user-in", "u")
        cls.page.fill("#pass-in", "p")
        cls.page.click(".go-btn")
        cls.page.wait_for_selector(".day-stat", timeout=30000)
        cls.page.select_option("#day-person-select", "MITCHELL TUCKER")
        cls.page.wait_for_timeout(300)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def subs(self):
        return self.page.locator("#day-sec-overdue .day-item.pa-sub")

    def test_myday_overdue_parent_opens_and_closes_on_real_click(self):
        p = self.page
        p.evaluate("() => openDayView('overdue')")
        p.wait_for_timeout(200)
        btn = p.locator("#day-sec-overdue button.pa-expand[data-expand-key='day-overdue:9000']")
        self.assertEqual(btn.count(), 1)
        self.assertEqual(self.subs().count(), 0)
        btn.click()
        p.wait_for_timeout(200)
        self.assertEqual(self.errors, [])
        self.assertEqual(self.subs().count(), 2)
        self.assertIn("Loc One", p.inner_text("#day-sec-overdue"))
        btn = p.locator("#day-sec-overdue button.pa-expand[data-expand-key='day-overdue:9000']")
        self.assertEqual(btn.get_attribute("aria-expanded"), "true")
        self.assertIn("Hide locations", btn.inner_text())
        btn.click()
        p.wait_for_timeout(200)
        self.assertEqual(self.subs().count(), 0)
        self.assertEqual(self.errors, [])

    def test_myday_logged_today_parent_opens_and_closes(self):
        # Gene, 12/9 12:00 PM: Armstrong in Mitchell's Logged Today did nothing (logged rows
        # carry a call entry; the location sub-rows didn't, and the redraw crashed).
        p = self.page
        p.evaluate("() => backToMyDay()")
        p.wait_for_timeout(200)
        btn = p.locator("#day-sec-logged button.pa-expand[data-expand-key='day-logged:9000']")
        self.assertEqual(btn.count(), 1)
        self.assertEqual(p.locator("#day-sec-logged .day-item.pa-sub").count(), 0)
        btn.click()
        p.wait_for_timeout(200)
        self.assertEqual(self.errors, [])
        self.assertEqual(p.locator("#day-sec-logged .day-item.pa-sub").count(), 2)
        self.assertIn("Hide locations", btn.inner_text())
        btn.click()
        p.wait_for_timeout(200)
        self.assertEqual(p.locator("#day-sec-logged .day-item.pa-sub").count(), 0)
        self.assertEqual(self.errors, [])

    def test_button_is_text_not_play_triangle(self):
        p = self.page
        html = p.evaluate("() => expandBtnHtml(false, 'list', 'k', 3) + '|' + expandBtnHtml(true, 'list', 'k', 3)")
        self.assertIn("Show 3 locations", html)
        self.assertIn("Hide locations", html)
        self.assertNotIn("\u25b6", html)


if __name__ == "__main__":
    unittest.main()
