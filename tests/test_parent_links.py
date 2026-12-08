"""Parent accounts and locations (crm.py): manual link / unlink rules and the
repeatable conversion of old roll-ups (hidden_customers) into linked locations."""

import base64
import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_tmp = tempfile.mkdtemp()
os.environ.setdefault("DATABASE_PATH", os.path.join(_tmp, "t-parent.db"))
os.environ.setdefault("SYNC_USERNAME", "tester")
os.environ.setdefault("SYNC_PASSWORD", "tester-pass")

import app as app_module  # noqa: E402

AUTH = {"Authorization": "Basic " + base64.b64encode(b"tester:tester-pass").decode()}
DB = os.environ["DATABASE_PATH"]


def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


def add_customer(cid, name, city, state="GA"):
    conn = db()
    conn.execute(
        "INSERT OR REPLACE INTO aljex_records (table_name, record_id, action, data_json, received_at) VALUES ('customers', ?, 'upsert', ?, '2026-01-01T00:00:00+00:00')",
        (cid, json.dumps({"id": cid, "name": name, "city": city, "state": state})),
    )
    conn.commit()
    conn.close()


class ParentLinksTest(unittest.TestCase):
    def setUp(self):
        self.c = app_module.app.test_client()
        # make sure every table exists
        self.c.get("/customer-contacts", headers=AUTH)
        self.c.get("/hidden-customers", headers=AUTH)
        self.c.get("/parent-links", headers=AUTH)

    def links(self):
        return {r["customer_id"]: r for r in self.c.get("/parent-links", headers=AUTH).get_json()}

    def test_requires_auth(self):
        self.assertEqual(self.c.get("/parent-links").status_code, 401)
        self.assertEqual(self.c.post("/parent-links", json={}).status_code, 401)

    def test_manual_link_rules(self):
        c = self.c
        ok = c.post("/parent-links", headers=AUTH, json={"customer_id": "7101", "parent_id": "7100",
                                                         "location_label": "Atlanta", "linked_by": "Bud Mealor"})
        self.assertEqual(ok.status_code, 200, ok.get_json())
        row = self.links()["7101"]
        self.assertEqual((row["parent_id"], row["location_label"], row["linked_by"], row["source"]),
                         ("7100", "Atlanta", "Bud Mealor", "manual"))
        # own parent
        self.assertEqual(c.post("/parent-links", headers=AUTH, json={"customer_id": "7102", "parent_id": "7102"}).status_code, 400)
        # a location can't be a parent
        r = c.post("/parent-links", headers=AUTH, json={"customer_id": "7102", "parent_id": "7101"})
        self.assertEqual(r.status_code, 409)
        # one parent only
        self.assertEqual(c.post("/parent-links", headers=AUTH, json={"customer_id": "7101", "parent_id": "7200"}).status_code, 409)
        # a parent with locations can't become a location
        self.assertEqual(c.post("/parent-links", headers=AUTH, json={"customer_id": "7100", "parent_id": "7200"}).status_code, 409)
        # relinking to the same parent is fine (label update)
        self.assertEqual(c.post("/parent-links", headers=AUTH, json={"customer_id": "7101", "parent_id": "7100", "location_label": "ATL"}).status_code, 200)
        self.assertEqual(self.links()["7101"]["location_label"], "ATL")
        # unlink, then it can go elsewhere
        self.assertEqual(c.post("/parent-links/7101/unlink", headers=AUTH).status_code, 200)
        self.assertNotIn("7101", self.links())
        self.assertEqual(c.post("/parent-links", headers=AUTH, json={"customer_id": "7101", "parent_id": "7200"}).status_code, 200)
        c.post("/parent-links/7101/unlink", headers=AUTH)

    def test_link_never_touches_rep_assignment(self):
        c = self.c
        c.post("/service-assignments/7301", headers=AUTH, json={"service_rep": "CODY DAVLIN", "assigned_by": "Gene"})
        before = [a for a in c.get("/service-assignments", headers=AUTH).get_json() if a["customer_id"] == "7301"]
        c.post("/parent-links", headers=AUTH, json={"customer_id": "7301", "parent_id": "7300"})
        c.post("/parent-links/7301/unlink", headers=AUTH)
        after = [a for a in c.get("/service-assignments", headers=AUTH).get_json() if a["customer_id"] == "7301"]
        self.assertEqual(before, after)

    def test_migrate_rollups_repeatable(self):
        c = self.c
        add_customer("8100", "CINELEASE HEADQUARTERS", "LOS ANGELES", "CA")
        add_customer("8101", "CINELEASE - ATL", "FOREST PARK")
        add_customer("8102", "CINELEASE - CHARLOTTE", "CHARLOTTE", "NC")
        add_customer("8200", "RUGBY ABP", "CONCORD", "NC")
        add_customer("8201", "RUGBY - BIRMINGHAM", "CLANTON", "AL")
        add_customer("8202", "RUGBY - TAMPA", "TAMPA", "FL")
        for cid, rep in [("8100", "BUD MEALOR"), ("8101", "BUD MEALOR"), ("8102", "BUD MEALOR"), ("8201", "CODY DAVLIN")]:
            c.post(f"/service-assignments/{cid}", headers=AUTH, json={"service_rep": rep, "assigned_by": "Gene"})
        assign_before = sorted(json.dumps(a, sort_keys=True) for a in c.get("/service-assignments", headers=AUTH).get_json())

        # Branch contacts + branch touch, then roll the branches up with the real endpoint.
        c.post("/customer-contacts/8100", headers=AUTH, json={"action": "add", "name": "BLANCA AVILA", "is_primary": True})
        c.post("/customer-contacts/8101", headers=AUTH, json={"action": "add", "name": "ANGEL ARIAS", "phone": "404", "email": "a@x.com"})
        c.post("/service-notes/8101", headers=AUTH, json={"last_touched": "2026-06-05", "next_touch_date": "",
                                                          "next_action": "", "notes": "Just not shipping much"})
        for b, label in [("8101", "Atlanta"), ("8102", "Charlotte")]:
            r = c.post("/roll-up-branch", headers=AUTH, json={"branch_id": b, "corporate_id": "8100",
                                                              "branch_label": label, "rolled_up_by": "BUD MEALOR"})
            self.assertEqual(r.status_code, 200)
        # Older-style roll-up contacts: labelled, but no source_branch_id.
        conn = db()
        conn.execute("INSERT INTO customer_contacts (customer_id, name, is_primary, last_touched, next_touch_date, updated_at) VALUES ('8200', 'Sandy', 1, '2026-12-04', '2026-12-08', '2026-12-07T10:00:00+00:00')")
        conn.execute("INSERT INTO customer_contacts (customer_id, name, is_primary, last_touched, next_touch_date, next_action, updated_at) VALUES ('8200', 'DAVID LAMB \u2014 Birmingham', 0, '2026-12-04', '2026-11-05', 'call', '2026-12-04T15:00:00+00:00')")
        conn.execute("UPDATE customer_contacts SET is_primary = 0 WHERE customer_id = '8200' AND name = 'Sandy'")
        conn.execute("INSERT INTO customer_contacts (customer_id, name, is_primary, updated_at) VALUES ('8200', 'JENIFER ADORNA \u2014 Tampa', 1, '2026-12-07T10:00:00+00:00')")
        conn.execute("INSERT INTO hidden_customers VALUES ('8201', '8200', 'CODY DAVLIN', '2026-08-20T00:00:00+00:00')")
        conn.execute("INSERT INTO hidden_customers VALUES ('8202', '8200', 'CODY DAVLIN', '2026-08-20T00:00:00+00:00')")
        conn.commit()
        snap = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM customer_contacts").fetchall()}
        conn.close()
        angel = [v for v in snap.values() if v["name"] == "ANGEL ARIAS \u2014 Atlanta"][0]
        self.assertEqual(angel["customer_id"], "8100")

        # Dry run changes nothing.
        dry = c.post("/parent-links/migrate-rollups", headers=AUTH, json={}).get_json()
        self.assertFalse(dry["committed"])
        self.assertEqual(dry["branches"], 4)
        self.assertEqual(len(c.get("/hidden-customers", headers=AUTH).get_json()), 4)
        self.assertEqual(self.links(), {})

        res = c.post("/parent-links/migrate-rollups", headers=AUTH, json={"commit": True}).get_json()
        self.assertTrue(res["committed"])
        self.assertEqual(res["branches"], 4)
        self.assertEqual(c.get("/hidden-customers", headers=AUTH).get_json(), [])
        links = self.links()
        self.assertEqual({k: v["parent_id"] for k, v in links.items()},
                         {"8101": "8100", "8102": "8100", "8201": "8200", "8202": "8200"})
        self.assertEqual(links["8101"]["location_label"], "Atlanta")
        self.assertEqual(links["8101"]["linked_by"], "BUD MEALOR")
        self.assertEqual(links["8201"]["linked_at"], "2026-08-20T00:00:00+00:00")
        self.assertEqual(links["8201"]["source"], "rollup")

        conn = db()
        rows = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM customer_contacts").fetchall()}
        notes = {r["customer_id"]: dict(r) for r in conn.execute("SELECT * FROM service_notes").fetchall()}
        conn.close()
        # Same row moved (same id), dates kept, label removed, made the branch's main contact.
        a = rows[angel["id"]]
        self.assertEqual(a["customer_id"], "8101")
        self.assertEqual(a["name"], "ANGEL ARIAS")
        self.assertEqual(a["last_touched"], "2026-06-05")
        self.assertEqual(a["updated_at"], angel["updated_at"])
        self.assertEqual(a["is_primary"], 1)
        self.assertIsNone(a["source_branch_id"])
        lamb = [r for r in rows.values() if r["name"] == "DAVID LAMB"][0]
        self.assertEqual(lamb["customer_id"], "8201")
        self.assertEqual(lamb["updated_at"], "2026-12-04T15:00:00+00:00")
        # Parent's main contact is never moved, only reported.
        jen = [r for r in rows.values() if r["name"].startswith("JENIFER")][0]
        self.assertEqual(jen["customer_id"], "8200")
        self.assertEqual([k["contact_id"] for k in res["kept_on_parent"]], [jen["id"]])
        # Parent's own contacts stay.
        self.assertEqual({r["name"]: r["customer_id"] for r in rows.values() if r["name"] in ("Sandy", "BLANCA AVILA")},
                         {"Sandy": "8200", "BLANCA AVILA": "8100"})
        self.assertEqual(len(rows), len(snap))
        # Branches get their own touch tracking back.
        self.assertEqual(notes["8101"]["last_touched"], "2026-06-05")
        self.assertEqual(notes["8201"]["last_touched"], "2026-12-04")
        self.assertEqual(notes["8201"]["next_touch_date"], "2026-11-05")
        self.assertEqual(notes["8201"]["next_action"], "call")

        # Running it again changes nothing and duplicates nothing.
        again = c.post("/parent-links/migrate-rollups", headers=AUTH, json={"commit": True}).get_json()
        self.assertEqual(again["branches"], 0)
        conn = db()
        rows2 = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM customer_contacts").fetchall()}
        conn.close()
        self.assertEqual(rows, rows2)
        self.assertEqual(self.links(), links)

        # Rep assignments untouched.
        assign_after = sorted(json.dumps(a, sort_keys=True) for a in c.get("/service-assignments", headers=AUTH).get_json())
        self.assertEqual(assign_before, assign_after)

        # Converted locations follow the normal link rules.
        self.assertEqual(c.post("/parent-links", headers=AUTH, json={"customer_id": "8102", "parent_id": "8200"}).status_code, 409)
        self.assertEqual(c.post("/parent-links", headers=AUTH, json={"customer_id": "9999", "parent_id": "8101"}).status_code, 409)


if __name__ == "__main__":
    unittest.main()
