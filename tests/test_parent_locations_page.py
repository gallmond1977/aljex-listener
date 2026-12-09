"""Parent accounts on the page: grouped My Customers rows, Possible locations, move / promote.

Opens index.html in headless Chrome with the server stubbed out. Skipped
without Playwright and Chrome.
"""

import json
import os
import shutil
import unittest
from datetime import date, timedelta

try:
    from playwright.sync_api import sync_playwright
except Exception:  # pragma: no cover
    sync_playwright = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHROME = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
BASE = "https://aljex-listener.onrender.com"


def d(days_ago):
    return (date.today() - timedelta(days=days_ago)).isoformat()


def fixtures():
    cust = [
        ("7100", "ACME PIPE AND SUPPLY", "COLUMBUS"),
        ("7101", "ACME PIPE - LEESBURG", "LEESBURG"),
        ("7102", "ACME PIPE - BYRON", "BYRON"),
        ("7103", "ACME PIPE - AUBURN", "AUBURN"),      # unlinked, has shipped -> suggested and ticked
        ("7104", "ACME PIPE SITE", "PERRY"),           # unlinked, never shipped -> behind "Show more"
        ("7105", "ACME BAG CO", "MACON"),               # different company, same first word -> not suggested
        ("7200", "OTHER PARENT", "MACON"),
    ]
    loads = []
    for i, (cid, ago) in enumerate([("7100", 30), ("7101", 4), ("7103", 50), ("7200", 1)]):
        loads.append({"data": {"id": str(900 + i), "customer_id": cid, "delivery_date": d(ago), "pickup_date": d(ago)}})
    return {
        "/records/customers": [{"data": {"id": c, "name": n, "sales_rep": "MT", "city": city, "state": "GA"}} for c, n, city in cust],
        "/records/salesreps": [{"data": {"salesrep_id": "MT", "salesrep_name": "MITCHELL TUCKER"}}],
        "/records/loads": loads,
        "/service-notes": [{"customer_id": "7102", "next_touch_date": d(100), "last_touched": d(60), "next_action": "", "notes": "x"}],
        "/parent-links": [
            {"customer_id": "7101", "parent_id": "7100", "location_label": "Leesburg", "source": "manual"},
            {"customer_id": "7102", "parent_id": "7100", "location_label": "Byron", "source": "manual"},
        ],
    }


@unittest.skipUnless(sync_playwright and CHROME, "needs Playwright and Chrome")
class ParentLocationsPageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fix = fixtures()
        cls.posts = []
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
                body = json.loads(req.post_data or "{}")
                cls.posts.append((path, body))
                if path == "/parent-links":
                    out = dict(body, source="manual")
                elif path.endswith("/promote"):
                    out = {"status": "ok", "parent_id": path.split("/")[-2], "locations": []}
                else:
                    out = {"status": "ok"}
                return route.fulfill(status=200, content_type="application/json", body=json.dumps(out))
            return route.fulfill(status=200, content_type="application/json", body=json.dumps(cls.fix.get(path, [])))

        cls.page = cls.browser.new_page(viewport={"width": 1400, "height": 1000})
        cls.errors = []
        cls.page.on("pageerror", lambda e: cls.errors.append(str(e)))
        cls.page.add_init_script("localStorage.setItem('crmWhoami', 'MITCHELL TUCKER')")
        cls.page.route(BASE + "/**", handle)
        cls.page.goto(BASE + "/crm")
        cls.page.fill("#user-in", "u")
        cls.page.fill("#pass-in", "p")
        cls.page.click(".go-btn")
        cls.page.wait_for_selector(".day-stat", timeout=30000)
        cls.page.evaluate("() => switchTab('service')")
        cls.page.evaluate("() => { document.getElementById('service-whoami-select').value = 'MITCHELL TUCKER'; setAllParentsCollapsed(false); }")

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def row(self, cid):
        return self.page.inner_text(f"#service-body tr[data-service-cid='{cid}']")

    def test_1_grouped_rows(self):
        p = self.page
        self.assertIn("Leesburg, GA", self.row("7101"))
        self.assertNotIn("Leesburg, GA", p.inner_text(f"#service-body tr[data-service-cid='7101'] .id-line"))
        # expanded: parent shows its own days, no "best of" line; overdue dot because Byron is overdue
        self.assertNotIn("best of", self.row("7100"))
        self.assertEqual(p.locator("#service-body tr[data-service-cid='7100'] .pa-od-dot").count(), 1)
        self.assertTrue(p.is_visible("#pa-expall"))
        p.click("#pa-expall button:has-text('Collapse all')")
        r = self.row("7100")
        self.assertIn("best of 3 locations", r)
        self.assertIn("4\n", r)  # freshest days across the group (Leesburg, 4 days)
        self.assertFalse(p.is_visible("#service-body tr[data-service-cid='7101']"))
        p.click("#pa-expall button:has-text('Expand all')")
        self.assertTrue(p.is_visible("#service-body tr[data-service-cid='7101']"))
        for bad in ("OPS", "+ Ops"):
            self.assertNotIn(bad, p.inner_text("#service-body"))

    def test_2_possible_locations_card(self):
        p = self.page
        p.evaluate("() => openCustomerDetail('7100')")
        card = p.inner_text("#pa-sugg")
        self.assertIn("ACME PIPE - AUBURN", card.upper())
        self.assertNotIn("ACME BAG", card.upper())
        self.assertNotIn("ACME PIPE SITE", card.upper())
        self.assertIn("Show 1 more with no loads", card)
        # Nothing is pre-ticked (Gene, 12/9 9:34 AM): tick it yourself.
        self.assertFalse(p.is_checked("#pa-sugg input[data-sugg='7103']"))
        self.assertIn("Link 0 selected", p.inner_text("#pa-sugg-go"))
        p.check("#pa-sugg input[data-sugg='7103']")
        self.assertIn("Link 1 selected", p.inner_text("#pa-sugg-go"))
        before = len(self.posts)
        p.click("#pa-sugg-go")
        p.wait_for_timeout(300)
        new = self.posts[before:]
        self.assertEqual([(x[0], x[1]["customer_id"], x[1]["parent_id"], x[1]["location_label"]) for x in new],
                         [("/parent-links", "7103", "7100", "Auburn")])
        self.assertEqual(new[0][1]["linked_by"], "MITCHELL TUCKER")
        self.assertEqual(p.evaluate("() => parentOf('7103')"), "7100")

    def test_3_row_menu_move_and_promote(self):
        p = self.page
        p.evaluate("() => openCustomerDetail('7100')")
        menu = p.evaluate(
            "() => [...document.querySelectorAll('#pa-section .act-menu')][0].innerText")
        for label in ("Move to another parent", "Make this its own parent", "Unlink"):
            self.assertIn(label, menu)
        p.evaluate("() => openLinkDialog('7102', 'move')")
        self.assertEqual(p.inner_text("#link-parent-title"), "Move to another parent")
        p.fill("#link-search", "other")
        p.click(".pa-result")
        before = len(self.posts)
        p.click("#link-ok")
        p.wait_for_timeout(300)
        self.assertEqual(self.posts[before][0], "/parent-links/7102/move")
        self.assertEqual(self.posts[before][1]["parent_id"], "7200")
        p.evaluate("() => { promoteLocation('7101'); }")
        p.click("#confirm-ok")
        p.wait_for_timeout(300)
        self.assertEqual(self.posts[-1][0], "/parent-links/7101/promote")
        self.assertEqual(p.evaluate("() => isParentAccount('7101') && parentOf('7100')"), "7101")

    def test_4_no_script_errors(self):
        self.assertEqual(self.errors, [])


if __name__ == "__main__":
    unittest.main()
