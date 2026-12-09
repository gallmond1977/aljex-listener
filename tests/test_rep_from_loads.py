"""'Rep in Aljex (from loads)': the CRM reads the Sales Rep / Service Rep (srv_rep) off
current loads, maps the Aljex codes to people, and only SUGGESTS them with an Assign
button. Nothing is saved unless a person clicks Assign and confirms.

Opens index.html in headless Chrome with the server's answers stubbed out, so it needs
Playwright and Chrome. It is skipped when either is missing.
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
        ("9001", "ONE REP CO", ""),         # loads say MSTR5 -> Melissa
        ("9002", "ACCOUNTING ONLY CO", ""),  # loads only MSTR7 (Jessica) -> never suggested
        ("9003", "TWO REPS CO", ""),        # MSTR8 x3, MSTR4 x1 -> both, Mitch first
        ("9004", "ADAM TAGGED CO", ""),     # sales rep ADD (Adam) is ignored, service MSTR8 -> Mitch
        ("9005", "OLD LOADS CO", ""),       # only loads from 100 days ago -> nothing
        ("9006", "HAS A REP CO", "MT"),     # already has a sales rep in Aljex -> no hint
        ("9007", "MOVING LOAD CO", ""),     # old date but still OPEN -> counts
        ("9008", "ACCOUNTING AND BUD CO", ""),  # MSTR7 + MSTR9 -> Bud only
        ("9009", "SALES VS SERVICE CO", ""),  # load Sales Rep DGW, Service Rep MSTR9 -> both
        ("9010", "GOFORWARD CO", ""),       # MV is a hidden/odd code -> nothing
        ("9011", "SAVE TEST CO", ""),       # the one the Assign-click test uses
        ("9012", "OPS REP CO", ""),         # no sales rep, but on Melissa's ops list -> no suggestion
    ]
    loads = []
    n = [100]

    def load(cid, ago, sales="", srv="", status="RELEASED"):
        n[0] += 1
        loads.append({"data": {"id": str(n[0]), "customer_id": cid, "pickup_date": d(ago), "delivery_date": d(ago),
                               "status": status, "sales_rep": sales, "srv_rep": srv}})

    load("9001", 3, srv="MSTR5"); load("9001", 10, srv="MSTR5")
    load("9002", 3, srv="MSTR7")
    for _ in range(3): load("9003", 4, srv="MSTR8")
    load("9003", 5, srv="MSTR4")
    load("9004", 2, sales="ADD", srv="MSTR8")
    load("9005", 100, srv="MSTR5")
    load("9006", 2, srv="MSTR5")
    load("9007", 90, srv="MSTR6", status="OPEN")
    load("9008", 2, sales="MSTR7", srv="MSTR9")
    load("9009", 2, sales="DGW", srv="MSTR9")
    load("9010", 2, sales="MV")
    load("9011", 2, srv="MSTR5")
    load("9012", 2, srv="MSTR5")
    load("9012", 3, srv="MSTR6")
    return {
        "/records/customers": [{"data": {"id": c, "name": nm, "sales_rep": rep, "city": "MACON", "state": "GA"}} for c, nm, rep in cust],
        "/records/salesreps": [
            {"data": {"id": "mstr6", "salesrep_id": "DGW", "salesrep_name": "DANIEL G WEATHERS"}},
            {"data": {"id": "mstr8", "salesrep_id": "MT", "salesrep_name": "MITCHELL TUCKER"}},
            {"data": {"id": "ADD", "salesrep_id": "ADD", "salesrep_name": "ADAM D DOUGLAS"}},
            {"data": {"id": "MV", "salesrep_id": "MV", "salesrep_name": "GOFORWARD FREIGHT & HAULI"}},
        ],
        "/records/loads": loads,
        "/customer-assignments": [],
        "/service-assignments": [{"customer_id": "9012", "service_rep": "MELISSA HERFENDAL"}],
    }


@unittest.skipUnless(sync_playwright and CHROME, "needs Playwright and Chrome")
class RepFromLoadsTest(unittest.TestCase):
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
                cls.posts.append((path, req.post_data))
                return route.fulfill(status=200, content_type="application/json", body="{}")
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
        cls.page.evaluate("() => switchTab('unassigned')")

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def names(self, cid):
        return self.page.evaluate("(c) => repsFromLoadsFor(c).map(x => x.name + ':' + x.n)", cid)

    def test_code_map(self):
        got = self.page.evaluate("""() => ['MSTR4','MSTR5','MSTR6','MSTR7','MSTR8','MSTR9','mstr9','ADD','MV','','XYZ'].map(personForAljexCode)""")
        self.assertEqual(got, ["CODY DAVLIN", "MELISSA HERFENDAL", "DANIEL G WEATHERS", "", "MITCHELL TUCKER", "BUD MEALOR", "BUD MEALOR", "", "", "", ""])

    def test_suggestions(self):
        self.assertEqual(self.names("9001"), ["MELISSA HERFENDAL:2"])
        self.assertEqual(self.names("9002"), [])                      # Jessica is never suggested
        self.assertEqual(self.names("9003"), ["MITCHELL TUCKER:3", "CODY DAVLIN:1"])
        self.assertEqual(self.names("9004"), ["MITCHELL TUCKER:1"])    # Adam's tag ignored
        self.assertEqual(self.names("9005"), [])                      # old loads don't count
        self.assertEqual(self.names("9007"), ["DANIEL G WEATHERS:1"])  # still OPEN counts
        self.assertEqual(self.names("9008"), ["BUD MEALOR:1"])
        self.assertEqual(self.names("9009"), ["BUD MEALOR:1", "DANIEL G WEATHERS:1"])
        self.assertEqual(self.names("9010"), [])

    def test_unassigned_tab_shows_line_with_assign_buttons_and_never_jessica(self):
        p = self.page
        row1 = p.locator("#unassigned-body tr", has_text="ONE REP CO").first.inner_text()
        self.assertIn("Rep in Aljex (from loads): Melissa Herfendal", row1)
        self.assertEqual(p.locator("#unassigned-body .rep-from-loads[data-rfl='9001'] button").count(), 1)
        row3 = p.locator("#unassigned-body .rep-from-loads[data-rfl='9003']").inner_text()
        self.assertIn("Mitchell Tucker (3 loads)", row3)
        self.assertIn("Cody Davlin (1 load)", row3)
        self.assertEqual(p.locator("#unassigned-body .rep-from-loads[data-rfl='9003'] button").count(), 2)
        self.assertEqual(p.locator("#unassigned-body .rep-from-loads[data-rfl='9002']").count(), 0)
        self.assertEqual(p.locator("#unassigned-body .rep-from-loads[data-rfl='9005']").count(), 0)
        self.assertNotIn("Jessica", p.inner_text("#tab-panel-unassigned"))

    def test_customer_with_sales_rep_has_no_hint(self):
        p = self.page
        p.evaluate("() => openCustomerDetail('9006')")
        self.assertNotIn("Rep in Aljex (from loads)", p.inner_text("#customer-page"))
        p.evaluate("() => openCustomerDetail('9001')")
        self.assertIn("Rep in Aljex (from loads): Melissa Herfendal", p.inner_text("#customer-page"))
        p.evaluate("() => switchTab('unassigned')")

    def test_no_suggestion_when_customer_already_has_a_rep(self):
        p = self.page
        # ops/service rep in the CRM -> hidden, even though the loads name two people
        self.assertEqual(self.names("9012"), ["DANIEL G WEATHERS:1", "MELISSA HERFENDAL:1"])
        self.assertTrue(p.evaluate("() => crmHasRep('9012')"))
        self.assertEqual(p.locator("#unassigned-body .rep-from-loads[data-rfl='9012']").count(), 0)
        p.evaluate("() => openCustomerDetail('9012')")
        self.assertNotIn("Rep in Aljex (from loads)", p.inner_text("#customer-page"))
        # sales rep in the CRM -> hidden too
        self.assertTrue(p.evaluate("() => crmHasRep('9006')"))
        # nobody in the CRM -> suggestion still shown
        self.assertFalse(p.evaluate("() => crmHasRep('9003')"))
        self.assertEqual(p.locator("#unassigned-body .rep-from-loads[data-rfl='9003']").count(), 1)
        p.evaluate("() => switchTab('unassigned')")

    def test_nothing_saved_until_a_person_clicks_and_confirms(self):
        p = self.page
        self.assertEqual([x for x in self.posts if "/customer-assignments/" in x[0]], [])  # nothing auto-assigned on load
        p.locator("#unassigned-body .rep-from-loads[data-rfl='9011'] button").click()
        p.wait_for_selector("#confirm-modal.open")
        self.assertIn("Assign SAVE TEST CO to Melissa Herfendal", p.inner_text("#confirm-body"))
        p.click("#confirm-cancel")                                                         # cancel -> still nothing saved
        self.assertEqual([x for x in self.posts if "/customer-assignments/" in x[0]], [])
        p.locator("#unassigned-body .rep-from-loads[data-rfl='9011'] button").click()
        p.wait_for_selector("#confirm-modal.open")
        p.click("#confirm-ok")
        p.wait_for_function("() => !!customerAssignments['9011']")
        posts = [x for x in self.posts if "/customer-assignments/" in x[0]]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][0], "/customer-assignments/9011")
        self.assertEqual(json.loads(posts[0][1])["assigned_rep"], "MELISSA HERFENDAL")
        self.assertEqual(p.locator("#unassigned-body .rep-from-loads[data-rfl='9011']").count(), 0)

    def test_no_script_errors(self):
        self.assertEqual(self.errors, [])


if __name__ == "__main__":
    unittest.main()
