"""
Orders of the DEV store come into the Orders page by themselves                         TEST SITE, 2026-12-30
=========================================================================================================
User (2026-12-30, screenshots of dev store order #1075): "when new order place in dev store its not updating in test site".

shopify_in.py only receives the LIVE store's messages. This file asks the store this site is connected to (SHOPIFY_SHOP =
devfragrantsouq) every 30 seconds which orders are new or changed, and saves them with the same code (shopify_in.save_order:
customer, products, payment, shipping status and mode, tracking). It only READS Shopify. So "Mark as fulfilled" can be
tried on a dev store order without typing its Channel order ID.

  - The first check takes the orders of the last FIRST_DAYS days; the whole store is never brought in at once. An older
    order comes in when it is changed in Shopify.
  - An order removed on our page is not added again.
  - Runs ONLY on the test site with the dev store; never on the live site (its orders come with shopify_in.py).
  - Switch: Render env SHOPIFY_ORDERS_IN=off. The Shopify app needs the scope read_orders.
Links (with ?secret=RUN_SECRET): /shopify-orders/status = last check, last orders, the error when Shopify refuses;
  /shopify-orders/run = check now and show the result.
"""
import hmac
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import psycopg2
import psycopg2.extras
from flask import Blueprint, jsonify, request

shopify_orders_in_bp = Blueprint("shopify_orders_in", __name__)

RUN_CODE = "shopify_orders_in"           # ops.run_state row: last check, last results
CHECK_SECONDS = 30
FIRST_DAYS = 2                           # the very first check looks back this far
OVERLAP_SECONDS = 120                    # every check looks back a little further (Shopify can show a change late)
PAGE = 100                               # orders read in one check; more = the next check goes on from there
KEEP_RESULTS = 20


def log(*a):
    """Print to the Render log (lines start with [SHOPIFY-ORDERS])."""
    print(*a, flush=True)


def on():
    """True only on the test site, with the dev store and not on the production database."""
    import shopify_create as sc
    if os.environ.get("SHOPIFY_ORDERS_IN", "on").lower() in ("off", "0", "false", "no"):
        return False
    if not (sc.TEST_SITE and sc.TOKEN and "dev" in sc.SHOP.lower() and os.environ.get("FF_DATABASE_URL")):
        return False
    try:
        from newdb import db_name, PRODUCTION_DB
        return db_name() != PRODUCTION_DB
    except Exception:
        return False


def read_orders(since):
    """Orders new or changed since then, oldest change first - in the same form as Shopify's order messages."""
    import shopify_create as sc
    r = sc.shopify_rest("GET", "orders.json?" + urlencode({"status": "any", "order": "updated_at asc", "limit": PAGE,
                                                         "updated_at_min": since.strftime("%Y-%m-%dT%H:%M:%SZ")}))
    if r.status_code in (401, 403):
        raise RuntimeError(f"Shopify does not let this app read orders (HTTP {r.status_code}): add the scope read_orders "
                           f"to the app of {sc.SHOP}. Shopify says: {r.text[:200]}")
    if r.status_code != 200:
        raise RuntimeError(f"Shopify answered HTTP {r.status_code}: {r.text[:200]}")
    return r.json().get("orders") or []


def when(text):
    """Shopify time (2026-12-30T01:21:00+04:00) -> UTC."""
    return datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc) - (
        timedelta(0) if text.endswith("Z") else
        (1 if text[-6] == "+" else -1) * timedelta(hours=int(text[-5:-3]), minutes=int(text[-2:])))


def _state(cur):
    cur.execute("SELECT state FROM ops.run_state WHERE run_code = %s", (RUN_CODE,))
    r = cur.fetchone()
    return dict((r and r["state"]) or {})


def _save_state(cur, state):
    cur.execute("""INSERT INTO ops.run_state (run_code, state, updated_by) VALUES (%s, %s, 'shopify')
                   ON CONFLICT (run_code) DO UPDATE SET state = EXCLUDED.state, updated_by = EXCLUDED.updated_by,
                                                        updated_at = now()""", (RUN_CODE, psycopg2.extras.Json(state)))


def check(conn):
    """One check: read the changed orders and save them. Returns {read, saved: [...]}."""
    from shopify_in import CHANNEL, save_order
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    state = _state(cur)
    conn.commit()                                              # nothing stays open while Shopify answers
    now = datetime.now(timezone.utc)
    since = (datetime.fromtimestamp(state["checked_up_to"], timezone.utc) - timedelta(seconds=OVERLAP_SECONDS)
             if state.get("checked_up_to") else now - timedelta(days=FIRST_DAYS))
    try:
        found = read_orders(since)
    except Exception as ex:
        state.update(error=str(ex)[:500], error_at=now.isoformat(timespec="seconds"))
        _save_state(cur, state)
        conn.commit()
        raise
    results = []
    for o in found:
        cur.execute("""SELECT raw->'shopify'->>'updated_at' AS u FROM sales.orders
                        WHERE channel_code = %s AND external_order_id = %s""", (CHANNEL, str(o["id"])))
        r = cur.fetchone()
        if r and r["u"] == o.get("updated_at"):
            conn.commit()
            continue                                           # this change is saved already
        try:
            oid, what = save_order(cur, o)
            conn.commit()
        except Exception as ex:                                # one bad order must not stop the others
            conn.rollback()
            oid, what = None, f"NOT SAVED: {type(ex).__name__}: {str(ex)[:200]}"
        if what == "removed before":
            continue
        log(f"[SHOPIFY-ORDERS] {o.get('name')}: order {oid} {what}")
        results.append({"order": o.get("name"), "shopify_id": str(o["id"]), "id": oid, "result": what,
                        "at": now.isoformat(timespec="seconds")})
    # a full page = there is more: go on from its last change; else everything up to now is done
    full = len(found) >= PAGE
    upto = when(found[-1]["updated_at"]) + timedelta(seconds=OVERLAP_SECONDS) if full else now
    state.update(checked_up_to=upto.timestamp(), last_check=now.isoformat(timespec="seconds"), error=None, error_at=None,
                 last_results=(results + (state.get("last_results") or []))[:KEEP_RESULTS])
    _save_state(cur, state)
    conn.commit()
    return {"read": len(found), "saved": results}


def tick():
    """One check, by one website process at a time. None = another process is on it, or the tables are not there."""
    conn = psycopg2.connect(os.environ["FF_DATABASE_URL"], sslmode="require")
    try:
        cur = conn.cursor()
        cur.execute("SELECT to_regclass('ops.run_state') IS NOT NULL AND to_regclass('sales.orders') IS NOT NULL")
        if not cur.fetchone()[0]:
            return None
        cur.execute("SELECT pg_try_advisory_lock(hashtext('shopify_orders_in'))")      # freed when the connection closes
        if not cur.fetchone()[0]:
            return None
        conn.commit()
        return check(conn)
    finally:
        conn.close()


def loop():
    time.sleep(60)                                             # let the website start first
    while True:
        pause = CHECK_SECONDS
        try:
            tick()
        except Exception as ex:                                # never stops the website; tries again
            pause = 120
            log(f"[SHOPIFY-ORDERS] ERROR (will try again in 2 min): {str(ex)[:300]}")
        time.sleep(pause)


# ============================================================ links
def _secret_ok():
    secret = os.environ.get("RUN_SECRET", "")
    return bool(secret) and hmac.compare_digest(request.args.get("secret") or "", secret)


@shopify_orders_in_bp.get("/shopify-orders/status")
def orders_status():
    if not _secret_ok():
        return jsonify({"ok": False, "error": "wrong secret"}), 403
    import shopify_create as sc
    conn = psycopg2.connect(os.environ["FF_DATABASE_URL"], sslmode="require")
    try:
        state = _state(conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor))
    finally:
        conn.close()
    return jsonify({"running_here": on(), "store": sc.SHOP, "check_every_seconds": CHECK_SECONDS, **state})


@shopify_orders_in_bp.get("/shopify-orders/run")
def orders_run():
    if not _secret_ok():
        return jsonify({"ok": False, "error": "wrong secret"}), 403
    if not on():
        return jsonify({"ok": False, "error": "runs only on the test site with the dev store"})
    try:
        r = tick()
    except Exception as ex:
        return jsonify({"ok": False, "error": str(ex)[:500]})
    return jsonify({"ok": True, **(r or {"result": "a check is running right now, try again in a few seconds"})})


def init():
    """Started by app.py."""
    if on():
        threading.Thread(target=loop, daemon=True, name="shopify-orders-in").start()
        log(f"[SHOPIFY-ORDERS] started: new and changed dev store orders come in every {CHECK_SECONDS} s")
    else:
        log("[SHOPIFY-ORDERS] not started (only on the test site with the dev store)")
