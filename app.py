"""
Aljex Live Sync Listener
-------------------------
This small web app receives real-time data updates from Aljex (via their
Live Sync feature) and saves them into a simple database so other tools
(like a CRM or dashboard) can read from it later.

How it works:
- Aljex sends an HTTP POST request every time a record is created,
  updated, or deleted in Aljex.
- This app checks that the request is actually from Aljex (using a
  username/password you set), reads the data, and saves it.
- You can see a simple status page at "/" to confirm it's running.
"""

import logging
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from functools import wraps

import requests
from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, request, jsonify, Response

from claude_routine import fire_routine
from crm import crm_bp, init_crm_db
from graph_auth import get_graph_token
from graph_subscription import TARGET_MAILBOX, create_subscription, ensure_subscription_fresh, get_subscription_state

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

app = Flask(__name__)
app.register_blueprint(crm_bp)


@app.after_request
def add_cors_headers(response):
    # Allows a dashboard webpage (on a different address) to read data
    # from this listener. Only GET/POST requests to /records/... and
    # /notes/... are affected; this does not weaken password protection.
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
    return response


@app.route("/records/<path:_subpath>", methods=["OPTIONS"])
def cors_preflight_records(_subpath):
    return "", 204


@app.route("/notes", methods=["OPTIONS"])
@app.route("/notes/<path:_subpath>", methods=["OPTIONS"])
def cors_preflight_notes(_subpath=None):
    return "", 204


@app.route("/aljex-webhook", methods=["OPTIONS"])
def cors_preflight_webhook():
    return "", 204


@app.route("/bulk-import/<path:_subpath>", methods=["OPTIONS"])
def cors_preflight_bulk_import(_subpath):
    return "", 204

# ---------------------------------------------------------------------
# Configuration - these come from Environment Variables you set in Render
# (Render dashboard > your service > Environment tab)
# ---------------------------------------------------------------------
SYNC_USERNAME = os.environ.get("SYNC_USERNAME", "changeme")
SYNC_PASSWORD = os.environ.get("SYNC_PASSWORD", "changeme")
DATABASE_PATH = os.environ.get("DATABASE_PATH", "aljex_data.db")
GRAPH_CLIENT_STATE = os.environ.get("GRAPH_CLIENT_STATE", "")


# ---------------------------------------------------------------------
# Database setup
# ---------------------------------------------------------------------
def get_db():
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS aljex_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            table_name TEXT NOT NULL,
            record_id TEXT NOT NULL,
            action TEXT NOT NULL,
            data_json TEXT NOT NULL,
            received_at TEXT NOT NULL,
            UNIQUE(table_name, record_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rep_notes (
            customer_id TEXT PRIMARY KEY,
            tier TEXT,
            last_touched TEXT,
            next_touch_date TEXT,
            next_action TEXT,
            notes TEXT,
            commission_expiration TEXT,
            updated_at TEXT
        )
        """
    )

    # Safety net: if rep_notes already existed from before commission_expiration
    # was added, the CREATE TABLE above won't retroactively add the column.
    # This adds it if missing, without touching any existing data.
    existing_columns = [row["name"] for row in conn.execute("PRAGMA table_info(rep_notes)").fetchall()]
    if "commission_expiration" not in existing_columns:
        conn.execute("ALTER TABLE rep_notes ADD COLUMN commission_expiration TEXT")

    # leads_status, deleted_leads, manual_leads, lead_quotes, app_meta,
    # customer_assignments, service_assignments, service_notes, and
    # customer_contacts all live in crm.py now (see init_crm_db(), called
    # alongside this function at the bottom of this file) - not here.

    # Used by graph_subscription.py to track the Microsoft Graph change
    # notification subscription that powers the real-time carrier-email
    # trigger. graph_subscription.py reads/writes this via db.py's own
    # get_db() (a separate connection helper to the same database file,
    # kept there to avoid an import cycle with this module) - db.py's own
    # init_db() isn't what runs at startup here, so this table is created
    # here instead to make sure it actually exists.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS graph_subscription (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            subscription_id TEXT,
            expiration_datetime TEXT,
            last_checked_at TEXT,
            last_status TEXT,
            last_error TEXT
        )
        """
    )

    # Rolling history of raw Aljex spots sync events (see _record_sync_event).
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS aljex_sync_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            table_name TEXT NOT NULL,
            raw_action TEXT,
            action TEXT,
            record_id TEXT,
            fields_json TEXT,
            received_at TEXT NOT NULL
        )
        """
    )

    # Microsoft Graph is documented to sometimes deliver the same change
    # notification more than once. message_id is the primary key so a
    # second INSERT for the same message fails - see _mark_seen_once().
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS graph_webhook_seen (
            message_id TEXT PRIMARY KEY,
            first_seen_at TEXT NOT NULL
        )
        """
    )

    # This is a live dispatch inbox - staff read/move/delete new mail within
    # seconds, well before a real-time-triggered routine run can spin up and
    # look the message up itself. So the webhook captures the message's
    # content immediately (see _fetch_and_cache_message()) and this table
    # holds that snapshot, keyed by message_id, for the routine to use
    # directly instead of racing staff to a live mailbox lookup.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS graph_message_cache (
            message_id TEXT PRIMARY KEY,
            sender_name TEXT,
            sender_address TEXT,
            subject TEXT,
            body_content_type TEXT,
            body_content TEXT,
            received_datetime TEXT,
            is_read INTEGER,
            fetched_at TEXT NOT NULL
        )
        """
    )

    conn.commit()
    conn.close()


# ---------------------------------------------------------------------
# Simple username/password protection
# (Basic Auth - this matches the "username and password" Aljex asks for)
# ---------------------------------------------------------------------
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



# ---------------------------------------------------------------------
# Aljex Live Sync helpers (action / record key normalization)
# ---------------------------------------------------------------------
DELETE_ACTIONS = {"delete", "deleted", "del", "d", "remove", "removed"}

# Field that identifies a record, per Aljex table. Loads, customers etc. use
# "id"; the spots table uses "spot_number" (it has no "id" of its own on
# insert/update, so a delete that carried some other "id" used to be looked up
# under the wrong key and never matched the stored spot).
RECORD_KEY_FIELDS = {"spots": ("spot_number", "spot_no", "spot", "id")}
DEFAULT_RECORD_KEY_FIELDS = ("id", "spot_number")

SYNC_EVENT_HISTORY = 500


def normalize_sync_action(raw):
    """
    Aljex documents insert/update/delete, but the value was compared
    case-sensitively against "delete" - "Delete"/"DELETE"/" delete" etc.
    would have been stored as if it were an update, leaving the record (and,
    for spots, the open-loads feed row) in place forever.
    """
    if raw is None:
        return ""
    action = str(raw).strip().lower()
    if action in DELETE_ACTIONS:
        return "delete"
    return action


def sync_record_id(table_name, fields):
    """Returns the stored record key for one Aljex sync payload ('' if none)."""
    keys = RECORD_KEY_FIELDS.get(str(table_name).strip().lower(), DEFAULT_RECORD_KEY_FIELDS)
    for key in keys:
        value = fields.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _record_sync_event(conn, table_name, raw_action, action, record_id, fields):
    """Keeps a small rolling history of spots sync events for troubleshooting."""
    if str(table_name).lower() != "spots":
        return
    import json

    conn.execute(
        "INSERT INTO aljex_sync_events (table_name, raw_action, action, record_id, fields_json, received_at) VALUES (?, ?, ?, ?, ?, ?)",
        (
            table_name,
            "" if raw_action is None else str(raw_action),
            action,
            record_id,
            json.dumps(fields),
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    conn.execute(
        "DELETE FROM aljex_sync_events WHERE id NOT IN (SELECT id FROM aljex_sync_events ORDER BY id DESC LIMIT ?)",
        (SYNC_EVENT_HISTORY,),
    )

# ---------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------
@app.route("/", methods=["GET"])
def status():
    """Simple status page so you can confirm the listener is alive."""
    conn = get_db()
    count = conn.execute("SELECT COUNT(*) as c FROM aljex_records").fetchone()["c"]
    conn.close()
    return jsonify(
        {
            "status": "running",
            "records_stored": count,
            "message": "Aljex Live Sync listener is up and waiting for data.",
        }
    )


@app.route("/aljex-webhook", methods=["POST"])
@requires_auth
def aljex_webhook():
    """
    This is the address you give to Aljex for Live Sync.
    It receives one record at a time as form data, e.g.:
        web_sync_table_name=loads
        web_sync_action=update
        id=12345
        ...other fields...
    """
    form = request.form.to_dict()

    table_name = (form.pop("web_sync_table_name", None) or "").strip()
    raw_action = form.pop("web_sync_action", None)
    action = normalize_sync_action(raw_action)

    if not table_name or not action:
        return jsonify({"error": "Missing required sync parameters"}), 400

    record_id = sync_record_id(table_name, form)

    import json

    # Spots are short-lived and have had trouble leaving the open-loads feed
    # (Aljex deletes them or turns them into real loads, and the feed kept
    # showing them). Log every spots event's action and field NAMES (never
    # values) so the real shape of Aljex's delete/update payloads is visible
    # in the Render logs, and keep a small rolling history in
    # aljex_sync_events (see /sync-events) for the same reason.
    if table_name.lower() == "spots":
        app.logger.info(
            "Aljex spots sync: action=%r (raw %r) record_id=%r fields=%s",
            action,
            raw_action,
            record_id,
            sorted(form.keys()),
        )

    conn = get_db()
    _record_sync_event(conn, table_name, raw_action, action, record_id, form)

    if action == "delete":
        if not record_id:
            app.logger.warning(
                "Aljex delete for table=%s had no usable record key - nothing deleted. fields=%s",
                table_name,
                sorted(form.keys()),
            )
        else:
            deleted = conn.execute(
                "DELETE FROM aljex_records WHERE table_name = ? AND record_id = ?",
                (table_name, record_id),
            ).rowcount
            if not deleted:
                app.logger.warning(
                    "Aljex delete for table=%s record_id=%r matched no stored record.",
                    table_name,
                    record_id,
                )
    elif not record_id:
        # Previously stored under a blank record_id, where every keyless
        # record overwrote the last one. Nothing useful can be keyed off it.
        app.logger.warning(
            "Aljex %s for table=%s had no usable record key - not stored. fields=%s",
            action,
            table_name,
            sorted(form.keys()),
        )
    else:
        conn.execute(
            """
            INSERT INTO aljex_records (table_name, record_id, action, data_json, received_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(table_name, record_id) DO UPDATE SET
                action = excluded.action,
                data_json = excluded.data_json,
                received_at = excluded.received_at
            """,
            (
                table_name,
                record_id,
                action,
                json.dumps(form),
                datetime.now(timezone.utc).isoformat(),
            ),
        )

    conn.commit()
    conn.close()

    return jsonify({"status": "ok", "table": table_name, "action": action}), 200


def _record_status(data):
    """
    Reads a load record's status field for server-side ?status= filtering.
    Some records (bulk-imported ones) carry their fields one level deeper,
    under a nested "data" key inside what's already returned as "data" -
    same shape sync_open_loads.py's _load_fields() handles on the consumer
    side - so both are checked here rather than assuming one.
    """
    inner = data.get("data") if isinstance(data.get("data"), dict) else None
    return str((inner or data).get("status", "")).strip().upper()


# Fields that never leave the server. Aljex sends a customer web-portal
# password ("passwd") on every customer record; the CRM pages never need it,
# so it is stored as received but stripped from anything sent to a browser.
SENSITIVE_RECORD_FIELDS = {"passwd", "password"}


def _scrub_sensitive(value):
    """A copy of value with every SENSITIVE_RECORD_FIELDS key removed, at any depth."""
    if isinstance(value, dict):
        return {k: _scrub_sensitive(v) for k, v in value.items()
                if str(k).strip().lower() not in SENSITIVE_RECORD_FIELDS}
    if isinstance(value, list):
        return [_scrub_sensitive(v) for v in value]
    return value


# DELETE /records/... exists to clear a spot or load whose Aljex delete never
# arrived. Nothing else (customers, salesreps, ...) can be deleted through it.
DELETABLE_RECORD_TABLES = {"spots", "loads"}


@app.route("/records/<table_name>", methods=["GET"])
@requires_auth
def view_records(table_name):
    """
    A simple way to peek at what's been stored for a given table,
    e.g. /records/loads or /records/customers

    By default returns the most recent 100 records. Add ?limit=all to the
    URL to get every record for that table instead (used by the rep view,
    since it needs the full customer/salesrep list, not just the most
    recent ones).

    Two optional filters keep a large table (loads has years of
    bulk-imported history) from having to be returned in full on every
    call - both were added because a "give me everything" caller
    (sync_open_loads.py's every-few-minutes cron job) was 502ing this
    service by asking for the whole history each time:
      ?status=OPEN            - only records whose status is in this
                                 comma-separated list (case-insensitive).
                                 Ignores the default/explicit numeric
                                 limit and returns every match, same as
                                 limit=all, since a status filter without
                                 that would silently truncate to whatever
                                 the 100 most recently-touched rows happen
                                 to be rather than every actual match.
      ?since=2026-09-01T00:00:00+00:00
                               - only records whose received_at is on or
                                 after this ISO timestamp (plain string
                                 comparison against the column, which is
                                 always stored in isoformat - safe since
                                 that sorts the same as chronological
                                 order). Also implies "all" for the same
                                 reason as ?status.
    Both can be combined; either can be combined with plain ?limit=all.
    """
    limit_param = request.args.get("limit", "100")
    status_param = request.args.get("status")
    since_param = request.args.get("since")

    status_list = None
    if status_param:
        status_list = {s.strip().upper() for s in status_param.split(",") if s.strip()}

    where_clauses = ["table_name = ?"]
    params = [table_name]
    if since_param:
        where_clauses.append("received_at >= ?")
        params.append(since_param)
    where_sql = " AND ".join(where_clauses)

    conn = get_db()
    if limit_param == "all" or status_list or since_param:
        rows = conn.execute(
            f"SELECT record_id, action, data_json, received_at FROM aljex_records WHERE {where_sql} ORDER BY received_at DESC",
            params,
        ).fetchall()
    else:
        rows = conn.execute(
            f"SELECT record_id, action, data_json, received_at FROM aljex_records WHERE {where_sql} ORDER BY received_at DESC LIMIT 100",
            params,
        ).fetchall()
    conn.close()

    import json

    results = []
    for r in rows:
        data = _scrub_sensitive(json.loads(r["data_json"]))
        if status_list and _record_status(data) not in status_list:
            continue
        results.append(
            {
                "record_id": r["record_id"],
                "action": r["action"],
                "data": data,
                "received_at": r["received_at"],
            }
        )
    return jsonify(results)


@app.route("/records/<table_name>/<record_id>", methods=["GET"])
@requires_auth
def get_record_by_id(table_name, record_id):
    """
    Look up a single record by its ID, e.g. /records/loads/12345
    This is faster and more reliable than scanning the latest 100 records.
    """
    import json

    conn = get_db()
    row = conn.execute(
        """
        SELECT table_name, record_id, action, data_json, received_at
        FROM aljex_records
        WHERE table_name = ? AND record_id = ?
        """,
        (table_name, record_id),
    ).fetchone()
    conn.close()

    if row is None:
        return jsonify({"error": "record not found"}), 404

    return jsonify(
        {
            "table_name": row["table_name"],
            "record_id": row["record_id"],
            "action": row["action"],
            "data": _scrub_sensitive(json.loads(row["data_json"])),
            "received_at": row["received_at"],
        }
    )


@app.route("/records/<table_name>/<record_id>", methods=["DELETE"])
@requires_auth
def delete_record_by_id(table_name, record_id):
    """
    Manually removes one stored record, e.g. DELETE /records/spots/8890423.
    For cleaning up a record whose Aljex delete never reached (or never
    matched) this listener - most visibly a spot that keeps showing as OPEN
    in loads/open-loads.json after it was deleted in Aljex.
    Only spots and loads can be removed this way.
    """
    if table_name not in DELETABLE_RECORD_TABLES:
        return jsonify({"error": "records in this table can't be deleted here",
                        "table": table_name}), 403
    conn = get_db()
    deleted = conn.execute(
        "DELETE FROM aljex_records WHERE table_name = ? AND record_id = ?",
        (table_name, record_id),
    ).rowcount
    conn.commit()
    conn.close()
    if not deleted:
        return jsonify({"error": "record not found"}), 404
    return jsonify({"status": "ok", "table": table_name, "record_id": record_id, "deleted": deleted})


@app.route("/sync-events", methods=["GET"])
@requires_auth
def view_sync_events():
    """
    The most recent raw Aljex spots sync events (newest first, up to 500),
    exactly as received - action as sent, record key used, and all fields.
    Exists to see how Aljex actually reports a deleted / converted spot.
    """
    import json

    conn = get_db()
    rows = conn.execute(
        "SELECT table_name, raw_action, action, record_id, fields_json, received_at FROM aljex_sync_events ORDER BY id DESC"
    ).fetchall()
    conn.close()
    return jsonify(
        [
            {
                "table": r["table_name"],
                "raw_action": r["raw_action"],
                "action": r["action"],
                "record_id": r["record_id"],
                "fields": _scrub_sensitive(json.loads(r["fields_json"] or "{}")),
                "received_at": r["received_at"],
            }
            for r in rows
        ]
    )


@app.route("/notes", methods=["GET"])
@requires_auth
def get_all_notes():
    """Returns all saved rep notes (tier, last touched, next action, etc.)"""
    conn = get_db()
    rows = conn.execute("SELECT * FROM rep_notes").fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@app.route("/notes/<customer_id>", methods=["POST"])
@requires_auth
def save_note(customer_id):
    """
    Saves or updates the rep-entered fields for one customer.
    Expects JSON body, e.g.:
        {"tier": "1", "last_touched": "2026-08-06", "next_touch_date": "2026-08-13",
         "next_action": "Call", "notes": "Talked to Will, same office"}
    """
    body = request.get_json(force=True, silent=True) or {}

    conn = get_db()
    conn.execute(
        """
        INSERT INTO rep_notes (customer_id, tier, last_touched, next_touch_date, next_action, notes, commission_expiration, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(customer_id) DO UPDATE SET
            tier = excluded.tier,
            last_touched = excluded.last_touched,
            next_touch_date = excluded.next_touch_date,
            next_action = excluded.next_action,
            notes = excluded.notes,
            commission_expiration = excluded.commission_expiration,
            updated_at = excluded.updated_at
        """,
        (
            customer_id,
            body.get("tier", ""),
            body.get("last_touched", ""),
            body.get("next_touch_date", ""),
            body.get("next_action", ""),
            body.get("notes", ""),
            body.get("commission_expiration", ""),
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "customer_id": customer_id})


# ---------------------------------------------------------------------
# Real-time carrier-email trigger (Microsoft Graph change notifications)
#
# Microsoft Graph calls /ms-graph/webhook the moment a new email lands in
# loads@monstertrucking.com's Inbox. This route hands the specific message
# off to the "Carrier Auto-Respond" Claude Code routine right away, instead
# of that routine waiting for its next hourly scheduled run.
# ---------------------------------------------------------------------
@app.route("/ms-graph/webhook", methods=["POST"])
def ms_graph_webhook():
    """
    Two very different kinds of calls land here:

    1. The one-time validation handshake, sent the moment a subscription is
       created (or its notificationUrl changes): Graph sends a
       validationToken query parameter and expects it echoed back as plain
       text within 10 seconds, or subscription creation fails.
    2. Real notifications, whenever mail actually arrives: a JSON body with
       a "value" list of one or more notification objects.

    Graph expects a fast response (a few seconds) and will retry - creating
    duplicate work - if this takes too long. So this route only validates
    and acknowledges; the actual "check Aljex and draft a reply" work is
    kicked off on a background thread after responding.
    """
    validation_token = request.args.get("validationToken")
    if validation_token is not None:
        return Response(validation_token, mimetype="text/plain", status=200)

    body = request.get_json(force=True, silent=True) or {}
    notifications = body.get("value", [])

    message_ids = []
    for note in notifications:
        if note.get("clientState") != GRAPH_CLIENT_STATE:
            app.logger.warning(
                "Ignoring a Graph notification with a mismatched clientState "
                "(subscriptionId=%s) - possibly not really from Graph.",
                note.get("subscriptionId"),
            )
            continue
        msg_id = (note.get("resourceData") or {}).get("id")
        if msg_id:
            message_ids.append(msg_id)

    if message_ids:
        threading.Thread(target=_fire_routine_for_messages, args=(message_ids,), daemon=True).start()

    return "", 202


def _fire_routine_for_messages(message_ids):
    for msg_id in message_ids:
        if not _mark_seen_once(msg_id):
            app.logger.info(
                "Ignoring duplicate Graph notification for message_id=%s "
                "(already fired for this message).",
                msg_id,
            )
            continue
        content = _fetch_and_cache_message(msg_id)
        _queue_for_coalesced_fire(msg_id, content)


# ---------------------------------------------------------------------
# Notification coalescing
#
# Graph can call /ms-graph/webhook several times in quick succession - e.g.
# a burst of separate emails arriving together, or one POST's "value" list
# already containing several notifications. Firing a brand-new Claude Code
# routine session per message would mean several concurrent sessions all
# racing to draft replies out of the same inbox. So instead of firing
# immediately, each message is queued and a short debounce timer is
# (re)armed; when the timer finally fires (i.e. no new message showed up
# for NOTIFICATION_DEBOUNCE_SECONDS), every message queued since the last
# fire goes out together as a single fire_routine() call.
#
# Message content is still captured immediately in _fetch_and_cache_message
# above, before queuing - only *firing the routine* is debounced, not the
# time-critical content capture, so this doesn't reopen the staff-race
# problem that motivated capturing content at webhook time in the first
# place.
#
# The routine-fire API's 429 is a per-account *daily* run/usage allowance
# (see platform.claude.com/docs/en/api/claude-code/routines-fire), not a
# short per-minute burst limit - so raising the debounce window is a real
# lever here too: coalescing more messages into fewer routine sessions
# directly reduces how many runs/day this webhook consumes. Default raised
# from 3s to 15s after email volume increased enough to start exhausting
# the daily allowance and produce repeated 429s, then from 15s to 60s once
# volume reached 100+ carrier emails/day and 15s was too short to
# meaningfully batch them - most still fired their own separate run and
# the daily cap kept getting hit.
# ---------------------------------------------------------------------
NOTIFICATION_DEBOUNCE_SECONDS = float(os.environ.get("NOTIFICATION_DEBOUNCE_SECONDS", "60"))

# If a fire is throttled (429) or hits a transient error (5xx/network), it's
# requeued and retried rather than dropped - see _attempt_fire. Retries stop
# after this many attempts so a sustained outage/allowance exhaustion can't
# retry forever; the existing hourly routine schedule (unaffected by any of
# this - see MS_GRAPH_WEBHOOK.md) still picks up anything left unprocessed.
ROUTINE_FIRE_MAX_RETRIES = int(os.environ.get("ROUTINE_FIRE_MAX_RETRIES", "5"))

_pending_lock = threading.Lock()
_pending_messages = []
_pending_timer = None


def _queue_for_coalesced_fire(message_id, content):
    global _pending_timer

    with _pending_lock:
        _pending_messages.append(
            {
                "message_id": message_id,
                "content": content,
                "received_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        if _pending_timer is not None:
            _pending_timer.cancel()
        _pending_timer = threading.Timer(NOTIFICATION_DEBOUNCE_SECONDS, _flush_pending_messages)
        _pending_timer.daemon = True
        _pending_timer.start()


def _flush_pending_messages():
    global _pending_timer

    with _pending_lock:
        batch = _pending_messages[:]
        _pending_messages.clear()
        _pending_timer = None

    if batch:
        _attempt_fire(batch, retry_count=0)


def _attempt_fire(batch, retry_count):
    """
    Calls fire_routine() for an already-coalesced batch and, per its return
    value (see claude_routine.fire_routine's docstring), either does
    nothing further (success), gives up (non-retryable failure), or
    schedules exactly this batch to be retried after the delay it reported
    (a 429 rate/usage limit or a transient 5xx/network error) - up to
    ROUTINE_FIRE_MAX_RETRIES attempts, so a throttled fire is retried
    instead of the notification just being lost from the real-time path.
    """
    message_ids = [m["message_id"] for m in batch]
    result = fire_routine(batch)

    if result is True or result is False:
        return

    retry_after = result
    if retry_count >= ROUTINE_FIRE_MAX_RETRIES:
        app.logger.error(
            "Routine fire still failing after %d retries for message_ids=%s - giving up for now; "
            "the hourly routine schedule will still pick these up.",
            retry_count,
            message_ids,
        )
        return

    app.logger.warning(
        "Scheduling routine fire retry %d/%d for message_ids=%s in %.0fs.",
        retry_count + 1,
        ROUTINE_FIRE_MAX_RETRIES,
        message_ids,
        retry_after,
    )
    timer = threading.Timer(retry_after, _attempt_fire, args=(batch, retry_count + 1))
    timer.daemon = True
    timer.start()


_GRAPH_MESSAGE_SELECT = "subject,from,body,receivedDateTime,isRead"
# Must match graph_subscription.create_subscription()'s Prefer header - the
# notification's message_id is an immutable ID, so every fetch that uses it
# (the direct GET below, and both fallbacks) has to ask for immutable IDs
# too, or the id simply won't match anything Graph returns.
_IMMUTABLE_ID_HEADER = {"Prefer": 'IdType="ImmutableId"'}


def _fetch_message_by_id(message_id, token):
    resp = requests.get(
        f"https://graph.microsoft.com/v1.0/users/{TARGET_MAILBOX}/messages/{message_id}",
        params={"$select": _GRAPH_MESSAGE_SELECT},
        headers={"Authorization": f"Bearer {token}", **_IMMUTABLE_ID_HEADER},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()


def _find_message_in(url, params, message_id, token):
    resp = requests.get(
        url,
        params=params,
        headers={"Authorization": f"Bearer {token}", **_IMMUTABLE_ID_HEADER},
        timeout=10,
    )
    resp.raise_for_status()
    for item in resp.json().get("value", []):
        if item.get("id") == message_id:
            return item
    return None


def _fetch_message_via_delta(message_id, token):
    """
    First fallback when the direct by-ID GET fails. Graph has occasionally
    404'd a just-arrived message on the single-item endpoint for a brief
    window right after notifying about it (see PR #4's notes on "message
    not found - likely deleted or moved") even though the message already
    shows up in folder-level views like delta. So instead of giving up,
    check whether it's there.
    """
    return _find_message_in(
        f"https://graph.microsoft.com/v1.0/users/{TARGET_MAILBOX}/mailFolders('Inbox')/messages/delta",
        {"$select": _GRAPH_MESSAGE_SELECT, "$top": 25},
        message_id,
        token,
    )


def _fetch_message_via_search(message_id, token):
    """
    Second fallback if delta doesn't turn the message up either: a plain
    listing of the Inbox's most recent messages, newest first. Same
    rationale as the delta fallback above - a different Graph read path
    that may already be consistent when the single-item GET isn't yet.
    """
    return _find_message_in(
        f"https://graph.microsoft.com/v1.0/users/{TARGET_MAILBOX}/mailFolders('Inbox')/messages",
        {"$select": _GRAPH_MESSAGE_SELECT, "$orderby": "receivedDateTime desc", "$top": 25},
        message_id,
        token,
    )


def _fetch_and_cache_message(message_id):
    """
    Fetches the message straight from Microsoft Graph and saves it to
    graph_message_cache, as the very first thing done for a newly-seen
    message - before firing the routine, which itself takes several more
    seconds just to start a session. On this live dispatch inbox, staff
    routinely read/move/delete a new email within seconds of it arriving,
    so a routine run that looks the message up *itself* once it finally
    starts is racing staff and can easily lose. Fetching here, directly
    against Graph with our own app-only token (no session startup delay),
    is as fast as this app can possibly capture it.

    Tries the direct by-ID GET first; if that fails, falls back to a delta
    query and then a recent-listing search of the Inbox, both scanned for
    a matching id (see _fetch_message_via_delta/_fetch_message_via_search).

    Returns a formatted text block for fire_routine() to embed in the
    routine's trigger payload, or None if every fetch attempt failed (e.g.
    the message is genuinely gone, or a Graph/token error) - the routine
    falls back to a single live lookup attempt in that case.
    """
    try:
        token = get_graph_token()
    except Exception:
        app.logger.exception("Failed to get a Graph token for message_id=%s.", message_id)
        return None

    data = None
    try:
        data = _fetch_message_by_id(message_id, token)
    except Exception:
        app.logger.warning(
            "Direct by-ID fetch failed for message_id=%s - trying delta/search fallback.",
            message_id,
        )
        for fallback in (_fetch_message_via_delta, _fetch_message_via_search):
            try:
                data = fallback(message_id, token)
            except Exception:
                app.logger.exception(
                    "Fallback fetch %s raised for message_id=%s.", fallback.__name__, message_id
                )
                data = None
            if data:
                break

    if not data:
        app.logger.error(
            "Could not fetch message_id=%s from Graph - by-ID, delta, and search fallback all failed.",
            message_id,
        )
        return None

    sender = (data.get("from") or {}).get("emailAddress") or {}
    body = data.get("body") or {}
    sender_name = sender.get("name", "")
    sender_address = sender.get("address", "")
    subject = data.get("subject", "")
    body_content_type = body.get("contentType", "")
    body_content = body.get("content", "")
    received_datetime = data.get("receivedDateTime", "")
    is_read = 1 if data.get("isRead") else 0

    conn = get_db()
    conn.execute(
        """
        INSERT INTO graph_message_cache
            (message_id, sender_name, sender_address, subject, body_content_type, body_content, received_datetime, is_read, fetched_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(message_id) DO UPDATE SET
            sender_name = excluded.sender_name,
            sender_address = excluded.sender_address,
            subject = excluded.subject,
            body_content_type = excluded.body_content_type,
            body_content = excluded.body_content,
            received_datetime = excluded.received_datetime,
            is_read = excluded.is_read,
            fetched_at = excluded.fetched_at
        """,
        (
            message_id,
            sender_name,
            sender_address,
            subject,
            body_content_type,
            body_content,
            received_datetime,
            is_read,
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    conn.commit()
    conn.close()

    return (
        f"From: {sender_name} <{sender_address}>\n"
        f"Subject: {subject}\n"
        f"Received: {received_datetime}\n"
        f"isRead at capture time: {bool(is_read)}\n"
        f"Body ({body_content_type}):\n{body_content}"
    )


def _mark_seen_once(message_id):
    """
    Returns True the first time this message_id is seen, False on any
    repeat. Backed by the database (not an in-memory set) so dedup still
    works if duplicate notifications land in separate requests/threads, or
    across a restart between them - a plain in-process set would not
    survive either of those.
    """
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO graph_webhook_seen (message_id, first_seen_at) VALUES (?, ?)",
            (message_id, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False
    finally:
        conn.close()


@app.route("/ms-graph/subscribe", methods=["POST"])
@requires_auth
def ms_graph_subscribe():
    """
    One-time (or occasional) manual bootstrap: creates a fresh Graph
    subscription right now, rather than waiting for the daily background
    check to notice none exists yet. Call this once, right after this
    feature is first deployed. Protected by the same username/password as
    this app's other admin routes.
    """
    try:
        result = create_subscription()
        return jsonify({"status": "ok", "subscription": result})
    except Exception as exc:
        app.logger.exception("Manual /ms-graph/subscribe call failed.")
        return jsonify({"status": "error", "error": str(exc)}), 500


@app.route("/health/graph-subscription", methods=["GET"])
@requires_auth
def graph_subscription_health():
    """Current Graph subscription status, for checking this isn't quietly broken."""
    state = get_subscription_state()
    if not state:
        return jsonify({
            "status": "no_subscription",
            "message": "No subscription has been created yet. POST /ms-graph/subscribe to create one.",
        }), 200
    return jsonify(state)


STARTUP_GRACE_PERIOD = timedelta(seconds=40)


def _start_scheduler():
    """
    Runs ensure_subscription_fresh() shortly after startup and then once a
    day, so the Graph subscription renews itself well before its ~3-day
    expiration without needing a separate scheduled job elsewhere.

    The first run is delayed by STARTUP_GRACE_PERIOD rather than firing
    immediately. Creating a subscription makes Graph immediately call back
    into this same app's /ms-graph/webhook to validate it - if that first
    run fires the instant this module is imported, it can race Render's own
    startup (the app isn't necessarily listening/routable yet), and Graph's
    validation callback gets a 502 instead of a 200. This delay just gives
    the app a chance to be fully up and reachable first.
    """
    scheduler = BackgroundScheduler(daemon=True)
    scheduler.add_job(
        ensure_subscription_fresh,
        "interval",
        hours=24,
        next_run_time=datetime.now(timezone.utc) + STARTUP_GRACE_PERIOD,
    )
    scheduler.start()
    return scheduler


@app.route("/bulk-import/<table_name>", methods=["POST"])
@requires_auth
def bulk_import(table_name):
    """
    Accepts a JSON array of records and saves them all at once, safely.
    Used for one-time backfills (e.g. importing a CSV export) instead of
    sending thousands of individual webhook-style requests.

    Expects JSON body: a list of objects, each with at least an "id" field
    ("spot_number" for the spots table).

    ?replace=true treats the body as a FULL snapshot of that table: any
    stored record of the table that isn't in the body is removed (that's how
    Aljex's spots file behaves - a deleted or converted spot simply stops
    appearing). Refused if the body has no usable records, so an empty or
    broken export can't wipe the table.
    """
    import json

    records = request.get_json(force=True, silent=True)
    if not isinstance(records, list):
        return jsonify({"error": "Expected a JSON array of records"}), 400

    replace = str(request.args.get("replace", "")).strip().lower() in ("1", "true", "yes")

    conn = get_db()
    saved = 0
    skipped = 0
    seen_ids = set()

    for record in records:
        record_id = sync_record_id(table_name, record) if isinstance(record, dict) else ""
        if not record_id:
            skipped += 1
            continue
        seen_ids.add(record_id)
        conn.execute(
            """
            INSERT INTO aljex_records (table_name, record_id, action, data_json, received_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(table_name, record_id) DO UPDATE SET
                action = excluded.action,
                data_json = excluded.data_json,
                received_at = excluded.received_at
            """,
            (
                table_name,
                record_id,
                "update",
                json.dumps(record),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        saved += 1

    removed = 0
    if replace:
        if not seen_ids:
            conn.rollback()
            conn.close()
            return jsonify({"error": "replace=true needs at least one record with a usable id"}), 400
        stored = [
            r["record_id"]
            for r in conn.execute(
                "SELECT record_id FROM aljex_records WHERE table_name = ?", (table_name,)
            ).fetchall()
        ]
        for rid in stored:
            if rid not in seen_ids:
                conn.execute(
                    "DELETE FROM aljex_records WHERE table_name = ? AND record_id = ?",
                    (table_name, rid),
                )
                removed += 1

    conn.commit()
    conn.close()

    if replace:
        return jsonify({"status": "ok", "table": table_name, "saved": saved, "skipped": skipped, "removed": removed})
    return jsonify({"status": "ok", "table": table_name, "saved": saved, "skipped": skipped})


init_db()
init_crm_db()
_scheduler = _start_scheduler()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
