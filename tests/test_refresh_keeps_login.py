"""Refresh keeps the login (Gene, 12/10 12:30 PM: "When I click refresh, it logs me out").

The saved login lives in this browser (localStorage, 12 h). The bug: after a
reload the login form was on screen for the seconds the data takes to load,
and if the server was redeploying (non-401 error) the login form stayed up.
Now a saved login hides the login form before the page is drawn, shows
"Signing you back in", and retries by itself on non-401 failures. A real 401
still shows the login form."""
import json
import os
import shutil
import time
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

FIX = {
    "/records/customers": [{"data": {"id": "9000", "name": "TEST CO", "sales_rep": "MT", "city": "GREER", "state": "SC"}}],
    "/records/salesreps": [{"data": {"salesrep_id": "MT", "salesrep_name": "MITCHELL TUCKER"}}],
    "/records/loads": [],
}


@unittest.skipUnless(sync_playwright and CHROME, "needs Playwright and Chrome")
class RefreshKeepsLoginTest(unittest.TestCase):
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

    def make_page(self, mobile=False):
        kw = {"viewport": {"width": 390, "height": 844}, "user_agent": IPHONE_UA, "is_mobile": True, "has_touch": True} if mobile \
            else {"viewport": {"width": 1400, "height": 1000}}
        ctx = self.browser.new_context(**kw)
        state = {"mode": "ok", "delay": 0}
        html = self.html

        def handle(route):
            req = route.request
            path = req.url[len(BASE):].split("?")[0]
            if path == "/crm":
                return route.fulfill(status=200, content_type="text/html", body=html)
            if req.method not in ("GET", "HEAD"):
                return route.fulfill(status=405, content_type="application/json", body="{}")
            if state["delay"]:
                time.sleep(state["delay"])
            if state["mode"] == "down":
                return route.fulfill(status=503, content_type="text/html", body="restarting")
            if state["mode"] == "401":
                return route.fulfill(status=401, content_type="text/plain", body="Login required.")
            return route.fulfill(status=200, content_type="application/json", body=json.dumps(FIX.get(path, [])),
                                 headers={"Access-Control-Allow-Origin": "*"})

        page = ctx.new_page()
        page.route(BASE + "/**", handle)
        return ctx, page, state

    @staticmethod
    def vis(page, sel):
        return page.evaluate(f"() => {{ const e=document.querySelector('{sel}'); return !!e && getComputedStyle(e).display !== 'none'; }}")

    def login(self, page):
        page.goto(BASE + "/crm")
        page.fill("#user-in", "u")
        page.fill("#pass-in", "p")
        page.click(".go-btn")
        page.wait_for_selector("#app-view", state="visible", timeout=30000)

    def watch_reload(self, page, seconds=3.0):
        """Reload and record whether the login form was ever visible."""
        seen_gate = False
        page.reload(wait_until="commit")
        end = time.time() + seconds
        while time.time() < end:
            try:
                if self.vis(page, "#gate"):
                    seen_gate = True
            except Exception:
                pass
            time.sleep(0.1)
        return seen_gate

    def test_reload_never_shows_login_form_desktop_and_phone(self):
        for mobile in (False, True):
            ctx, page, state = self.make_page(mobile)
            self.login(page)
            state["delay"] = 1.5  # slow data load, like the live CRM
            for _ in range(2):
                seen_gate = self.watch_reload(page, 4.0)
                self.assertFalse(seen_gate, f"login form flashed on reload (mobile={mobile})")
                page.wait_for_selector("#app-view", state="visible", timeout=30000)
            # in-app Refresh button
            page.click("#global-refresh")
            page.wait_for_timeout(2500)
            self.assertFalse(self.vis(page, "#gate"))
            self.assertTrue(self.vis(page, "#app-view"))
            ctx.close()

    def test_server_redeploying_keeps_saved_login_and_retries(self):
        ctx, page, state = self.make_page(mobile=True)
        self.login(page)
        state["mode"] = "down"
        page.reload(wait_until="commit")
        page.wait_for_timeout(2500)
        self.assertFalse(self.vis(page, "#gate"))
        self.assertTrue(self.vis(page, "#restore-status"))
        self.assertTrue(page.evaluate("() => !!localStorage.getItem('crmAuth')"))
        state["mode"] = "ok"
        page.wait_for_selector("#app-view", state="visible", timeout=30000)
        self.assertFalse(self.vis(page, "#gate"))
        ctx.close()

    def test_real_401_shows_login_and_forgets_saved_login(self):
        ctx, page, state = self.make_page()
        self.login(page)
        state["mode"] = "401"
        page.reload(wait_until="commit")
        page.wait_for_timeout(2000)
        self.assertTrue(self.vis(page, "#gate"))
        self.assertFalse(page.evaluate("() => !!localStorage.getItem('crmAuth')"))
        ctx.close()

    def test_no_saved_login_shows_login_form(self):
        ctx, page, state = self.make_page()
        page.goto(BASE + "/crm")
        page.wait_for_timeout(800)
        self.assertTrue(self.vis(page, "#gate"))
        self.assertFalse(self.vis(page, "#restore-status"))
        ctx.close()


if __name__ == "__main__":
    unittest.main()
