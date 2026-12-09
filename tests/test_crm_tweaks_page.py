"""CRM tweaks (the page): next-call rule, log-call form, Back shipping, scorecard.

Opens index.html in headless Chrome with the server's answers stubbed out, so it
needs Playwright and Chrome. It is skipped when either is missing.
"""

import json
import os
import shutil
import sys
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
        ("7001", "PUSHED PAST", "MT"),   # loads every ~10 days, last one 25 days ago, old next-call date
        ("7002", "LOAD THIS WEEK", "MT"),  # load 3 days ago, old next-call date -> still handled
        ("7003", "WELCOME BACK", "MT"),  # loads 80 days ago and 2 days ago
        ("7004", "STEADY", "MT"),        # loads 20 and 2 days ago
        ("7005", "RARE ONE", "MT"),      # on Rarely Ships since 5 days ago, loaded 2 days ago
        ("7006", "SHIPPED TODAY", "MT"),  # steady customer with a load today
        ("7010", "RIVER CITY DOOR", "MV"),   # its Aljex rep code MV is named "GOFORWARD FREIGHT & HAULI"
    ]
    loads = []
    n = [1]

    def load(cid, ago):
        n[0] += 1
        loads.append({"data": {"id": str(n[0]), "customer_id": cid, "delivery_date": d(ago), "pickup_date": d(ago)}})

    for ago in (75, 65, 55, 45, 35, 25):
        load("7001", ago)
    load("7002", 3)
    load("7003", 80); load("7003", 2)
    load("7004", 20); load("7004", 2)
    load("7005", 40); load("7005", 2)
    load("7006", 7); load("7006", 0)
    now = datetime.now(timezone.utc)
    return {
        "/records/customers": [{"data": {"id": c, "name": nm, "sales_rep": rep, "city": "MACON", "state": "GA"}} for c, nm, rep in customers],
        "/records/salesreps": [
            {"data": {"salesrep_id": "MT", "salesrep_name": "MITCHELL TUCKER"}},
            {"data": {"salesrep_id": "MV", "salesrep_name": "GOFORWARD FREIGHT & HAULI"}},
        ],
        "/records/loads": loads,
        "/service-notes": [
            {"customer_id": "7001", "next_touch_date": d(100), "last_touched": d(60), "next_action": "", "notes": "x"},
            {"customer_id": "7002", "next_touch_date": d(100), "last_touched": d(60), "next_action": "", "notes": "x"},
        ],
        "/note-history": [
            {"id": 1, "customer_id": "7001", "created_by": "MITCHELL TUCKER", "created_at": now.isoformat(), "note": "Talked"},
            {"id": 2, "customer_id": "7001", "created_by": "MITCHELL TUCKER", "created_at": now.isoformat(), "note": "Left VM"},
            {"id": 3, "customer_id": "7001", "created_by": "SOMEONE ELSE", "created_at": now.isoformat(), "note": "Talked"},
            {"id": 4, "customer_id": "7001", "created_by": "MITCHELL TUCKER", "created_at": (now - timedelta(days=30)).isoformat(), "note": "old"},
        ],
        "/rarely-ships": [{"customer_id": "7005", "moved_by": "MITCHELL TUCKER", "moved_at": (now - timedelta(days=5)).isoformat(), "note": "", "mover_confirmed": 1}],
        "/dead-customers": [
            {"customer_id": "7009", "moved_by": "BUD MEALOR", "moved_at": now.isoformat(), "reason": "", "mover_confirmed": 0},
            {"customer_id": "7008", "moved_by": "CODY DAVLIN", "moved_at": now.isoformat(), "reason": "", "mover_confirmed": 1},
            {"customer_id": "7007", "moved_by": "BUD MEALOR", "moved_at": now.isoformat(), "reason": "", "mover_confirmed": 1},
        ],
    }


@unittest.skipUnless(sync_playwright and CHROME, "needs Playwright and Chrome")
class PageFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fix = build_fixtures()
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(executable_path=CHROME, headless=True, args=["--no-sandbox"])
        cls.posts = []
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            html = f.read()

        def handle(route):
            req = route.request
            path = req.url[len(BASE):].split("?")[0]
            if path == "/crm":
                return route.fulfill(status=200, content_type="text/html", body=html)
            if req.method == "POST":
                cls.posts.append((path, req.post_data))
                if path.startswith("/note-history/"):
                    sent = json.loads(req.post_data or "{}")
                    body = {"id": 99, "customer_id": path.split("/")[-1], "created_by": "x",
                            "created_at": datetime.now(timezone.utc).isoformat(), "note": sent.get("note", "x")}
                else:
                    body = {"status": "ok"}
                return route.fulfill(status=200, content_type="application/json", body=json.dumps(body))
            data = cls.fix.get(path, [])
            return route.fulfill(status=200, content_type="application/json", body=json.dumps(data),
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

    def ev(self, js):
        return self.page.evaluate(js)


@unittest.skipUnless(sync_playwright and CHROME, "needs Playwright and Chrome")
class PageTest(PageFixture):
    def test_no_script_errors(self):
        self.assertEqual(self.errors, [])

    def test_pushed_next_call_counts_as_overdue_once_it_passes(self):
        # Last load 25 days ago, usual gap 10 days, so the call moved to 15 days ago: a late
        # scheduled call is an "Overdue next call", not "Calls due" (Gene, 12/9 10:03 AM).
        self.assertIsNone(self.ev("() => loadHandledNextCall('7001', workingNoteFor('7001').next_touch_date)"))
        self.assertEqual(self.ev("() => effectiveDueDate('7001', workingNoteFor('7001').next_touch_date)"), d(15))
        self.page.evaluate("() => openDayView('due')")
        body = self.page.inner_text("#day-body")
        self.assertIn("Calls Due (0)", body)
        due_section = body.split("Logged Today")[0]
        self.assertNotIn("Pushed Past", due_section)
        self.page.evaluate("() => openDayView('overdue')")
        text = self.page.inner_text("#day-body").split("Logged Today")[0]
        self.assertIn("Overdue Next Calls (1)", text)
        self.assertIn("Pushed Past", text)
        self.assertIn("15 days late", text)
        tiles = self.ev("() => [...document.querySelectorAll('.day-stat')].slice(0, 2).map(e => e.innerText.replace(/\\n/, ' '))")
        self.assertTrue(tiles[0].endswith("Calls due"), tiles)
        self.assertTrue(tiles[1].endswith("Overdue next calls"), tiles)
        # the two lists never share a customer
        overlap = self.ev('''() => {
          const rows = dayRows(document.getElementById('day-person-select').value);
          const today = todayISO();
          const due = rows.filter(r => r.note.next_touch_date && effectiveDueDate(r.cid, r.note.next_touch_date) === today && !loadHandledNextCall(r.cid, r.note.next_touch_date));
          return rows.filter(r => isOverdueFollowup(r.note.next_touch_date, r.cid, r.note.last_touched)).filter(r => due.some(x => x.cid === r.cid)).length;
        }''')
        self.assertEqual(overlap, 0)

    def test_a_load_this_week_still_holds_the_call_off(self):
        self.assertIsNotNone(self.ev("() => loadHandledNextCall('7002', workingNoteFor('7002').next_touch_date)"))
        self.page.evaluate("() => openDayView('due')")
        self.assertNotIn("Load This Week", self.page.inner_text("#day-body"))

    def test_a_pushed_date_still_in_the_future_stays_handled(self):
        # Load 5 days ago with next call planned 20 days ago: pushed to 5 days ago + 30 days.
        self.page.evaluate(f"() => {{ loadsByCustomer['7777'] = '{d(5)}'; loadDatesByCustomer['7777'] = new Set(['{d(5)}']); }}")
        self.assertIsNotNone(self.ev(f"() => loadHandledNextCall('7777', '{d(20)}')"))

    def test_back_shipping_box_and_list(self):
        stats = self.ev("() => [...document.querySelectorAll('.day-stat')].map(e => e.innerText.replace(/\\n/, '|'))")
        self.assertEqual(len(stats), 8)  # separate No loads 15-29, 30-44, 45-59, 60+ boxes
        self.assertEqual(stats[-1], "2|Returning customers")
        self.page.evaluate("() => openDayView('back')")
        text = self.page.inner_text("#day-body")
        self.assertIn("Welcome Back", text)
        self.assertIn("Was quiet 78 days (No Loads 60+)", text)
        self.assertIn("Rare One", text)
        self.assertNotIn("Steady", text)
        self.assertNotIn("Pushed Past", text)

    def test_back_shipping_falls_off_after_seven_days(self):
        self.page.evaluate(f"() => {{ loadDatesByCustomer['7003'] = new Set(['{d(80)}', '{d(9)}']); }}")
        self.assertIsNone(self.ev("() => backShippingInfo('7003')"))
        self.page.evaluate(f"() => {{ loadDatesByCustomer['7003'] = new Set(['{d(80)}', '{d(2)}']); }}")
        self.assertIsNotNone(self.ev("() => backShippingInfo('7003')"))

    def test_rarely_ships_customer_only_counts_for_loads_after_it_was_moved(self):
        self.page.evaluate(f"() => {{ loadDatesByCustomer['7005'] = new Set(['{d(40)}', '{d(6)}']); }}")
        self.assertIsNone(self.ev("() => backShippingInfo('7005')"))
        self.page.evaluate(f"() => {{ loadDatesByCustomer['7005'] = new Set(['{d(40)}', '{d(2)}']); }}")
        self.assertEqual(self.ev("() => backShippingInfo('7005').bucket"), "Rarely Ships")

    def test_log_call_needs_a_date_and_quick_buttons_fill_it(self):
        self.page.evaluate("() => openLogCall('7004')")
        self.assertEqual([b.strip() for b in self.page.eval_on_selector_all("#log-call-when .quick-btn", "e => e.map(x => x.innerText)")],
                         ["1 week", "2 weeks", "30 days"])
        self.assertEqual(self.page.input_value("#log-call-date"), "")
        before = len(self.posts)
        self.page.click("#log-call-save")
        self.assertIn("without one", self.page.inner_text("#log-call-error"))
        self.assertEqual(len(self.posts), before)  # nothing was saved
        for days, label in ((7, "1 week"), (14, "2 weeks"), (30, "30 days")):
            self.page.click(f"#log-call-when .quick-btn:has-text('{label}')")
            expected = (date.today() + timedelta(days=days)).isoformat()
            self.assertEqual(self.page.input_value("#log-call-date"), expected)
        self.page.fill("#log-call-date", d(1))
        self.page.click("#log-call-save")
        self.assertIn("past", self.page.inner_text("#log-call-error"))
        self.page.click("#log-call-when .quick-btn:has-text('2 weeks')")
        self.page.click("#log-call-save")
        self.page.wait_for_timeout(500)
        saved = [p for p in self.posts if p[0] == "/service-notes/7004"]
        self.assertTrue(saved)
        self.assertEqual(json.loads(saved[-1][1])["next_touch_date"], (date.today() + timedelta(days=14)).isoformat())

    def test_scorecard_row_per_rep_for_this_week(self):
        self.page.evaluate("() => switchTab('scorecard')")
        rows = self.ev("() => scorecardData()")
        mt = [r for r in rows if r["person"] == "MITCHELL TUCKER"][0]
        self.assertEqual(mt["calls"], 2)          # two this week; the 30-day-old one and the other rep's don't count
        monday = date.today() - timedelta(days=date.today().weekday())
        last_load_ago = {"7001": 25, "7002": 3, "7003": 2, "7004": 2, "7006": 0}   # 7005 is on Rarely Ships: left out
        expected = sum(1 for ago in last_load_ago.values() if date.today() - timedelta(days=ago) >= monday)
        self.assertEqual(mt["shipped"], expected)
        self.assertGreaterEqual(mt["shipped"], 1)
        self.assertEqual(mt["back"], 2)
        text = self.page.inner_text("#score-body")
        self.assertIn("Mitchell Tucker", text)
        self.assertIn("Team total", text)

    def test_move_needs_a_real_name_and_sends_it(self):
        # Whole team picked and nobody chosen yet: the form must ask, not guess "Bud Mealor".
        self.page.evaluate("() => { sessionStorage.removeItem('crmWhoami'); localStorage.removeItem('crmWhoami'); }")
        self.page.select_option("#day-person-select", "__team__")
        self.page.evaluate("() => openMoveToDead('7004')")
        self.assertEqual(self.page.input_value("#dead-mover"), "")
        before = len(self.posts)
        self.page.click("#dead-modal-ok")
        self.assertIn("Pick your name", self.page.inner_text("#dead-modal-error"))
        self.assertEqual(len(self.posts), before)
        self.page.select_option("#dead-mover", "MITCHELL TUCKER")
        self.page.click("#dead-modal-ok")
        self.page.wait_for_timeout(500)
        sent = json.loads([p for p in self.posts if p[0] == "/dead-customers/7004"][-1][1])
        self.assertEqual(sent["moved_by"], "MITCHELL TUCKER")
        self.assertIs(sent["mover_confirmed"], True)
        self.page.evaluate("() => { delete deadCustomers['7004']; }")
        self.page.select_option("#day-person-select", "MITCHELL TUCKER")

    def test_moved_by_shows_unknown_for_old_rows_without_a_real_mover(self):
        self.page.evaluate("() => switchTab('dead')")
        out = self.ev("""() => ({
            old: moverLabel({moved_by: 'BUD MEALOR', mover_confirmed: 0}),
            blank: moverLabel({moved_by: '', mover_confirmed: 0}),
            other: moverLabel({moved_by: 'CODY DAVLIN', mover_confirmed: 0}),
            realBud: moverLabel({moved_by: 'BUD MEALOR', mover_confirmed: 1}),
            real: moverLabel({moved_by: 'CODY DAVLIN', mover_confirmed: 1}),
        })""")
        self.assertEqual(out, {"old": "Unknown", "blank": "Unknown", "other": "Cody Davlin", "realBud": "Bud Mealor", "real": "Cody Davlin"})


    def test_duplicates_feature_is_gone(self):
        self.assertEqual(self.ev("() => document.querySelectorAll('#tab-btn-duplicates, #tab-panel-duplicates, .dup-banner').length"), 0)
        self.assertEqual(self.ev("() => TAB_IDS.includes('duplicates')"), False)

    def test_goforward_is_hidden_from_rep_lists_but_customer_keeps_its_rep(self):
        out = self.ev("""() => {
            const opts = id => [...(document.getElementById(id) || { options: [] }).options].map(o => o.value.toUpperCase());
            return {
                people: getPersonNames().map(n => n.toUpperCase()),
                day: opts('day-person-select'), whoami: opts('whoami-select'), service: opts('service-whoami-select'),
                logWho: opts('log-call-who'), deadMover: opts('dead-mover'), rareMover: opts('rare-mover'),
                scorecard: scorecardData().map(r => r.person.toUpperCase()),
                excluded: isExcludedRep('GOFORWARD FREIGHT & HAULI'),
                storedRep: effectiveRep(customers.find(c => c.id === '7010')),
            };
        }""")
        for key in ("people", "day", "whoami", "service", "logWho", "deadMover", "rareMover", "scorecard"):
            self.assertFalse(any("GOFORWARD" in v for v in out[key]), key)
        self.assertTrue(out["excluded"])
        self.assertEqual(out["storedRep"], "MV")   # nothing on the customer was changed


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(sync_playwright and CHROME, "needs Playwright and Chrome")
class FollowupNotesColumnsTest(PageFixture):
    """My Customers: the Next follow-up, Commission and Notes cells."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.page.evaluate("() => switchTab('service')")
        cls.page.select_option("#service-whoami-select", "MITCHELL TUCKER")
        cls.page.wait_for_timeout(300)

    def test_no_script_errors(self):
        self.assertEqual(self.errors, [])

    def row(self, cid):
        return f'tr[data-service-cid="{cid}"]'

    def test_one_follow_up_column_and_no_old_columns(self):
        heads = [h.strip().lower() for h in self.ev("() => [...document.querySelectorAll('.my-customers-table thead th')].map(t => t.innerText)")]
        self.assertIn("next follow-up", heads)
        self.assertNotIn("next call", heads)
        self.assertNotIn("next action", heads)
        self.assertEqual(len(heads), 7)

    def test_late_call_shows_weekday_date_and_days_late(self):
        sel = self.row("7001")
        self.assertEqual(self.page.inner_text(sel + " .fu-sub"), "15 days late")
        shown = self.page.inner_text(sel + " .fu-d")
        self.assertRegex(shown, r"^[A-Z][a-z]{2} \d{1,2}/\d{1,2}(/\d{2})?$")
        self.assertIn("over", self.ev(f"() => document.querySelector('{sel} .fu-d').className"))

    def test_a_load_that_counts_as_a_touch_is_not_shown_late(self):
        sel = self.row("7002")
        self.assertEqual(self.ev(f"() => document.querySelectorAll('{sel} .fu-sub').length"), 0)
        self.assertNotIn("over", self.ev(f"() => document.querySelector('{sel} .fu-d').className"))

    def test_empty_date_and_action_prompts(self):
        sel = self.row("7003")
        self.assertEqual(self.page.inner_text(sel + " .fu-d"), "No next call")
        self.assertEqual(self.page.inner_text(sel + " .act-chip"), "+ Set action")

    def test_picking_an_action_saves_to_the_same_field(self):
        sel = self.row("7003")
        before = len(self.posts)
        self.page.click(sel + " .act-chip")
        self.page.click('#action-pick [data-pick="Email"]')
        self.page.wait_for_timeout(700)
        sent = [(p, json.loads(b)) for p, b in self.posts[before:] if p == "/service-notes/7003"]
        self.assertTrue(sent)
        self.assertEqual(sent[-1][1]["next_action"], "Email")
        self.assertIn("next_touch_date", sent[-1][1])
        self.assertEqual(self.page.inner_text(sel + " .act-chip"), "Email")

    def test_typing_your_own_action(self):
        sel = self.row("7004")
        before = len(self.posts)
        self.page.click(sel + " .act-chip")
        self.page.fill("#action-pick input", "Send rate sheet")
        self.page.press("#action-pick input", "Enter")
        self.page.wait_for_timeout(700)
        sent = [json.loads(b) for p, b in self.posts[before:] if p == "/service-notes/7004"]
        self.assertEqual(sent[-1]["next_action"], "Send rate sheet")
        self.assertEqual(self.page.inner_text(sel + " .act-chip"), "Send rate sheet")

    def test_changing_the_date_saves_to_the_same_field(self):
        sel = self.row("7004")
        target = (date.today() + timedelta(days=6)).isoformat()
        before = len(self.posts)
        self.page.click(sel + " .fu-d")
        self.page.fill(sel + " .fu-date-in", target)
        self.page.dispatch_event(sel + " .fu-date-in", "change")
        self.page.wait_for_timeout(700)
        sent = [json.loads(b) for p, b in self.posts[before:] if p == "/service-notes/7004"]
        self.assertEqual(sent[-1]["next_touch_date"], target)

    def test_notes_show_no_notes_yet_and_add_link(self):
        sel = self.row("7006")
        self.assertEqual(self.page.inner_text(sel + " .notes-none"), "No notes yet")
        self.assertEqual(self.page.inner_text(sel + " .notes-add"), "+ Add note")

    def test_zz_add_note_goes_to_call_history_and_is_not_a_call(self):
        sel = self.row("7006")
        before = len(self.posts)
        self.page.click(sel + " .notes-add")
        self.page.fill(sel + " .note-editor textarea", "Wants a quote on Atlanta")
        self.page.click(sel + " .note-save")
        self.page.wait_for_timeout(700)
        sent = [json.loads(b) for p, b in self.posts[before:] if p == "/note-history/7006"]
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0]["note"].endswith("Wants a quote on Atlanta"))
        self.assertTrue(sent[0]["created_by"])
        self.assertIn("Wants a quote on Atlanta", self.page.inner_text(sel + " .notes-txt"))
        # No dates were touched by adding a note.
        self.assertFalse([1 for p, b in self.posts[before:] if p == "/service-notes/7006"])
        # clean up so other tests see the original history
        self.page.evaluate("() => { noteHistoryByCustomer['7006'] = (noteHistoryByCustomer['7006'] || []).filter(n => n.id !== 99); }")

    def test_commission_date_is_short(self):
        self.assertEqual(self.ev("() => shortDateYY('2027-03-31')"), "3/31/27")
        self.assertIn("soon", self.ev(f"() => {{ const t = new Date(); t.setDate(t.getDate() + 10); return commissionCellHtml('x', 'x', localISO(t)); }}"))
        self.assertNotIn("soon", self.ev("() => commissionCellHtml('x', 'x', '2099-01-01')"))
