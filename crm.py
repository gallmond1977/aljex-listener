"""
Sales/service CRM: leads, quotes, customer/service rep assignments, and
contacts - split out of app.py into its own module (and its own Flask
Blueprint) so a change to one can't silently delete the other.

That's not hypothetical: three separate times, a direct "Update app.py"
edit (bypassing PRs) pasted in a version of the file that predated
whichever feature lived in the other half, deleting it. Keeping the two
in separate files doesn't make direct pushes safe, but it does mean a
paste-over of one can no longer take out the other.

Registered onto the main Flask app in app.py via:
    from crm import crm_bp, init_crm_db
    app.register_blueprint(crm_bp)
    ... and init_crm_db() is called alongside app.py's own init_db().

CORS (Access-Control-Allow-* headers, including the OPTIONS preflight
routes below) is handled by app.py's app-wide @app.after_request hook -
that applies to every response regardless of which blueprint produced it,
so it isn't duplicated here.
"""

import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import Blueprint, request, jsonify, Response

DATABASE_PATH = os.environ.get("DATABASE_PATH", "aljex_data.db")
SYNC_USERNAME = os.environ.get("SYNC_USERNAME", "changeme")
SYNC_PASSWORD = os.environ.get("SYNC_PASSWORD", "changeme")


def get_db():
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def check_auth(username, password):
    return username == SYNC_USERNAME and password == SYNC_PASSWORD


def authenticate():
    return Response(
        "Login required.", 401, {"WWW-Authenticate": 'Basic realm="Login Required"'}
    )


def requires_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        auth = request.authorization
        if not auth or not check_auth(auth.username, auth.password):
            return authenticate()
        return f(*args, **kwargs)

    return decorated


crm_bp = Blueprint("crm", __name__)


def init_crm_db():
    conn = get_db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS leads_status (
            lead_key TEXT PRIMARY KEY,
            status TEXT,
            marked_by TEXT,
            notes TEXT,
            next_followup TEXT,
            updated_at TEXT
        )
        """
    )

    # Safety net: same pattern as commission_expiration above — add any
    # columns if leads_status already existed without them.
    leads_columns = [row["name"] for row in conn.execute("PRAGMA table_info(leads_status)").fetchall()]
    if "notes" not in leads_columns:
        conn.execute("ALTER TABLE leads_status ADD COLUMN notes TEXT")
    if "next_followup" not in leads_columns:
        conn.execute("ALTER TABLE leads_status ADD COLUMN next_followup TEXT")
    if "assigned_rep" not in leads_columns:
        conn.execute("ALTER TABLE leads_status ADD COLUMN assigned_rep TEXT")

    # Editable contact info, stored as an override so any lead — whether it
    # came from Aljex load history or was typed in by hand — can have its
    # contact details corrected or filled in from the tool. Second contact
    # is optional (tucked away in the UI, not everyone needs two). Quote
    # fields capture what was actually quoted once a lead reaches that
    # pipeline stage (freight brokerage quote: origin, destination, mode,
    # rate).
    contact_override_columns = [
        "lead_name", "address",
        "contact_name", "contact_phone", "contact_email", "website",
        "contact_name_2", "contact_phone_2", "contact_email_2",
        "quote_origin", "quote_destination", "quote_mode", "quote_rate",
    ]
    for col in contact_override_columns:
        if col not in leads_columns:
            conn.execute(f"ALTER TABLE leads_status ADD COLUMN {col} TEXT")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS deleted_leads (
            lead_key TEXT PRIMARY KEY,
            deleted_by TEXT,
            deleted_at TEXT
        )
        """
    )

    # Leads that reps type in by hand — not derived from any Aljex load or
    # customer record. Each row becomes its own lead card in the tool,
    # keyed as "MANUAL:<id>" everywhere leads_status is used.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS manual_leads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT,
            city TEXT,
            state TEXT,
            address TEXT,
            contact TEXT,
            phone TEXT,
            email TEXT,
            created_by TEXT,
            created_at TEXT
        )
        """
    )

    # Safety net: same pattern as the other tables above — add the column
    # if manual_leads already existed without it.
    manual_leads_columns = [row["name"] for row in conn.execute("PRAGMA table_info(manual_leads)").fetchall()]
    if "email" not in manual_leads_columns:
        conn.execute("ALTER TABLE manual_leads ADD COLUMN email TEXT")

    # A lead can have several quotes over time (different lanes, modes, or
    # just re-quoted later) — these persist as a running history rather
    # than a single overwritable set of fields.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS lead_quotes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lead_key TEXT,
            origin TEXT,
            destination TEXT,
            mode TEXT,
            rate TEXT,
            created_by TEXT,
            created_at TEXT
        )
        """
    )

    # One-time migration: the old single quote_origin/quote_destination/
    # quote_mode/quote_rate columns on leads_status (from before multiple
    # quotes were supported) get copied into lead_quotes so nothing typed
    # in already is lost, then are simply left unused going forward.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS app_meta (
            key TEXT PRIMARY KEY,
            value TEXT
        )
        """
    )
    already_migrated = conn.execute(
        "SELECT value FROM app_meta WHERE key = 'quotes_migrated'"
    ).fetchone()

    if not already_migrated:
        legacy_quotes = conn.execute(
            """
            SELECT lead_key, quote_origin, quote_destination, quote_mode, quote_rate
            FROM leads_status
            WHERE (quote_origin IS NOT NULL AND quote_origin != '')
               OR (quote_destination IS NOT NULL AND quote_destination != '')
               OR (quote_mode IS NOT NULL AND quote_mode != '')
               OR (quote_rate IS NOT NULL AND quote_rate != '')
            """
        ).fetchall()
        for row in legacy_quotes:
            conn.execute(
                """
                INSERT INTO lead_quotes (lead_key, origin, destination, mode, rate, created_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["lead_key"], row["quote_origin"], row["quote_destination"],
                    row["quote_mode"], row["quote_rate"], "",
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
        conn.execute(
            "INSERT INTO app_meta (key, value) VALUES ('quotes_migrated', '1')"
        )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS customer_assignments (
            customer_id TEXT PRIMARY KEY,
            assigned_rep TEXT,
            assigned_by TEXT,
            updated_at TEXT
        )
        """
    )

    # -----------------------------------------------------------------
    # Service rep tables: separate from the sales-side tables above.
    # A customer can have a sales rep (customer_assignments / rep_notes)
    # AND an independent service rep who does the day-to-day check-in
    # calls (service_assignments / service_notes / customer_contacts).
    # -----------------------------------------------------------------
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS service_assignments (
            customer_id TEXT PRIMARY KEY,
            service_rep TEXT,
            assigned_by TEXT,
            updated_at TEXT
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS service_notes (
            customer_id TEXT PRIMARY KEY,
            last_touched TEXT,
            next_touch_date TEXT,
            next_action TEXT,
            notes TEXT,
            updated_at TEXT
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS customer_contacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id TEXT NOT NULL,
            name TEXT,
            phone TEXT,
            email TEXT,
            is_primary INTEGER DEFAULT 0,
            updated_at TEXT
        )
        """
    )

    # Non-primary contacts get their own touch-tracking fields (last
    # touched, next touch, next action, notes) — same idea as the
    # customer-level ones in service_notes, but per person. Last load stays
    # customer-level only (shipping activity isn't tied to one contact).
    contact_columns = [row["name"] for row in conn.execute("PRAGMA table_info(customer_contacts)").fetchall()]
    for col in ["last_touched", "next_touch_date", "next_action", "notes"]:
        if col not in contact_columns:
            conn.execute(f"ALTER TABLE customer_contacts ADD COLUMN {col} TEXT")

    conn.commit()
    conn.close()


@crm_bp.route("/leads-status", methods=["GET"])
@requires_auth
def get_all_lead_status():
    """Returns the saved status (New/Contacted/Not interested) for every lead."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM leads_status").fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@crm_bp.route("/leads-status/<path:lead_key>", methods=["POST"])
@requires_auth
def save_lead_status(lead_key):
    """
    Saves or updates fields for one lead (a delivery consignee that isn't
    already a customer, or a hand-typed lead). Expects JSON body with any
    of: status, marked_by, notes, next_followup, assigned_rep, contact_name,
    contact_phone, contact_email, website, contact_name_2, contact_phone_2,
    contact_email_2, quote_origin, quote_destination, quote_mode, quote_rate.
    Any field left out keeps its previous saved value.
    """
    body = request.get_json(force=True, silent=True) or {}

    fields = [
        "status", "marked_by", "notes", "next_followup", "assigned_rep",
        "lead_name", "address",
        "contact_name", "contact_phone", "contact_email", "website",
        "contact_name_2", "contact_phone_2", "contact_email_2",
        "quote_origin", "quote_destination", "quote_mode", "quote_rate",
    ]

    conn = get_db()
    existing = conn.execute(
        f"SELECT {', '.join(fields)} FROM leads_status WHERE lead_key = ?",
        (lead_key,),
    ).fetchone()

    values = {}
    for f in fields:
        values[f] = body[f] if f in body else (existing[f] if existing else "")

    col_list = ", ".join(fields)
    placeholders = ", ".join(["?"] * len(fields))
    update_clause = ", ".join([f"{f} = excluded.{f}" for f in fields])

    conn.execute(
        f"""
        INSERT INTO leads_status (lead_key, {col_list}, updated_at)
        VALUES (?, {placeholders}, ?)
        ON CONFLICT(lead_key) DO UPDATE SET
            {update_clause},
            updated_at = excluded.updated_at
        """,
        [lead_key] + [values[f] for f in fields] + [datetime.now(timezone.utc).isoformat()],
    )
    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "lead_key": lead_key})


@crm_bp.route("/leads-status/<path:_subpath>", methods=["OPTIONS"])
def cors_preflight_leads_status(_subpath):
    return "", 204


@crm_bp.route("/deleted-leads", methods=["GET"])
@requires_auth
def get_all_deleted_leads():
    """Returns every lead_key that's been permanently deleted/dismissed."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM deleted_leads").fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@crm_bp.route("/deleted-leads/<path:lead_key>", methods=["POST"])
@requires_auth
def delete_lead(lead_key):
    """
    Permanently dismisses a lead so it never resurfaces (whether it's a
    delivery-location lead or a claimed customer lead). Expects JSON body:
        {"deleted_by": "Gene"}
    """
    body = request.get_json(force=True, silent=True) or {}

    conn = get_db()
    conn.execute(
        """
        INSERT INTO deleted_leads (lead_key, deleted_by, deleted_at)
        VALUES (?, ?, ?)
        ON CONFLICT(lead_key) DO UPDATE SET
            deleted_by = excluded.deleted_by,
            deleted_at = excluded.deleted_at
        """,
        (lead_key, body.get("deleted_by", ""), datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "lead_key": lead_key})


@crm_bp.route("/deleted-leads/<path:_subpath>", methods=["OPTIONS"])
def cors_preflight_deleted_leads(_subpath):
    return "", 204


@crm_bp.route("/manual-leads", methods=["GET"])
@requires_auth
def get_all_manual_leads():
    """Returns every hand-typed lead (not derived from Aljex data)."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM manual_leads ORDER BY id").fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@crm_bp.route("/manual-leads", methods=["POST"])
@requires_auth
def create_manual_lead():
    """
    Creates a new hand-typed lead. Expects JSON body, e.g.:
        {"name": "Acme Foods", "city": "Tampa", "state": "FL",
         "address": "100 Main St", "contact": "Jane Doe",
         "phone": "813-555-1234", "created_by": "Daniel G Weathers"}
    Only "name" is required. Returns the new row, including its id, so the
    caller can build the "MANUAL:<id>" lead key right away.
    """
    body = request.get_json(force=True, silent=True) or {}
    name = (body.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name is required"}), 400

    conn = get_db()
    cur = conn.execute(
        """
        INSERT INTO manual_leads (name, city, state, address, contact, phone, email, created_by, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            name,
            body.get("city", ""),
            body.get("state", ""),
            body.get("address", ""),
            body.get("contact", ""),
            body.get("phone", ""),
            body.get("email", ""),
            body.get("created_by", ""),
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    new_id = cur.lastrowid
    conn.commit()
    row = conn.execute("SELECT * FROM manual_leads WHERE id = ?", (new_id,)).fetchone()
    conn.close()
    return jsonify(dict(row))


@crm_bp.route("/manual-leads/<path:_subpath>", methods=["OPTIONS"])
def cors_preflight_manual_leads(_subpath):
    return "", 204


@crm_bp.route("/lead-quotes", methods=["GET"])
@requires_auth
def get_all_lead_quotes():
    """Returns every quote ever entered, across every lead."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM lead_quotes ORDER BY id").fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@crm_bp.route("/lead-quotes", methods=["POST"])
@requires_auth
def create_lead_quote():
    """
    Adds a new quote to a lead's history. Expects JSON body, e.g.:
        {"lead_key": "CUSTOMER:105241", "origin": "Columbus, GA",
         "destination": "Atlanta, GA", "mode": "53' Dry Van",
         "rate": "$500", "created_by": "Mitchell Tucker"}
    Quotes are never overwritten — each save creates a new row, so old
    quotes stick around as a history unless explicitly deleted.
    """
    body = request.get_json(force=True, silent=True) or {}
    lead_key = (body.get("lead_key") or "").strip()
    if not lead_key:
        return jsonify({"error": "lead_key is required"}), 400

    conn = get_db()
    cur = conn.execute(
        """
        INSERT INTO lead_quotes (lead_key, origin, destination, mode, rate, created_by, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            lead_key,
            body.get("origin", ""),
            body.get("destination", ""),
            body.get("mode", ""),
            body.get("rate", ""),
            body.get("created_by", ""),
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    new_id = cur.lastrowid
    conn.commit()
    row = conn.execute("SELECT * FROM lead_quotes WHERE id = ?", (new_id,)).fetchone()
    conn.close()
    return jsonify(dict(row))


@crm_bp.route("/lead-quotes/<int:quote_id>", methods=["POST"])
@requires_auth
def update_lead_quote(quote_id):
    """Updates one existing quote's fields. Any field left out keeps its previous value."""
    body = request.get_json(force=True, silent=True) or {}

    conn = get_db()
    existing = conn.execute("SELECT * FROM lead_quotes WHERE id = ?", (quote_id,)).fetchone()
    if not existing:
        conn.close()
        return jsonify({"error": "quote not found"}), 404

    fields = ["origin", "destination", "mode", "rate"]
    values = {f: (body[f] if f in body else existing[f]) for f in fields}

    conn.execute(
        """
        UPDATE lead_quotes SET origin = ?, destination = ?, mode = ?, rate = ?
        WHERE id = ?
        """,
        (values["origin"], values["destination"], values["mode"], values["rate"], quote_id),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM lead_quotes WHERE id = ?", (quote_id,)).fetchone()
    conn.close()
    return jsonify(dict(row))


@crm_bp.route("/lead-quotes/<int:quote_id>", methods=["DELETE"])
@requires_auth
def delete_lead_quote(quote_id):
    conn = get_db()
    conn.execute("DELETE FROM lead_quotes WHERE id = ?", (quote_id,))
    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "id": quote_id})


@crm_bp.route("/lead-quotes", methods=["OPTIONS"])
def cors_preflight_lead_quotes_root():
    return "", 204


@crm_bp.route("/lead-quotes/<path:_subpath>", methods=["OPTIONS"])
def cors_preflight_lead_quotes(_subpath):
    return "", 204


@crm_bp.route("/customer-assignments", methods=["GET"])
@requires_auth
def get_all_customer_assignments():
    """Returns the saved rep assignment for every customer that's been assigned."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM customer_assignments").fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@crm_bp.route("/customer-assignments/<customer_id>", methods=["POST"])
@requires_auth
def save_customer_assignment(customer_id):
    """
    Assigns a customer (one that has no Sales Rep set in Aljex) to a rep.
    This does NOT change anything in Aljex itself — it's a local override
    stored here so the customer shows up under that rep's "My Customers" tab.
    Expects JSON body, e.g.:
        {"assigned_rep": "DANIEL G WEATHERS", "assigned_by": "Gene"}
    """
    body = request.get_json(force=True, silent=True) or {}

    conn = get_db()
    conn.execute(
        """
        INSERT INTO customer_assignments (customer_id, assigned_rep, assigned_by, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(customer_id) DO UPDATE SET
            assigned_rep = excluded.assigned_rep,
            assigned_by = excluded.assigned_by,
            updated_at = excluded.updated_at
        """,
        (
            customer_id,
            body.get("assigned_rep", ""),
            body.get("assigned_by", ""),
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "customer_id": customer_id})


@crm_bp.route("/customer-assignments/<path:_subpath>", methods=["OPTIONS"])
def cors_preflight_customer_assignments(_subpath):
    return "", 204


# ---------------------------------------------------------------------
# Service rep endpoints
# ---------------------------------------------------------------------
@crm_bp.route("/service-assignments", methods=["GET"])
@requires_auth
def get_all_service_assignments():
    """Returns the saved service-rep assignment for every customer that has one."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM service_assignments").fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@crm_bp.route("/service-assignments/<customer_id>", methods=["POST"])
@requires_auth
def save_service_assignment(customer_id):
    """
    Assigns a customer to a service rep (the person who does day-to-day
    check-in calls, separate from whoever the sales rep is). Expects
    JSON body, e.g.:
        {"service_rep": "BUD MEALOR", "assigned_by": "Gene"}
    """
    body = request.get_json(force=True, silent=True) or {}

    conn = get_db()
    conn.execute(
        """
        INSERT INTO service_assignments (customer_id, service_rep, assigned_by, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(customer_id) DO UPDATE SET
            service_rep = excluded.service_rep,
            assigned_by = excluded.assigned_by,
            updated_at = excluded.updated_at
        """,
        (
            customer_id,
            body.get("service_rep", ""),
            body.get("assigned_by", ""),
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "customer_id": customer_id})


@crm_bp.route("/service-assignments/<path:_subpath>", methods=["OPTIONS"])
def cors_preflight_service_assignments(_subpath):
    return "", 204


@crm_bp.route("/service-notes", methods=["GET"])
@requires_auth
def get_all_service_notes():
    """Returns all saved service-rep touch-tracking notes (one row per customer)."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM service_notes").fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@crm_bp.route("/service-notes/<customer_id>", methods=["POST"])
@requires_auth
def save_service_note(customer_id):
    """
    Saves or updates the service-rep fields for one customer. Expects
    JSON body, e.g.:
        {"last_touched": "2026-08-10", "next_touch_date": "2026-08-17",
         "next_action": "Call", "notes": "Checking in Monday"}
    Any field left out keeps its previous saved value.
    """
    body = request.get_json(force=True, silent=True) or {}

    conn = get_db()
    existing = conn.execute(
        "SELECT last_touched, next_touch_date, next_action, notes FROM service_notes WHERE customer_id = ?",
        (customer_id,),
    ).fetchone()

    def pick(field):
        if field in body:
            return body[field]
        return existing[field] if existing else ""

    conn.execute(
        """
        INSERT INTO service_notes (customer_id, last_touched, next_touch_date, next_action, notes, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(customer_id) DO UPDATE SET
            last_touched = excluded.last_touched,
            next_touch_date = excluded.next_touch_date,
            next_action = excluded.next_action,
            notes = excluded.notes,
            updated_at = excluded.updated_at
        """,
        (
            customer_id,
            pick("last_touched"),
            pick("next_touch_date"),
            pick("next_action"),
            pick("notes"),
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "customer_id": customer_id})


@crm_bp.route("/service-notes/<path:_subpath>", methods=["OPTIONS"])
def cors_preflight_service_notes(_subpath):
    return "", 204


@crm_bp.route("/customer-contacts", methods=["GET"])
@requires_auth
def get_all_customer_contacts():
    """Returns every saved contact for every customer."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM customer_contacts ORDER BY is_primary DESC, id ASC").fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@crm_bp.route("/customer-contacts/<customer_id>", methods=["POST"])
@requires_auth
def modify_customer_contacts(customer_id):
    """
    Add, update, delete, or re-prioritize a contact for a customer.
    Expects JSON body with an "action" field:
        {"action": "add", "name": "...", "phone": "...", "email": "...", "is_primary": true}
        {"action": "update", "contact_id": 12, "name": "...", "phone": "...", "email": "..."}
        {"action": "delete", "contact_id": 12}
        {"action": "make_primary", "contact_id": 12}
    """
    body = request.get_json(force=True, silent=True) or {}
    action = body.get("action", "add")

    conn = get_db()
    now = datetime.now(timezone.utc).isoformat()

    if action == "add":
        is_primary = 1 if body.get("is_primary") else 0
        if is_primary:
            conn.execute("UPDATE customer_contacts SET is_primary = 0 WHERE customer_id = ?", (customer_id,))
        cur = conn.execute(
            """
            INSERT INTO customer_contacts (customer_id, name, phone, email, is_primary, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (customer_id, body.get("name", ""), body.get("phone", ""), body.get("email", ""), is_primary, now),
        )
        new_id = cur.lastrowid
        conn.commit()
        row = conn.execute("SELECT * FROM customer_contacts WHERE id = ?", (new_id,)).fetchone()
        conn.close()
        return jsonify(dict(row))

    elif action == "update":
        contact_id = body.get("contact_id")
        existing = conn.execute(
            "SELECT * FROM customer_contacts WHERE id = ? AND customer_id = ?",
            (contact_id, customer_id),
        ).fetchone()
        if not existing:
            conn.close()
            return jsonify({"error": "contact not found"}), 404

        fields = ["name", "phone", "email", "last_touched", "next_touch_date", "next_action", "notes"]
        values = {f: (body[f] if f in body else existing[f]) for f in fields}

        conn.execute(
            """
            UPDATE customer_contacts SET
                name = ?, phone = ?, email = ?,
                last_touched = ?, next_touch_date = ?, next_action = ?, notes = ?,
                updated_at = ?
            WHERE id = ? AND customer_id = ?
            """,
            (
                values["name"], values["phone"], values["email"],
                values["last_touched"], values["next_touch_date"], values["next_action"], values["notes"],
                now, contact_id, customer_id,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM customer_contacts WHERE id = ?", (contact_id,)).fetchone()
        conn.close()
        return jsonify(dict(row))

    elif action == "delete":
        contact_id = body.get("contact_id")
        conn.execute(
            "DELETE FROM customer_contacts WHERE id = ? AND customer_id = ?",
            (contact_id, customer_id),
        )
        conn.commit()
        conn.close()
        return jsonify({"status": "ok"})

    elif action == "make_primary":
        contact_id = body.get("contact_id")
        conn.execute("UPDATE customer_contacts SET is_primary = 0 WHERE customer_id = ?", (customer_id,))
        conn.execute(
            "UPDATE customer_contacts SET is_primary = 1, updated_at = ? WHERE id = ? AND customer_id = ?",
            (now, contact_id, customer_id),
        )
        conn.commit()
        conn.close()
        return jsonify({"status": "ok"})

    conn.close()
    return jsonify({"error": "unknown action"}), 400


@crm_bp.route("/customer-contacts/<path:_subpath>", methods=["OPTIONS"])
def cors_preflight_customer_contacts(_subpath):
    return "", 204


@crm_bp.route("/bulk-import-service-data", methods=["POST"])
@requires_auth
def bulk_import_service_data():
    """
    One-time import used to seed service-rep assignments, notes, and
    contacts from the existing MONSTER CRM.xlsx spreadsheet. Expects a
    JSON array, one object per customer:
        {
          "customer_id": "101376",
          "service_rep": "BUD MEALOR",
          "assigned_by": "CRM Import",
          "last_touched": "2026-08-10",
          "next_touch_date": "",
          "next_action": "",
          "notes": "",
          "contacts": [
            {"name": "Matt Wang", "phone": "...", "email": "...", "is_primary": true},
            {"name": "Tony", "phone": "...", "email": "...", "is_primary": false}
          ]
        }
    Safe to re-run: assignments/notes upsert by customer_id, and contacts
    are only inserted if that customer has no contacts yet (so re-running
    this doesn't create duplicate contact rows).
    """
    records = request.get_json(force=True, silent=True)
    if not isinstance(records, list):
        return jsonify({"error": "Expected a JSON array of records"}), 400

    conn = get_db()
    now = datetime.now(timezone.utc).isoformat()
    imported = 0
    skipped = 0

    for rec in records:
        customer_id = rec.get("customer_id", "")
        if not customer_id:
            skipped += 1
            continue

        conn.execute(
            """
            INSERT INTO service_assignments (customer_id, service_rep, assigned_by, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(customer_id) DO UPDATE SET
                service_rep = excluded.service_rep,
                assigned_by = excluded.assigned_by,
                updated_at = excluded.updated_at
            """,
            (customer_id, rec.get("service_rep", ""), rec.get("assigned_by", "CRM Import"), now),
        )

        conn.execute(
            """
            INSERT INTO service_notes (customer_id, last_touched, next_touch_date, next_action, notes, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(customer_id) DO UPDATE SET
                last_touched = excluded.last_touched,
                next_touch_date = excluded.next_touch_date,
                next_action = excluded.next_action,
                notes = excluded.notes,
                updated_at = excluded.updated_at
            """,
            (
                customer_id,
                rec.get("last_touched", ""),
                rec.get("next_touch_date", ""),
                rec.get("next_action", ""),
                rec.get("notes", ""),
                now,
            ),
        )

        existing_count = conn.execute(
            "SELECT COUNT(*) as c FROM customer_contacts WHERE customer_id = ?", (customer_id,)
        ).fetchone()["c"]

        if existing_count == 0:
            for contact in rec.get("contacts", []):
                conn.execute(
                    """
                    INSERT INTO customer_contacts (customer_id, name, phone, email, is_primary, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        customer_id,
                        contact.get("name", ""),
                        contact.get("phone", ""),
                        contact.get("email", ""),
                        1 if contact.get("is_primary") else 0,
                        now,
                    ),
                )

        imported += 1

    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "imported": imported, "skipped": skipped})


@crm_bp.route("/bulk-import-service-data", methods=["OPTIONS"])
def cors_preflight_bulk_import_service():
    return "", 204


@crm_bp.route("/fix-customer-id", methods=["POST"])
@requires_auth
def fix_customer_id():
    """
    One-time data-repair tool: moves every record tied to a wrong customer
    ID (rep_notes, customer_assignments, service_assignments, service_notes,
    customer_contacts, customer_note_history) over to the correct Aljex customer ID. This happens
    when a customer got matched to the wrong account during a bulk import
    (e.g. from the original MONSTER CRM.xlsx backfill) — the notes, rep
    assignment, and contacts are still good, they're just filed under the
    wrong ID, which is why load history doesn't line up.

    Expects JSON body: {"old_id": "104706", "new_id": "100591", "fixed_by": "Gene", "force": false}
    By default, existing data at new_id is NOT overwritten — old_id's data
    for a given field is only moved in where new_id doesn't already have
    something there, and that field is reported back as "skipped". Pass
    "force": true to overwrite new_id's data with old_id's instead, for
    cases where old_id is the one that should actually win (e.g. merging
    two records that both ended up with their own separate notes).

    rep_notes lives in app.py's own database, not this module's, but that's
    just a Python-file boundary — both connect to the same SQLite file via
    DATABASE_PATH, so it's addressed here the same way as any other table.
    """
    body = request.get_json(force=True, silent=True) or {}
    old_id = str(body.get("old_id", "")).strip()
    new_id = str(body.get("new_id", "")).strip()
    force_overwrite = bool(body.get("force"))
    if not old_id or not new_id:
        return jsonify({"error": "old_id and new_id are both required"}), 400
    if old_id == new_id:
        return jsonify({"error": "old_id and new_id are the same"}), 400

    conn = get_db()
    moved = []
    skipped = []

    # Rep assignment tables never get overwritten by "force" — that
    # checkbox is about reconciling conflicting notes/touch info between
    # two records, not about changing who an account is assigned to. The
    # destination's existing rep assignment always wins if it has one.
    rep_assignment_tables = ["customer_assignments", "service_assignments"]
    force_eligible_tables = ["rep_notes", "service_notes"]

    for table in rep_assignment_tables + force_eligible_tables:
        old_row = conn.execute(f"SELECT * FROM {table} WHERE customer_id = ?", (old_id,)).fetchone()
        if not old_row:
            continue
        new_row = conn.execute(f"SELECT * FROM {table} WHERE customer_id = ?", (new_id,)).fetchone()
        table_can_force = force_overwrite and table in force_eligible_tables
        if new_row and not table_can_force:
            # Something already exists at the correct ID — don't clobber it
            # unless this table is eligible for force-overwrite and the
            # caller asked for it.
            skipped.append(table)
            continue
        cols = [c for c in old_row.keys() if c != "customer_id"]
        if new_row:
            conn.execute(f"DELETE FROM {table} WHERE customer_id = ?", (new_id,))
        placeholders = ", ".join(["?"] * (len(cols) + 1))
        col_list = ", ".join(["customer_id"] + cols)
        values = [new_id] + [old_row[c] for c in cols]
        conn.execute(f"INSERT INTO {table} ({col_list}) VALUES ({placeholders})", values)
        conn.execute(f"DELETE FROM {table} WHERE customer_id = ?", (old_id,))
        moved.append(table)

    contact_rows = conn.execute("SELECT * FROM customer_contacts WHERE customer_id = ?", (old_id,)).fetchall()
    if contact_rows:
        conn.execute("UPDATE customer_contacts SET customer_id = ? WHERE customer_id = ?", (new_id, old_id))
        moved.append(f"customer_contacts ({len(contact_rows)} row(s))")

    # Call log (customer_note_history): many rows per customer, append-only.
    # Re-file every entry from old_id under new_id by updating only the
    # customer_id column, so each entry keeps its own id, text, author
    # (created_by) and original timestamp (created_at). Entries already at
    # new_id are left as they are; nothing is merged, overwritten or deleted.
    _ensure_note_history_table(conn)
    history_rows = conn.execute(
        "SELECT id FROM customer_note_history WHERE customer_id = ?", (old_id,)
    ).fetchall()
    if history_rows:
        conn.execute(
            "UPDATE customer_note_history SET customer_id = ? WHERE customer_id = ?",
            (new_id, old_id),
        )
        moved.append(f"customer_note_history ({len(history_rows)} row(s))")

    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "old_id": old_id, "new_id": new_id, "moved": moved, "skipped": skipped})


@crm_bp.route("/fix-customer-id", methods=["OPTIONS"])
def cors_preflight_fix_customer_id():
    return "", 204


def _ensure_hidden_customers_table(conn):
    """
    Creates the roll-up table on first use. Kept here rather than in
    init_crm_db so this whole feature is one self-contained block at the
    bottom of the file — nothing else in this module has to change.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS hidden_customers (
            customer_id TEXT PRIMARY KEY,
            rolled_into TEXT,
            hidden_by TEXT,
            hidden_at TEXT
        )
        """
    )
    # A contact moved off a branch record keeps a pointer back to the
    # branch it came from. That's what lets the tool show Sandy's Atlanta
    # address even though she's filed under a Concord corporate account —
    # the address is looked up live from the branch's own Aljex record
    # rather than copied, so it stays read-only and stays current.
    contact_columns = [
        row["name"] for row in conn.execute("PRAGMA table_info(customer_contacts)").fetchall()
    ]
    if "source_branch_id" not in contact_columns:
        conn.execute("ALTER TABLE customer_contacts ADD COLUMN source_branch_id TEXT")


@crm_bp.route("/hidden-customers", methods=["GET"])
@requires_auth
def get_hidden_customers():
    """Returns every branch record that's been rolled up under a corporate account."""
    conn = get_db()
    _ensure_hidden_customers_table(conn)
    rows = conn.execute("SELECT * FROM hidden_customers ORDER BY hidden_at DESC").fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


def _add_mover_confirmed_column(conn, table):
    """
    mover_confirmed = 1 means the person who made the move picked their own
    name. Older rows (and anything saved by an old page) have 0, because the
    page used to fill in the first name on the list (Bud Mealor) when nobody
    was chosen, so those names can't be trusted.
    """
    cols = [row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    if "mover_confirmed" not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN mover_confirmed INTEGER DEFAULT 0")


def _ensure_dead_customers_table(conn):
    """
    "Dead customers" are accounts a person has manually dumped because
    they are no longer worth calling (out of business, went elsewhere,
    bad payer). Nothing is ever added here automatically. The row carries
    when it was moved, who moved it and an optional reason. Removing the
    row (Restore) puts the customer back everywhere.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS dead_customers (
            customer_id TEXT PRIMARY KEY,
            moved_by TEXT,
            moved_at TEXT,
            reason TEXT
        )
        """
    )
    _add_mover_confirmed_column(conn, "dead_customers")


@crm_bp.route("/dead-customers", methods=["GET"])
@requires_auth
def get_dead_customers():
    """Returns every customer that has been moved to the Dead Customers tab."""
    conn = get_db()
    _ensure_dead_customers_table(conn)
    rows = conn.execute("SELECT * FROM dead_customers ORDER BY moved_at DESC").fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@crm_bp.route("/dead-customers/<customer_id>", methods=["POST"])
@requires_auth
def move_customer_to_dead(customer_id):
    """
    Moves one customer to Dead Customers. CRM-side only; nothing in Aljex
    changes. Expects JSON body: {"moved_by": "Mitchell Tucker", "reason": "Out of business"}.
    reason is optional.
    """
    customer_id = str(customer_id).strip()
    if not customer_id:
        return jsonify({"error": "customer_id is required"}), 400
    body = request.get_json(force=True, silent=True) or {}
    moved_by = str(body.get("moved_by", "")).strip()
    reason = str(body.get("reason", "")).strip()[:200]
    confirmed = 1 if body.get("mover_confirmed") is True else 0
    if confirmed and not moved_by:
        return jsonify({"error": "moved_by is required"}), 400
    moved_at = datetime.now(timezone.utc).isoformat()
    conn = get_db()
    _ensure_dead_customers_table(conn)
    _ensure_rarely_ships_table(conn)
    # A customer is in only one of Dead or Rarely Ships at a time.
    conn.execute("DELETE FROM rarely_ships_customers WHERE customer_id = ?", (customer_id,))
    conn.execute(
        """
        INSERT INTO dead_customers (customer_id, moved_by, moved_at, reason, mover_confirmed)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(customer_id) DO UPDATE SET
            moved_by = excluded.moved_by,
            moved_at = excluded.moved_at,
            reason = excluded.reason,
            mover_confirmed = excluded.mover_confirmed
        """,
        (customer_id, moved_by, moved_at, reason, confirmed),
    )
    conn.commit()
    conn.close()
    return jsonify({
        "status": "ok", "customer_id": customer_id,
        "moved_by": moved_by, "moved_at": moved_at, "reason": reason,
        "mover_confirmed": confirmed,
    })


@crm_bp.route("/dead-customers/<customer_id>/restore", methods=["POST"])
@requires_auth
def restore_dead_customer(customer_id):
    """Takes a customer back out of Dead Customers."""
    conn = get_db()
    _ensure_dead_customers_table(conn)
    conn.execute("DELETE FROM dead_customers WHERE customer_id = ?", (str(customer_id).strip(),))
    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "customer_id": customer_id})


@crm_bp.route("/dead-customers", methods=["OPTIONS"])
@crm_bp.route("/dead-customers/<path:_subpath>", methods=["OPTIONS"])
def cors_preflight_dead_customers(_subpath=None):
    return "", 204


def _ensure_rarely_ships_table(conn):
    """
    "Rarely ships" customers are accounts a person has manually set aside
    because they rarely ship anything. Same idea as Dead Customers: nothing
    is ever added automatically, and the row records when it was moved, who
    moved it and an optional note. A customer is in only one of the two
    lists at a time.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rarely_ships_customers (
            customer_id TEXT PRIMARY KEY,
            moved_by TEXT,
            moved_at TEXT,
            note TEXT
        )
        """
    )
    _add_mover_confirmed_column(conn, "rarely_ships_customers")


@crm_bp.route("/rarely-ships", methods=["GET"])
@requires_auth
def get_rarely_ships_customers():
    """Returns every customer that has been moved to the Rarely Ships tab."""
    conn = get_db()
    _ensure_rarely_ships_table(conn)
    rows = conn.execute("SELECT * FROM rarely_ships_customers ORDER BY moved_at DESC").fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@crm_bp.route("/rarely-ships/<customer_id>", methods=["POST"])
@requires_auth
def move_customer_to_rarely_ships(customer_id):
    """
    Moves one customer to Rarely Ships. CRM-side only; nothing in Aljex
    changes. Expects JSON body: {"moved_by": "Mitchell Tucker", "note": "..."}.
    note is optional. If the customer was in Dead Customers, it leaves that list.
    """
    customer_id = str(customer_id).strip()
    if not customer_id:
        return jsonify({"error": "customer_id is required"}), 400
    body = request.get_json(force=True, silent=True) or {}
    moved_by = str(body.get("moved_by", "")).strip()
    note = str(body.get("note", "")).strip()[:500]
    confirmed = 1 if body.get("mover_confirmed") is True else 0
    if confirmed and not moved_by:
        return jsonify({"error": "moved_by is required"}), 400
    moved_at = datetime.now(timezone.utc).isoformat()
    conn = get_db()
    _ensure_rarely_ships_table(conn)
    _ensure_dead_customers_table(conn)
    conn.execute("DELETE FROM dead_customers WHERE customer_id = ?", (customer_id,))
    conn.execute(
        """
        INSERT INTO rarely_ships_customers (customer_id, moved_by, moved_at, note, mover_confirmed)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(customer_id) DO UPDATE SET
            moved_by = excluded.moved_by,
            moved_at = excluded.moved_at,
            note = excluded.note,
            mover_confirmed = excluded.mover_confirmed
        """,
        (customer_id, moved_by, moved_at, note, confirmed),
    )
    conn.commit()
    conn.close()
    return jsonify({
        "status": "ok", "customer_id": customer_id,
        "moved_by": moved_by, "moved_at": moved_at, "note": note,
        "mover_confirmed": confirmed,
    })


@crm_bp.route("/rarely-ships/<customer_id>/restore", methods=["POST"])
@requires_auth
def restore_rarely_ships_customer(customer_id):
    """Takes a customer back out of Rarely Ships."""
    conn = get_db()
    _ensure_rarely_ships_table(conn)
    conn.execute("DELETE FROM rarely_ships_customers WHERE customer_id = ?", (str(customer_id).strip(),))
    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "customer_id": customer_id})


@crm_bp.route("/rarely-ships", methods=["OPTIONS"])
@crm_bp.route("/rarely-ships/<path:_subpath>", methods=["OPTIONS"])
def cors_preflight_rarely_ships(_subpath=None):
    return "", 204


@crm_bp.route("/roll-up-branch", methods=["POST"])
@requires_auth
def roll_up_branch():
    """
    Files a branch location's contact info under its corporate customer
    number, so one corporate record carries a contact row per branch
    instead of each branch sitting in the list as its own customer.

    Only CRM-side data moves: saved contact rows (customer_contacts) and
    the branch's own touch tracking (service_notes). Nothing in Aljex is
    read or changed, and the branch's Aljex record keeps syncing exactly
    as before — it just stops being listed separately.

    Expects JSON body:
        {"branch_id": "102687", "corporate_id": "102683",
         "branch_label": "Atlanta", "rolled_up_by": "Gene"}

    branch_label is appended to each moved contact's name ("Sandy —
    Atlanta") so it's obvious which location a person belongs to once
    they're all sitting under one account. Omit it to leave names as-is.
    """
    body = request.get_json(force=True, silent=True) or {}
    branch_id = str(body.get("branch_id", "")).strip()
    corporate_id = str(body.get("corporate_id", "")).strip()
    branch_label = str(body.get("branch_label", "")).strip()
    rolled_up_by = str(body.get("rolled_up_by", "")).strip()

    if not branch_id or not corporate_id:
        return jsonify({"error": "branch_id and corporate_id are both required"}), 400
    if branch_id == corporate_id:
        return jsonify({"error": "branch_id and corporate_id are the same"}), 400

    conn = get_db()
    _ensure_hidden_customers_table(conn)
    now = datetime.now(timezone.utc).isoformat()
    moved_contacts = []

    branch_touch = conn.execute(
        "SELECT * FROM service_notes WHERE customer_id = ?", (branch_id,)
    ).fetchone()

    contact_rows = conn.execute(
        "SELECT * FROM customer_contacts WHERE customer_id = ? ORDER BY is_primary DESC, id ASC",
        (branch_id,),
    ).fetchall()

    def labelled(name):
        base = (name or "").strip()
        if not branch_label:
            return base
        if branch_label.upper() in base.upper():
            return base
        return f"{base} — {branch_label}" if base else branch_label

    for idx, row in enumerate(contact_rows):
        # The corporate record keeps whichever contact it already had as
        # primary — an incoming branch contact never takes that slot.
        touch = {
            "last_touched": row["last_touched"],
            "next_touch_date": row["next_touch_date"],
            "next_action": row["next_action"],
            "notes": row["notes"],
        }
        # The branch's customer-level touch tracking has nowhere else to go
        # once the branch stops being listed, so it rides along on that
        # branch's first contact — but only into fields that are empty, so
        # nothing typed against the person themselves gets overwritten.
        if idx == 0 and branch_touch:
            for field in touch:
                if not touch[field] and branch_touch[field]:
                    touch[field] = branch_touch[field]

        conn.execute(
            """
            INSERT INTO customer_contacts
                (customer_id, name, phone, email, is_primary,
                 last_touched, next_touch_date, next_action, notes,
                 source_branch_id, updated_at)
            VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)
            """,
            (
                corporate_id, labelled(row["name"]), row["phone"], row["email"],
                touch["last_touched"], touch["next_touch_date"],
                touch["next_action"], touch["notes"], branch_id, now,
            ),
        )
        moved_contacts.append(labelled(row["name"]))

    # A branch with no saved contact rows still has touch history worth
    # keeping, so it becomes a contact row named after the branch itself.
    if not contact_rows and branch_touch and any(
        branch_touch[f] for f in ["last_touched", "next_touch_date", "next_action", "notes"]
    ):
        placeholder = branch_label or f"Branch {branch_id}"
        conn.execute(
            """
            INSERT INTO customer_contacts
                (customer_id, name, phone, email, is_primary,
                 last_touched, next_touch_date, next_action, notes,
                 source_branch_id, updated_at)
            VALUES (?, ?, '', '', 0, ?, ?, ?, ?, ?, ?)
            """,
            (
                corporate_id, placeholder,
                branch_touch["last_touched"], branch_touch["next_touch_date"],
                branch_touch["next_action"], branch_touch["notes"], branch_id, now,
            ),
        )
        moved_contacts.append(placeholder)

    conn.execute("DELETE FROM customer_contacts WHERE customer_id = ?", (branch_id,))
    conn.execute("DELETE FROM service_notes WHERE customer_id = ?", (branch_id,))

    conn.execute(
        """
        INSERT OR REPLACE INTO hidden_customers (customer_id, rolled_into, hidden_by, hidden_at)
        VALUES (?, ?, ?, ?)
        """,
        (branch_id, corporate_id, rolled_up_by, now),
    )

    conn.commit()
    conn.close()
    return jsonify({
        "status": "ok",
        "branch_id": branch_id,
        "corporate_id": corporate_id,
        "moved_contacts": moved_contacts,
    })


@crm_bp.route("/roll-up-branch/undo/<branch_id>", methods=["POST"])
@requires_auth
def undo_roll_up_branch(branch_id):
    """
    Puts a branch back in the customer list. Contacts that were moved onto
    the corporate record are left where they are — this only un-hides the
    branch, so anything moved by mistake can be deleted by hand from the
    corporate record's contact list.
    """
    conn = get_db()
    _ensure_hidden_customers_table(conn)
    conn.execute("DELETE FROM hidden_customers WHERE customer_id = ?", (str(branch_id).strip(),))
    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "branch_id": branch_id})


@crm_bp.route("/hidden-customers", methods=["OPTIONS"])
@crm_bp.route("/roll-up-branch", methods=["OPTIONS"])
@crm_bp.route("/roll-up-branch/<path:_subpath>", methods=["OPTIONS"])
def cors_preflight_roll_up_branch(_subpath=None):
    return "", 204


@crm_bp.route("/backfill-branch-links", methods=["POST"])
@requires_auth
def backfill_branch_links():
    """
    Reconnects contacts that were rolled up before source_branch_id
    existed, so their branch address can be looked up.

    Matching is by city: a branch's Aljex city is compared against the
    contact's name, which is where the roll-up put the branch label
    ("Sandy — Atlanta" vs branch 102687 in ATLANTA). Only contacts sitting
    on the corporate record that branch rolled into are considered, and
    only ones that don't already have a source_branch_id.

    Send {"commit": false} (or omit it) for a dry run that reports what it
    would do and changes nothing. Send {"commit": true} to apply.
    Unmatched contacts are listed so they can be fixed by hand — the tool
    never guesses when a label doesn't clearly match one branch.
    """
    body = request.get_json(force=True, silent=True) or {}
    commit = bool(body.get("commit"))

    conn = get_db()
    _ensure_hidden_customers_table(conn)

    rolled = conn.execute("SELECT customer_id, rolled_into FROM hidden_customers").fetchall()

    matched = []
    ambiguous = []
    unmatched = []

    # Group the branches by which corporate record they were rolled into,
    # so each contact is only ever compared against its own account's
    # branches rather than every branch in the database.
    by_corporate = {}
    for r in rolled:
        by_corporate.setdefault(r["rolled_into"], []).append(r["customer_id"])

    for corporate_id, branch_ids in by_corporate.items():
        branches = []
        for bid in branch_ids:
            row = conn.execute(
                "SELECT id, name, city, state FROM customers WHERE id = ?", (bid,)
            ).fetchone()
            if row:
                branches.append(row)

        contacts = conn.execute(
            """
            SELECT id, name, source_branch_id FROM customer_contacts
            WHERE customer_id = ? AND (source_branch_id IS NULL OR source_branch_id = '')
            """,
            (corporate_id,),
        ).fetchall()

        for ct in contacts:
            name_upper = (ct["name"] or "").upper()
            hits = [
                b for b in branches
                if (b["city"] or "").strip() and (b["city"] or "").strip().upper() in name_upper
            ]

            entry = {
                "contact_id": ct["id"],
                "contact_name": ct["name"],
                "corporate_id": corporate_id,
            }

            if len(hits) == 1:
                b = hits[0]
                entry["branch_id"] = b["id"]
                entry["branch_name"] = b["name"]
                entry["city"] = f'{b["city"]}, {b["state"]}'
                matched.append(entry)
                if commit:
                    conn.execute(
                        "UPDATE customer_contacts SET source_branch_id = ? WHERE id = ?",
                        (b["id"], ct["id"]),
                    )
            elif len(hits) > 1:
                entry["candidates"] = [
                    {"branch_id": b["id"], "city": b["city"]} for b in hits
                ]
                ambiguous.append(entry)
            else:
                unmatched.append(entry)

    if commit:
        conn.commit()
    conn.close()

    return jsonify({
        "status": "ok",
        "committed": commit,
        "matched": matched,
        "ambiguous": ambiguous,
        "unmatched": unmatched,
    })


@crm_bp.route("/backfill-branch-links", methods=["OPTIONS"])
def cors_preflight_backfill_branch_links():
    return "", 204


# ---------------------------------------------------------------------------
# Parent accounts and their locations
#
# A parent account (e.g. CINELEASE HEADQUARTERS) is the header for a group of
# customer records that are really one company with several shipping
# locations. Unlike the older roll-up (hidden_customers), a linked location
# stays a full customer of its own: it keeps its own contacts, rep, next call,
# call log and load history, and shows in every list. The parent is still a
# shipping customer in its own right too. Linking is manual only (Link to
# parent account / Unlink); nothing is grouped automatically, except the
# one-time conversion of existing roll-ups below.
#
# Rules: a location has at most one parent; a parent can't itself be a
# location; a customer that already has locations can't become a location
# (no nesting). Linking never touches rep assignments.
# ---------------------------------------------------------------------------

def _ensure_parent_links_table(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS parent_links (
            customer_id TEXT PRIMARY KEY,
            parent_id TEXT NOT NULL,
            location_label TEXT,
            linked_by TEXT,
            linked_at TEXT,
            source TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_parent_links_parent ON parent_links (parent_id)")


@crm_bp.route("/parent-links", methods=["GET"])
@requires_auth
def get_parent_links():
    """Every location -> parent link."""
    conn = get_db()
    _ensure_parent_links_table(conn)
    rows = conn.execute("SELECT * FROM parent_links ORDER BY parent_id, customer_id").fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


def _parent_link_problem(conn, customer_id, parent_id):
    """Why this link isn't allowed, or None if it is."""
    if not customer_id or not parent_id:
        return "customer_id and parent_id are both required", 400
    if customer_id == parent_id:
        return "A customer can't be its own parent", 400
    parent_is_location = conn.execute(
        "SELECT parent_id FROM parent_links WHERE customer_id = ?", (parent_id,)
    ).fetchone()
    if parent_is_location:
        return "That customer is itself a location, so it can't be a parent", 409
    existing = conn.execute(
        "SELECT parent_id FROM parent_links WHERE customer_id = ?", (customer_id,)
    ).fetchone()
    if existing:
        if existing["parent_id"] == parent_id:
            return None
        return "This customer is already a location of another parent. Unlink it first", 409
    has_locations = conn.execute(
        "SELECT 1 FROM parent_links WHERE parent_id = ? LIMIT 1", (customer_id,)
    ).fetchone()
    if has_locations:
        return "This customer has locations of its own, so it can't become a location", 409
    _ensure_hidden_customers_table(conn)
    for cid in (customer_id, parent_id):
        if conn.execute("SELECT 1 FROM hidden_customers WHERE customer_id = ?", (cid,)).fetchone():
            return f"{cid} is still rolled up (hidden). Turn roll-ups into locations first", 409
    return None


@crm_bp.route("/parent-links", methods=["POST"])
@requires_auth
def link_to_parent():
    """
    Links one customer to a parent account as a location.
    Body: {"customer_id": "101759", "parent_id": "101537",
           "location_label": "Los Angeles", "linked_by": "Bud Mealor"}
    """
    body = request.get_json(force=True, silent=True) or {}
    customer_id = str(body.get("customer_id", "")).strip()
    parent_id = str(body.get("parent_id", "")).strip()
    label = str(body.get("location_label", "")).strip()[:80]
    linked_by = str(body.get("linked_by", "")).strip()[:80]
    conn = get_db()
    _ensure_parent_links_table(conn)
    problem = _parent_link_problem(conn, customer_id, parent_id)
    if problem:
        conn.close()
        return jsonify({"error": problem[0]}), problem[1]
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        INSERT INTO parent_links (customer_id, parent_id, location_label, linked_by, linked_at, source)
        VALUES (?, ?, ?, ?, ?, 'manual')
        ON CONFLICT(customer_id) DO UPDATE SET location_label = excluded.location_label
        """,
        (customer_id, parent_id, label, linked_by, now),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM parent_links WHERE customer_id = ?", (customer_id,)).fetchone()
    conn.close()
    return jsonify(dict(row))


@crm_bp.route("/parent-links/<customer_id>/unlink", methods=["POST"])
@requires_auth
def unlink_from_parent(customer_id):
    """Removes a location's link. The customer itself, its contacts and its rep are untouched."""
    conn = get_db()
    _ensure_parent_links_table(conn)
    cur = conn.execute("DELETE FROM parent_links WHERE customer_id = ?", (str(customer_id).strip(),))
    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "customer_id": str(customer_id).strip(), "removed": cur.rowcount})


_LABEL_SEP = " \u2014 "  # " — ", what the roll-up tool appended to moved contact names


def _contact_label(name):
    name = name or ""
    if _LABEL_SEP in name:
        base, label = name.rsplit(_LABEL_SEP, 1)
        return base.strip(), label.strip()
    return name.strip(), ""


def _branch_label_candidates(row):
    out = set()
    if not row:
        return out
    nm = (row["name"] or "").upper()
    for sep in (" - ", "- ", " -", "-"):
        if sep in nm:
            out.add(nm.split(sep, 1)[1].strip())
            break
    city = (row["city"] or "").strip().upper()
    if city:
        out.add(city)
    return {x for x in out if x}


def _label_matches(label, candidates):
    lab = (label or "").strip().upper()
    if not lab:
        return False
    for cand in candidates:
        if lab == cand or lab.startswith(cand + " ") or lab.startswith(cand + ",") or cand.startswith(lab + " "):
            return True
    return False


def _clean_place(text):
    """'CARLSTADT  NJ' -> 'Carlstadt', 'ATLANTA, GA' -> 'Atlanta'."""
    t = re.sub(r"\s+", " ", (text or "").strip())
    t = re.sub(r"(,\s*|\s+)[A-Za-z]{2}$", "", t).strip(" ,")
    return t.title() if t.isupper() or t.islower() else t


def _location_label(contact_label, brow, candidates):
    """
    Name a converted branch. The label the roll-up put on its contact wins
    when it agrees with the branch's own Aljex record (Atlanta vs CINELEASE -
    ATL); otherwise the branch's name suffix, then its city.
    """
    city = _clean_place((brow or {}).get("city", "") if brow else "")
    lab = _clean_place(contact_label)
    if lab:
        up = lab.upper()
        if any(up.startswith(c) or c.startswith(up) for c in candidates if len(c) >= 3):
            return lab
    if brow:
        nm = (brow.get("name") or "").upper()
        m = re.search(r"-\s*(.+)$", nm)
        if m:
            suffix = _clean_place(m.group(1))
            if len(suffix) > 3:
                return suffix
    return city or lab


def _customer_row(conn, cid):
    """The customer's Aljex record (name/city/state), from the stored webhook data."""
    try:
        row = conn.execute(
            "SELECT data_json FROM aljex_records WHERE table_name = 'customers' AND record_id = ?", (cid,)
        ).fetchone()
    except Exception:
        return None
    if not row:
        return None
    try:
        data = json.loads(row["data_json"]) or {}
    except (TypeError, ValueError):
        return None
    return {"id": cid, "name": data.get("name") or "", "city": data.get("city") or "", "state": data.get("state") or ""}


def _migrate_rollups(conn, commit):
    """
    Turns every hidden roll-up branch back into its own customer, linked to
    the account it was rolled into. Safe to run again: a branch that has
    already been converted has no hidden_customers row left, its contacts
    already sit on the branch, and the link already exists, so nothing is
    added twice.

    For each branch:
      * contacts the roll-up copied onto the parent come back to the branch.
        Matched by source_branch_id, or for older roll-ups by the " — Label"
        the roll-up put on the name (only when it matches exactly one branch).
        Moved the same way /fix-customer-id moves rows: only customer_id
        changes, so each contact keeps its id, dates and updated_at. The
        " — Label" suffix is taken back off the name. The parent's own main
        contact is never moved; it's reported instead.
      * the branch gets its own touch tracking back (service_notes) from its
        freshest contact, so it can show up in Calls Due / Overdue / My Day.
      * a parent_links row is written (linked_by / linked_at = who rolled it
        up and when), then the hidden_customers row is removed.
    Rep assignments are never touched.
    """
    _ensure_hidden_customers_table(conn)
    _ensure_parent_links_table(conn)
    hidden = conn.execute(
        "SELECT * FROM hidden_customers ORDER BY rolled_into, customer_id"
    ).fetchall()
    by_parent = {}
    for h in hidden:
        by_parent.setdefault(str(h["rolled_into"]), []).append(h)

    report = {"committed": bool(commit), "parents": [], "kept_on_parent": [], "unmatched_labelled": []}
    for parent_id, rows in by_parent.items():
        branch_ids = [str(h["customer_id"]) for h in rows]
        branch_rows = {bid: _customer_row(conn, bid) for bid in branch_ids}
        cands = {bid: _branch_label_candidates(branch_rows[bid]) for bid in branch_ids}
        parent_contacts = conn.execute(
            "SELECT * FROM customer_contacts WHERE customer_id = ? ORDER BY id", (parent_id,)
        ).fetchall()

        moves = {bid: [] for bid in branch_ids}
        labels = {bid: "" for bid in branch_ids}
        for ct in parent_contacts:
            base, label = _contact_label(ct["name"])
            target = None
            src = str(ct["source_branch_id"] or "").strip()
            if src in moves:
                target = src
            elif label:
                hits = [bid for bid in branch_ids if _label_matches(label, cands[bid])]
                if len(hits) == 1:
                    target = hits[0]
                else:
                    report["unmatched_labelled"].append(
                        {"parent_id": parent_id, "contact_id": ct["id"], "name": ct["name"], "candidates": hits}
                    )
            if not target:
                continue
            if ct["is_primary"]:
                report["kept_on_parent"].append(
                    {"parent_id": parent_id, "branch_id": target, "contact_id": ct["id"], "name": ct["name"],
                     "why": "it is the parent's main contact"}
                )
                continue
            moves[target].append((ct, base if label else (ct["name"] or "").strip()))
            if label and not labels[target]:
                labels[target] = label

        parent_report = {"parent_id": parent_id, "locations": []}
        for h in rows:
            bid = str(h["customer_id"])
            brow = branch_rows[bid]
            label = _location_label(labels[bid], brow, cands[bid])
            existing_names = {
                (r["name"] or "").strip().upper()
                for r in conn.execute("SELECT name FROM customer_contacts WHERE customer_id = ?", (bid,)).fetchall()
            }
            has_primary = conn.execute(
                "SELECT 1 FROM customer_contacts WHERE customer_id = ? AND is_primary = 1", (bid,)
            ).fetchone() is not None
            moved, dropped_dupes = [], []
            for ct, clean in moves[bid]:
                if clean.upper() in existing_names and clean:
                    # Same person is already on the branch: don't make a second copy.
                    dropped_dupes.append(ct["id"])
                    if commit:
                        conn.execute("DELETE FROM customer_contacts WHERE id = ?", (ct["id"],))
                    continue
                make_primary = 0 if has_primary else 1
                has_primary = True
                if commit:
                    conn.execute(
                        "UPDATE customer_contacts SET customer_id = ?, name = ?, is_primary = ?, source_branch_id = NULL WHERE id = ?",
                        (bid, clean, make_primary, ct["id"]),
                    )
                existing_names.add(clean.upper())
                moved.append({"contact_id": ct["id"], "name": clean})

            # Branch touch tracking: fill from the freshest moved contact.
            fresh = None
            for ct, _clean in moves[bid]:
                if ct["last_touched"] and (fresh is None or str(ct["last_touched"]) > str(fresh["last_touched"])):
                    fresh = ct
            note_action = None
            if fresh is not None:
                note = conn.execute("SELECT * FROM service_notes WHERE customer_id = ?", (bid,)).fetchone()
                if note is None:
                    note_action = "created"
                    if commit:
                        conn.execute(
                            """
                            INSERT INTO service_notes (customer_id, last_touched, next_touch_date, next_action, notes, updated_at)
                            VALUES (?, ?, ?, ?, '', ?)
                            """,
                            (bid, fresh["last_touched"], fresh["next_touch_date"] or "", fresh["next_action"] or "",
                             fresh["updated_at"] or h["hidden_at"]),
                        )
                elif str(fresh["last_touched"]) > str(note["last_touched"] or ""):
                    note_action = "updated"
                    if commit:
                        conn.execute(
                            """
                            UPDATE service_notes SET last_touched = ?,
                                next_touch_date = COALESCE(NULLIF(?, ''), next_touch_date),
                                next_action = COALESCE(NULLIF(?, ''), next_action),
                                updated_at = ?
                            WHERE customer_id = ?
                            """,
                            (fresh["last_touched"], fresh["next_touch_date"] or "", fresh["next_action"] or "",
                             fresh["updated_at"] or note["updated_at"], bid),
                        )

            if commit:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO parent_links (customer_id, parent_id, location_label, linked_by, linked_at, source)
                    VALUES (?, ?, ?, ?, ?, 'rollup')
                    """,
                    (bid, parent_id, label, h["hidden_by"] or "", h["hidden_at"] or ""),
                )
                conn.execute("DELETE FROM hidden_customers WHERE customer_id = ?", (bid,))
            parent_report["locations"].append({
                "branch_id": bid, "label": label, "moved_contacts": moved,
                "duplicates_removed": dropped_dupes, "touch_tracking": note_action,
            })
        report["parents"].append(parent_report)
    if commit:
        conn.commit()
    report["branches"] = sum(len(p["locations"]) for p in report["parents"])
    return report


@crm_bp.route("/parent-links/migrate-rollups", methods=["POST"])
@requires_auth
def migrate_rollups_to_locations():
    """
    One-time (but repeatable) conversion of roll-ups into linked locations.
    {"commit": false} or no body = dry run that changes nothing.
    {"commit": true} = apply.
    """
    body = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    try:
        report = _migrate_rollups(conn, bool(body.get("commit")))
    finally:
        conn.close()
    return jsonify(report)


@crm_bp.route("/parent-links", methods=["OPTIONS"])
@crm_bp.route("/parent-links/<path:_subpath>", methods=["OPTIONS"])
def cors_preflight_parent_links(_subpath=None):
    return "", 204


@crm_bp.route("/crm", methods=["GET"])
def serve_crm_page():
    """
    Serves the CRM front end from the repo so everyone loads the same
    build. Before this, index.html was passed around as a downloaded file,
    which meant each person's copy drifted and every UI change meant
    hunting through a Downloads folder for the newest one.

    Deliberately not behind @requires_auth: the page itself is just markup,
    and it prompts for the username and password on load before it can
    fetch anything. Every endpoint it calls is still authenticated, so an
    unauthenticated visitor gets an empty shell and nothing else.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    try:
        with open(os.path.join(here, "index.html"), "r", encoding="utf-8") as fh:
            html = fh.read()
    except FileNotFoundError:
        return Response(
            "index.html isn't deployed yet — it needs to be committed to the "
            "repo alongside crm.py.",
            404,
            {"Content-Type": "text/plain"},
        )
    # No-store so a redeploy is picked up on the next refresh rather than
    # people sitting on a cached copy of an older build — the exact problem
    # this route exists to solve.
    return Response(html, 200, {
        "Content-Type": "text/html; charset=utf-8",
        "Cache-Control": "no-store, max-age=0",
    })


def _ensure_note_history_table(conn):
    """
    Creates the note history table on first use, and seeds it once from
    whatever is already in service_notes.notes.

    Before this, a customer had a single notes field that each save
    overwrote, so there was no record of what was said on an earlier call.
    That field stays exactly as it is — it's the standing summary of where
    an account stands. This table is the separate append-only log beside
    it: one row per call logged, never edited, never overwritten.

    The seed matters because the old field is all the history that exists
    for most customers. Each non-empty one becomes that customer's first
    entry, dated from when it was last updated, so nothing a rep typed
    disappears the day this ships. It runs once, guarded by app_meta.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS customer_note_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id TEXT NOT NULL,
            note TEXT,
            created_by TEXT,
            created_at TEXT
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_note_history_customer ON customer_note_history (customer_id)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS app_meta (
            key TEXT PRIMARY KEY,
            value TEXT
        )
        """
    )

    seeded = conn.execute(
        "SELECT value FROM app_meta WHERE key = 'note_history_seeded'"
    ).fetchone()
    if seeded:
        return

    existing = conn.execute(
        """
        SELECT customer_id, notes, updated_at FROM service_notes
        WHERE notes IS NOT NULL AND TRIM(notes) != ''
        """
    ).fetchall()
    for row in existing:
        conn.execute(
            """
            INSERT INTO customer_note_history (customer_id, note, created_by, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (
                row["customer_id"],
                row["notes"],
                "",
                row["updated_at"] or datetime.now(timezone.utc).isoformat(),
            ),
        )
    conn.execute(
        "INSERT INTO app_meta (key, value) VALUES ('note_history_seeded', '1')"
    )


@crm_bp.route("/note-history", methods=["GET"])
@requires_auth
def get_all_note_history():
    """
    Returns every logged note across every customer, newest first. The
    whole set comes back in one call because the front end already loads
    its other tables this way and keeps them in memory.
    """
    conn = get_db()
    _ensure_note_history_table(conn)
    conn.commit()
    rows = conn.execute(
        "SELECT * FROM customer_note_history ORDER BY created_at DESC, id DESC"
    ).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@crm_bp.route("/note-history/<customer_id>", methods=["POST"])
@requires_auth
def add_note_history(customer_id):
    """
    Appends one entry to a customer's log. Nothing here ever updates or
    deletes an existing row — that's the point of the table.

    Expects JSON body:
        {"note": "Called Sandy, 3 loads out of Canton", "created_by": "Bud Mealor"}

    An empty note is allowed and stored as an empty string: logging a call
    where nothing was said is still a record that the call happened, and
    forcing a rep to invent text would make the log less honest, not more.
    """
    body = request.get_json(force=True, silent=True) or {}
    note = str(body.get("note", "")).strip()
    created_by = str(body.get("created_by", "")).strip()

    conn = get_db()
    _ensure_note_history_table(conn)
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        """
        INSERT INTO customer_note_history (customer_id, note, created_by, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (str(customer_id).strip(), note, created_by, now),
    )
    new_id = cur.lastrowid
    conn.commit()
    row = conn.execute(
        "SELECT * FROM customer_note_history WHERE id = ?", (new_id,)
    ).fetchone()
    conn.close()
    return jsonify(dict(row))


# How long after logging a call the "Undo" link can take it back. Past this
# window the entry is part of the permanent log and stays.
NOTE_HISTORY_UNDO_WINDOW = timedelta(minutes=15)


@crm_bp.route("/note-history/<customer_id>/<int:entry_id>/undo", methods=["POST"])
@requires_auth
def undo_note_history(customer_id, entry_id):
    """
    Takes back a call that was JUST logged by mistake (the Undo button right
    after Log call). Only the one entry, only for this customer, and only
    within NOTE_HISTORY_UNDO_WINDOW of when it was written. Older entries
    can't be touched — the log stays append-only for anything that has
    settled.
    """
    conn = get_db()
    _ensure_note_history_table(conn)
    row = conn.execute(
        "SELECT * FROM customer_note_history WHERE id = ? AND customer_id = ?",
        (entry_id, str(customer_id).strip()),
    ).fetchone()
    if not row:
        conn.close()
        return jsonify({"error": "not found"}), 404
    try:
        created = datetime.fromisoformat(str(row["created_at"]))
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
    except ValueError:
        conn.close()
        return jsonify({"error": "entry has no usable timestamp"}), 409
    if datetime.now(timezone.utc) - created > NOTE_HISTORY_UNDO_WINDOW:
        conn.close()
        return jsonify({"error": "too old to undo"}), 409
    conn.execute("DELETE FROM customer_note_history WHERE id = ?", (entry_id,))
    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "undone": dict(row)})


@crm_bp.route("/note-history", methods=["OPTIONS"])
@crm_bp.route("/note-history/<path:_subpath>", methods=["OPTIONS"])
def cors_preflight_note_history(_subpath=None):
    return "", 204


# ---------------------------------------------------------------------
# Possible duplicate customers (a warning only; nothing is ever merged)
# ---------------------------------------------------------------------
import json as _json
import re as _re

_NAME_NOISE = {
    "INC", "INCORPORATED", "LLC", "LLP", "LP", "LTD", "LIMITED", "CORP", "CORPORATION",
    "CO", "COMPANY", "THE", "PLLC", "PC",
}
_ADDR_WORDS = {
    "STREET": "ST", "AVENUE": "AVE", "ROAD": "RD", "DRIVE": "DR", "BOULEVARD": "BLVD",
    "HIGHWAY": "HWY", "LANE": "LN", "COURT": "CT", "PARKWAY": "PKWY", "SUITE": "STE",
    "NORTH": "N", "SOUTH": "S", "EAST": "E", "WEST": "W", "PLACE": "PL", "CIRCLE": "CIR",
}


def normalize_customer_name(name):
    """'Acme Foods, Inc.' and 'ACME FOODS INC' both become 'ACME FOODS'."""
    s = str(name or "").upper().replace("&", " AND ")
    words = [w for w in _re.sub(r"[^A-Z0-9]+", " ", s).split() if w not in _NAME_NOISE]
    return " ".join(words)


def normalize_customer_address(address1, city, state):
    """Street + city + state, with common spellings made the same. '' if no street."""
    street = str(address1 or "").upper()
    words = [_ADDR_WORDS.get(w, w) for w in _re.sub(r"[^A-Z0-9]+", " ", street).split()]
    street = " ".join(words)
    city = " ".join(_re.sub(r"[^A-Z0-9]+", " ", str(city or "").upper()).split())
    state = " ".join(_re.sub(r"[^A-Z0-9]+", " ", str(state or "").upper()).split())
    if not street or not city or not state:
        return ""
    # A PO box is often shared by unrelated companies (a payer's mailbox), so it
    # says nothing about two records being the same customer.
    if _re.match(r"^(PO|P O|POST OFFICE) BOX\b", street) or street.startswith("BOX "):
        return ""
    return f"{street}|{city}|{state}"


def _customer_summary(rec, received_at=""):
    return {
        "id": str(rec.get("id", "")).strip(),
        "name": rec.get("name", ""),
        "address1": rec.get("address1", ""),
        "city": rec.get("city", ""),
        "state": rec.get("state", ""),
        "received_at": received_at,
    }


def _load_visible_customers(conn):
    """Every Aljex customer record except branches already rolled up under a corporate account."""
    _ensure_hidden_customers_table(conn)
    hidden = {r["customer_id"] for r in conn.execute("SELECT customer_id FROM hidden_customers").fetchall()}
    out = []
    rows = conn.execute(
        "SELECT record_id, data_json, received_at FROM aljex_records WHERE table_name = 'customers'"
    ).fetchall()
    for r in rows:
        try:
            rec = _json.loads(r["data_json"])
        except ValueError:
            continue
        cid = str(rec.get("id") or r["record_id"]).strip()
        if not cid or cid in hidden:
            continue
        rec["id"] = cid
        out.append(_customer_summary(rec, r["received_at"] or ""))
    return out


def _place_key(c):
    city = " ".join(_re.sub(r"[^A-Z0-9]+", " ", str(c["city"] or "").upper()).split())
    state = " ".join(_re.sub(r"[^A-Z0-9]+", " ", str(c["state"] or "").upper()).split())
    return f"{city}|{state}" if city and state else ""


def find_duplicate_groups(customers):
    """
    Finds records that look like the same customer entered twice.

    Likely duplicates ("tier": "likely"):
      - same normalized name in the same city and state ("name_city")
      - same street address in the same city and state ("address")
    Records sharing a name but sitting in different places are listed apart
    ("tier": "branches", reason "name") because those are usually separate
    branches of one company, not mistakes.

    Each group is one shared key, so an unrelated company that happens to share
    an address never pulls other groups into it. Groups with exactly the same
    records are combined and keep every reason. Biggest first, likely ones first.
    """
    by_name, by_name_place, by_addr = {}, {}, {}
    for c in customers:
        n = normalize_customer_name(c["name"])
        if n:
            by_name.setdefault(n, []).append(c)
            place = _place_key(c)
            if place:
                by_name_place.setdefault((n, place), []).append(c)
        a = normalize_customer_address(c["address1"], c["city"], c["state"])
        if a:
            by_addr.setdefault(a, []).append(c)

    merged = {}  # frozenset(ids) -> {"reasons": set, "customers": [...]}

    def add(reason, recs):
        if len(recs) < 2:
            return
        key = frozenset(r["id"] for r in recs)
        g = merged.setdefault(key, {"reasons": set(), "customers": sorted(recs, key=lambda r: r["id"])})
        g["reasons"].add(reason)

    for recs in by_name_place.values():
        add("name_city", recs)
    for recs in by_addr.values():
        add("address", recs)
    for recs in by_name.values():
        if len({_place_key(r) for r in recs}) > 1:
            add("name", recs)

    out = []
    for g in merged.values():
        reasons = sorted(g["reasons"])
        out.append({
            "reasons": reasons,
            "tier": "likely" if set(reasons) & {"name_city", "address"} else "branches",
            "customers": g["customers"],
        })
    out.sort(key=lambda g: (g["tier"] != "likely", -len(g["customers"]), str(g["customers"][0]["name"]).upper()))
    return out


@crm_bp.route("/customer-duplicates", methods=["GET"])
@requires_auth
def get_customer_duplicates():
    """Possible duplicate customers, in groups. A warning list only; nothing is merged or changed."""
    conn = get_db()
    customers = _load_visible_customers(conn)
    conn.close()
    groups = find_duplicate_groups(customers)
    likely = sum(1 for g in groups if g["tier"] == "likely")
    return jsonify({"count": likely, "branch_name_count": len(groups) - likely, "groups": groups})


@crm_bp.route("/customer-duplicates/check", methods=["POST"])
@requires_auth
def check_customer_duplicates():
    """
    Warns when a customer record being added or edited matches one that already
    exists ("duplicate" is true for the same name in the same city, or the same
    street address; a same name in another city is only listed). Body: {"id": "...", "name": "...", "address1": "...", "city": "...", "state": "..."}.
    The record's own id is left out of the matches. Nothing is saved.
    """
    body = request.get_json(force=True, silent=True) or {}
    own_id = str(body.get("id", "")).strip()
    name = normalize_customer_name(body.get("name"))
    addr = normalize_customer_address(body.get("address1"), body.get("city"), body.get("state"))
    conn = get_db()
    customers = _load_visible_customers(conn)
    conn.close()
    place = _place_key({"city": body.get("city"), "state": body.get("state")})
    matches = []
    for c in customers:
        if own_id and c["id"] == own_id:
            continue
        why = []
        if name and normalize_customer_name(c["name"]) == name:
            why.append("name_city" if place and _place_key(c) == place else "name")
        if addr and normalize_customer_address(c["address1"], c["city"], c["state"]) == addr:
            why.append("address")
        if why:
            matches.append(dict(c, reasons=why))
    likely = [m for m in matches if set(m["reasons"]) & {"name_city", "address"}]
    return jsonify({"duplicate": bool(likely), "matches": matches})


@crm_bp.route("/customer-duplicates", methods=["OPTIONS"])
@crm_bp.route("/customer-duplicates/<path:_subpath>", methods=["OPTIONS"])
def cors_preflight_customer_duplicates(_subpath=None):
    return ("", 204)
