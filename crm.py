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
        _ensure_contact_deletions_table(conn)
        row = conn.execute(
            "SELECT * FROM customer_contacts WHERE id = ? AND customer_id = ?",
            (contact_id, customer_id),
        ).fetchone()
        if row:
            conn.execute(
                """
                INSERT INTO contact_deletions (customer_id, contact_id, name, phone, email, source, deleted_by, deleted_at)
                VALUES (?, ?, ?, ?, ?, 'crm', ?, ?)
                """,
                (customer_id, row["id"], row["name"], row["phone"], row["email"],
                 str(body.get("deleted_by", "")).strip()[:80], now),
            )
        conn.execute(
            "DELETE FROM customer_contacts WHERE id = ? AND customer_id = ?",
            (contact_id, customer_id),
        )
        conn.commit()
        conn.close()
        return jsonify({"status": "ok", "deleted": 1 if row else 0})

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


def _ensure_contact_deletions_table(conn):
    """Log of contacts deleted in the CRM (Gene, 12/10 12:35 PM: "I also need a
    way to delete contacts if needed"). Keeps who deleted which contact and when,
    and is what stops a deleted contact from coming back: the bulk import skips
    a contact that matches a logged deletion, and the customer page hides the
    read-only "From Aljex" contact when it matches one."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS contact_deletions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id TEXT NOT NULL,
            contact_id INTEGER,
            name TEXT,
            phone TEXT,
            email TEXT,
            source TEXT,
            deleted_by TEXT,
            deleted_at TEXT
        )
        """
    )


def _contact_key(name, phone, email):
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return (str(name or "").strip().upper(), digits, str(email or "").strip().lower())


@crm_bp.route("/contact-deletions", methods=["GET"])
@requires_auth
def get_contact_deletions():
    conn = get_db()
    _ensure_contact_deletions_table(conn)
    rows = conn.execute("SELECT * FROM contact_deletions ORDER BY id").fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@crm_bp.route("/contact-deletions", methods=["POST"])
@requires_auth
def log_aljex_contact_deletion():
    """Hides the read-only contact that comes from the Aljex customer record
    (shown as "From Aljex" when the customer has no CRM contacts). Nothing in
    Aljex changes. Body: {"customer_id", "name", "phone", "email", "deleted_by"}."""
    body = request.get_json(force=True, silent=True) or {}
    customer_id = str(body.get("customer_id", "")).strip()
    if not customer_id:
        return jsonify({"error": "customer_id is required"}), 400
    conn = get_db()
    _ensure_contact_deletions_table(conn)
    conn.execute(
        """
        INSERT INTO contact_deletions (customer_id, contact_id, name, phone, email, source, deleted_by, deleted_at)
        VALUES (?, NULL, ?, ?, ?, 'aljex', ?, ?)
        """,
        (customer_id, body.get("name", ""), body.get("phone", ""), body.get("email", ""),
         str(body.get("deleted_by", "")).strip()[:80], datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "customer_id": customer_id})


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
            _ensure_contact_deletions_table(conn)
            deleted_keys = {
                _contact_key(d["name"], d["phone"], d["email"])
                for d in conn.execute(
                    "SELECT name, phone, email FROM contact_deletions WHERE customer_id = ?", (customer_id,)
                ).fetchall()
            }
            for contact in rec.get("contacts", []):
                if _contact_key(contact.get("name"), contact.get("phone"), contact.get("email")) in deleted_keys:
                    continue  # deleted in the CRM on purpose; don't bring it back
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
# (The old roll-up tool and its one-time conversion were removed in Dec 2026 once no roll-ups were left.)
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


@crm_bp.route("/parent-links/<customer_id>/move", methods=["POST"])
@requires_auth
def move_location(customer_id):
    """
    Moves a location to a different parent in one step (instead of Unlink,
    then Link). Body: {"parent_id": "...", "location_label": "...", "linked_by": "..."}.
    The usual rules apply to the new parent. Rep assignments are never touched.
    """
    cid = str(customer_id).strip()
    body = request.get_json(force=True, silent=True) or {}
    new_parent = str(body.get("parent_id", "")).strip()
    conn = get_db()
    _ensure_parent_links_table(conn)
    cur = conn.execute("SELECT * FROM parent_links WHERE customer_id = ?", (cid,)).fetchone()
    if not cur:
        conn.close()
        return jsonify({"error": "This customer isn't a location of any parent"}), 404
    if new_parent == cur["parent_id"]:
        conn.close()
        return jsonify({"error": "It's already a location of that parent"}), 409
    conn.execute("DELETE FROM parent_links WHERE customer_id = ?", (cid,))
    problem = _parent_link_problem(conn, cid, new_parent)
    if problem:
        conn.rollback()
        conn.close()
        return jsonify({"error": problem[0]}), problem[1]
    label = str(body.get("location_label", cur["location_label"] or "")).strip()[:80]
    linked_by = str(body.get("linked_by", "")).strip()[:80]
    conn.execute(
        """
        INSERT INTO parent_links (customer_id, parent_id, location_label, linked_by, linked_at, source)
        VALUES (?, ?, ?, ?, ?, 'manual')
        """,
        (cid, new_parent, label, linked_by, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM parent_links WHERE customer_id = ?", (cid,)).fetchone()
    conn.close()
    return jsonify(dict(row))


@crm_bp.route("/parent-links/<customer_id>/promote", methods=["POST"])
@requires_auth
def promote_location(customer_id):
    """
    "Make this its own parent": the location becomes the parent of the group.
    Every other location of the old parent moves under it, and the old parent
    becomes one of its locations. Body: {"old_parent_label": "...", "linked_by": "..."}.
    Contacts, reps, notes and loads are untouched; only parent_links changes.
    """
    cid = str(customer_id).strip()
    body = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    _ensure_parent_links_table(conn)
    cur = conn.execute("SELECT * FROM parent_links WHERE customer_id = ?", (cid,)).fetchone()
    if not cur:
        conn.close()
        return jsonify({"error": "This customer isn't a location of any parent"}), 404
    old_parent = cur["parent_id"]
    linked_by = str(body.get("linked_by", "")).strip()[:80]
    label = str(body.get("old_parent_label", "")).strip()[:80]
    now = datetime.now(timezone.utc).isoformat()
    conn.execute("DELETE FROM parent_links WHERE customer_id = ?", (cid,))
    conn.execute("UPDATE parent_links SET parent_id = ? WHERE parent_id = ?", (cid, old_parent))
    conn.execute(
        """
        INSERT INTO parent_links (customer_id, parent_id, location_label, linked_by, linked_at, source)
        VALUES (?, ?, ?, ?, ?, 'manual')
        """,
        (old_parent, cid, label, linked_by, now),
    )
    conn.commit()
    rows = conn.execute("SELECT * FROM parent_links WHERE parent_id = ? ORDER BY customer_id", (cid,)).fetchall()
    conn.close()
    return jsonify({"status": "ok", "parent_id": cid, "locations": [dict(r) for r in rows]})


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
