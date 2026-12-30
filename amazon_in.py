"""
Amazon orders straight into the competitor system                                         TEST SITE, 2026-12-29
=================================================================================================================
User (2026-12-29): "in production we connected shopify with competitor system like that i need to connect amazon with
competitor system .if any new orders comes in amazon instantly update in competitor system like shopify doing .first do
in test".

Amazon has no simple "send a message to this link" like Shopify's webhooks (its notifications need an Amazon/AWS queue).
So this site ASKS Amazon every 2 minutes which orders are new or changed (Amazon allows about one such question a
minute). A new Amazon order is in the Orders page about 2-4 minutes after it was placed. Nothing is ever changed on
Amazon: it is only READ.

What is saved (the same tables as the website orders, shopify_in.py):
  - order: one per Amazon order id (sales.orders channel amazon_ae + external_order_id 403-1234567-1234567). A NEW order
    gets the next serial number (crm_new.next_order_number, like every other order). Order date, ship by (Amazon's latest
    ship date), payment method, amounts (products + shipping - promotions, AED) and the statuses:
        Amazon Pending / Unshipped      -> payment pending,  shipping unfulfilled
        Amazon PartiallyShipped         -> payment pending,  shipping partial
        Amazon Shipped                  -> payment paid,     shipping fulfilled (stays delivered once delivered)
        Amazon Canceled / Unfulfillable -> payment voided,   shipping cancelled
    (same meaning as the old Amazon -> Airtable app, combined codes amazon_sync.py). A changed order is updated; its
    number never changes. The full Amazon answer is kept in raw -> 'amazon'.
  - products: Amazon's seller SKU -> Item Master (else Bundles), same as the website orders; title, qty, price, tax.
  - customer: Amazon hides most buyer details. When Amazon gives them (buyer name / email / phone / city, "restricted
    data" - only if the Amazon app is allowed to read them) they are used: same Amazon buyer (crm.customer_identities
    amazon_ae) -> same phone -> same email -> else a new customer "Amazon Customer - City". Without them each order gets
    its own "Amazon Customer" (the old app did the same). A saved customer's details are never written over.
  - an order or customer removed with the Remove button is not added again.

The very first check reads the orders changed since the newest Amazon order already saved (at most 30 days back), so the
Amazon orders made since the last Airtable copy come in too. Old orders already saved (from Airtable) keep their number;
only their statuses / amounts are brought up to date.

Render env of this site (copy them from the old Amazon app's Render env):
  AMAZON_CLIENT_ID      = the app's LWA client id      (old app: CLIENT_ID)
  AMAZON_CLIENT_SECRET  = the app's LWA client secret  (old app: CLIENT_SECRET)
  AMAZON_REFRESH_TOKEN  = the seller's refresh token   (old app: AMZ_REFRESH_TOKEN)
  AMAZON_IN=off stops it on the test site. On the live site it starts ONLY with AMAZON_IN=on (same as the Shopify
  product sync), so /amazon-in/test?order=... can first show what WOULD be saved.
Links (with ?secret=RUN_SECRET): /amazon-in/status, /amazon-in/run (check now), /amazon-in/test?order=403-...
  (reads that order from Amazon and shows what would be saved; nothing saved), /amazon-in/test (Amazon connection only).

Where things are:
  SECTION 1  settings + switch
  SECTION 2  asking Amazon          -> token(), call(), changed_orders(), order_items(), buyer()
  SECTION 3  reading an order       -> statuses, amounts, products
  SECTION 4  save                   -> save_customer(), save_order()
  SECTION 5  every 2 minutes        -> tick(), check()
  SECTION 6  routes                 -> status, run, test
"""
import hmac
import json
import os
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import psycopg2
import psycopg2.extras
import requests
from flask import Blueprint, jsonify, request

import audit
from fulfillment import keep_status

amazon_in_bp = Blueprint("amazon_in", __name__)


def log(*a):
    """Print to the Render log (lines start with [AMAZON-IN]). Never prints buyer details."""
    print(*a, flush=True)


# ============================================================ SECTION 1: settings + switch
CHANNEL = "amazon_ae"                    # core.channels: Amazon.ae
BY = "amazon"                            # "who" in Change history
RUN_CODE = "amazon_in"                   # ops.run_state row: last check, last results
MARKETPLACE = "A2VIGQ35RCS4UG"           # Amazon.ae (same as the old app)
ENDPOINT = "https://sellingpartnerapi-eu.amazon.com"
CHECK_SECONDS = 120                      # ask Amazon every 2 minutes
OVERLAP_MINUTES = 10                     # each check looks back a little further (Amazon can show a change late)
FIRST_DAYS = 30                          # first check: at most this far back
SLICE_DAYS = 1                           # 2026-12-29: one day per Amazon question, progress kept after each day
# 2026-12-29 (test: Amazon refused every order-list question): the website runs several processes and each one retried
# on its own, so together they asked Amazon far more than its ~1 order list a minute. Now ONE schedule for all of them,
# kept in the database: at most one order-list question every ASK_GAP_SECONDS, and after "busy" nobody asks again for
# BUSY_PAUSE_SECONDS. A busy answer is never retried at once (one question = one request).
ASK_GAP_SECONDS = 65
BUSY_PAUSE_SECONDS = 180


class Busy(Exception):
    """Amazon said 'too many' (429) to the order list."""
KEEP_RESULTS = 40                        # last results shown on /amazon-in/status
TIMEOUT = 30
TEST_SITE = os.environ.get("TEST_SITE", "off").lower() in ("on", "1", "true", "yes")
_hooks = {}
_token = {"value": "", "until": 0.0}
_pii = {"refused_until": 0.0}            # Amazon refused buyer details: do not ask again for a while
_next = {"at": 0.0}


def env(*names):
    return next((os.environ[n].strip() for n in names if os.environ.get(n, "").strip()), "")


def keys_set():
    return bool(env("AMAZON_CLIENT_ID") and env("AMAZON_CLIENT_SECRET") and env("AMAZON_REFRESH_TOKEN", "AMZ_REFRESH_TOKEN"))


def on():
    """Test site: unless AMAZON_IN=off (never on the production database). Live site: only with AMAZON_IN=on."""
    if not (keys_set() and os.environ.get("FF_DATABASE_URL")):
        return False
    switch = os.environ.get("AMAZON_IN", "").lower()
    if not TEST_SITE:
        return switch in ("on", "1", "true", "yes")
    if switch in ("off", "0", "false", "no"):
        return False
    try:
        from newdb import db_name, PRODUCTION_DB
        return db_name() != PRODUCTION_DB
    except Exception:
        return False


# ============================================================ SECTION 2: asking Amazon
def token():
    """Amazon access token (kept until 1 minute before it runs out)."""
    if _token["value"] and time.time() < _token["until"]:
        return _token["value"]
    r = requests.post("https://api.amazon.com/auth/o2/token", timeout=TIMEOUT, data={
        "grant_type": "refresh_token", "refresh_token": env("AMAZON_REFRESH_TOKEN", "AMZ_REFRESH_TOKEN"),
        "client_id": env("AMAZON_CLIENT_ID"), "client_secret": env("AMAZON_CLIENT_SECRET")})
    if r.status_code != 200:
        raise RuntimeError(f"Amazon login refused ({r.status_code}): {r.text[:200]}")
    d = r.json()
    _token.update(value=d["access_token"], until=time.time() + int(d.get("expires_in") or 3600) - 60)
    return _token["value"]


BUSY_WAITS = [5, 15, 30, 60, 60]           # 2026-12-29: Amazon's order list allows ~1 question a minute -> wait long enough


def call(method, path, params=None, body=None, access=None, waits=None):
    """One Amazon call. Waits and tries again when Amazon says 'too many' (429). Returns (status, json).
    waits = seconds to wait after each 429 (default BUSY_WAITS; the test link uses a short list to answer quickly)."""
    waits = BUSY_WAITS if waits is None else waits
    r = None
    for attempt in range(len(waits) + 2):
        r = requests.request(method, ENDPOINT + path, params=params, json=body, timeout=TIMEOUT,
                             headers={"x-amz-access-token": access or token(), "content-type": "application/json",
                                      "user-agent": "CompetitorTable/1.0 (Language=Python)"})
        if r.status_code in (401, 403, 429) and "unauthorized" in r.text.lower():
            # 2026-12-29 (test): Amazon answered 429 with "The LWA secret token you provided has expired" = the Amazon
            # app's client secret ran out (Amazon makes them expire). Waiting never helps: say so straight away.
            why = "the Amazon app's client secret has EXPIRED - make a new one in Amazon's developer console and put " \
                  "it in AMAZON_CLIENT_SECRET" if "expired" in r.text.lower() else "Amazon refused the keys"
            return 401, {"errors": [{"message": f"{why} (Amazon said: {r.text[:200]})"}]}
        if r.status_code == 429:
            if attempt >= len(waits):
                break
            time.sleep(waits[attempt])
            continue
        if r.status_code == 403 and "expired" in r.text.lower() and not access:
            _token.update(value="", until=0.0)                          # token ended early: once more with a new one
            continue
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, {"errors": [{"message": r.text[:200]}]}
    # 2026-12-29: Amazon's own words + request id, so a refusal can be looked up (no buyer data in this answer)
    h = r.headers if r is not None else {}
    extra = "; ".join(x for x in (f"allowed {h.get('x-amzn-RateLimit-Limit')} a second" if h.get("x-amzn-RateLimit-Limit") else "",
                                  f"request id {h.get('x-amzn-RequestId')}" if h.get("x-amzn-RequestId") else "",
                                  f"Amazon said: {r.text[:200]}" if r is not None and r.text else "") if x)
    return 429, {"errors": [{"message": "Amazon stayed busy (429)" + (f" - {extra}" if extra else "")}]}


def amazon_error(status, data):
    return f"Amazon {status}: " + "; ".join(str(e.get("message") or e) for e in (data.get("errors") or [])[:3])[:300]


def changed_orders(since, until=None):
    """Every Amazon.ae order created or changed after `since` (and before `until`, UTC datetimes), all pages."""
    out, nxt = [], None
    while True:
        params = {"MarketplaceIds": MARKETPLACE, "MaxResultsPerPage": 100}
        if nxt:
            params["NextToken"] = nxt
        else:
            params["LastUpdatedAfter"] = since.strftime("%Y-%m-%dT%H:%M:%SZ")
            if until:
                params["LastUpdatedBefore"] = until.strftime("%Y-%m-%dT%H:%M:%SZ")
        status, data = call("GET", "/orders/v0/orders", params, waits=[])
        if status == 429:
            raise Busy(amazon_error(status, data))
        if status != 200:
            raise RuntimeError(amazon_error(status, data))
        p = data.get("payload") or {}
        out += p.get("Orders") or []
        nxt = p.get("NextToken")
        if not nxt:
            return out
        time.sleep(ASK_GAP_SECONDS)                                    # next page = next question: same gap


def order_one(order_id):
    status, data = call("GET", f"/orders/v0/orders/{order_id}", waits=[3, 10])     # test link only: answer quickly
    if status != 200:
        raise RuntimeError(amazon_error(status, data))
    return data.get("payload") or {}


def order_items(order_id):
    out, nxt = [], None
    while True:
        status, data = call("GET", f"/orders/v0/orders/{order_id}/orderItems", {"NextToken": nxt} if nxt else None)
        if status != 200:
            raise RuntimeError(amazon_error(status, data))
        p = data.get("payload") or {}
        out += p.get("OrderItems") or []
        nxt = p.get("NextToken")
        if not nxt:
            return out
        time.sleep(2)


def buyer(order_id):
    """Buyer details (name / email / phone / city), only when Amazon allows this app to read them; else {}."""
    if time.time() < _pii["refused_until"]:
        return {}
    status, data = call("POST", "/tokens/2021-03-01/restrictedDataToken", body={"restrictedResources": [
        {"method": "GET", "path": f"/orders/v0/orders/{order_id}", "dataElements": ["buyerInfo", "shippingAddress"]}]})
    rdt = (data or {}).get("restrictedDataToken") if status == 200 else None
    if not rdt:
        _pii["refused_until"] = time.time() + 3600                     # not allowed: try again in an hour
        log(f"[AMAZON-IN] buyer details not given by Amazon ({status}) - orders saved without them")
        return {}
    status, data = call("GET", f"/orders/v0/orders/{order_id}", access=rdt)
    p = (data or {}).get("payload") or {} if status == 200 else {}
    b, a = p.get("BuyerInfo") or {}, p.get("ShippingAddress") or {}
    return {"name": b.get("BuyerName") or a.get("Name"), "email": b.get("BuyerEmail"), "phone": a.get("Phone"),
            "address": ", ".join(x for x in (a.get("AddressLine1"), a.get("AddressLine2")) if x),
            "city": a.get("City"), "state": a.get("StateOrRegion"), "country": a.get("CountryCode")}


# ============================================================ SECTION 3: reading an order
def money(v):
    """Amazon money {"Amount": "12.30"} (or text) -> Decimal; 0 when empty."""
    if isinstance(v, dict):
        v = v.get("Amount")
    try:
        return Decimal(str(v)).quantize(Decimal("0.01")) if v not in (None, "") else Decimal("0")
    except InvalidOperation:
        return Decimal("0")


def txt(v, most=300):
    v = str(v or "").replace("\x00", "").strip()
    return v[:most] or None


PAYMENT = {"Shipped": "paid", "Canceled": "voided", "Unfulfillable": "voided"}           # else pending
SHIPPING = {"Shipped": "fulfilled", "PartiallyShipped": "partial", "Canceled": "cancelled", "Unfulfillable": "cancelled"}


def lines_of(items):
    """Amazon order items -> (sku, title, qty, unit price, discount, tax, line total). ItemPrice is for all pieces."""
    rows = []
    for it in items:
        qty = int(it.get("QuantityOrdered") or 0) or int(it.get("QuantityShipped") or 0)
        if qty <= 0:
            continue
        price = money(it.get("ItemPrice"))
        disc = money(it.get("PromotionDiscount"))
        rows.append((txt(it.get("SellerSKU"), 100), txt(it.get("Title"), 500) or "(no name from Amazon)", qty,
                     (price / qty).quantize(Decimal("0.01")), disc, money(it.get("ItemTax")), price - disc))
    return rows


def order_values(o, items):
    """The sales.orders columns Amazon gives."""
    st = o.get("OrderStatus") or ""
    lines = lines_of(items)
    subtotal = sum((x[3] * x[2] for x in lines), Decimal("0"))
    shipping = sum((money(i.get("ShippingPrice")) - money(i.get("ShippingDiscount")) for i in items), Decimal("0"))
    discount = sum((x[4] for x in lines), Decimal("0"))
    total = money(o.get("OrderTotal")) or subtotal + shipping - discount
    pay = ", ".join(o.get("PaymentMethodDetails") or []) or o.get("PaymentMethod")
    return {
        "order_date": o.get("PurchaseDate"),
        "currency": ((o.get("OrderTotal") or {}).get("CurrencyCode") or "AED").upper()[:3],
        "subtotal": subtotal, "discount": discount, "shipping_charged": shipping,
        "tax": sum((x[5] for x in lines), Decimal("0")), "total": total,
        "payment_status": PAYMENT.get(st, "pending"),
        "payment_mode": txt(pay, 100),
        "fulfillment_status": SHIPPING.get(st, "unfulfilled"),
        "ship_by": (o.get("LatestShipDate") or o.get("EarliestShipDate") or "")[:10] or None,
    }, lines


# ============================================================ SECTION 4: save
def removed(cur, table, key, value):
    cur.execute(f"SELECT 1 FROM ops.audit_log WHERE table_name = %s AND action = 'delete' AND old_values->>%s = %s LIMIT 1",
                (table, key, value))
    return bool(cur.fetchone())


def save_customer(cur, o, b):
    """Amazon buyer -> crm.customers id. Returns (id, 'new' / 'same' / 'updated')."""
    from newdb import phone_e164
    email = txt(b.get("email"), 200)
    email = email.lower() if email and "@" in email else None
    amazon_id = email or o["AmazonOrderId"]                           # the old app's "Amazon Id"
    phone = phone_e164(b["phone"]) if b.get("phone") else None
    cur.execute("SELECT pg_advisory_xact_lock(hashtext('shopify-in customer'))")     # same lock as website customers
    cur.execute("SELECT customer_id FROM crm.customer_identities WHERE channel_code = %s AND external_id = %s",
                (CHANNEL, amazon_id))
    r = cur.fetchone()
    cid = r and r["customer_id"]
    if not cid and phone:
        cur.execute("SELECT id FROM crm.customers WHERE phone_e164 = %s OR phone2_e164 = %s "
                    "ORDER BY (phone_e164 = %s) DESC, id LIMIT 1", (phone, phone, phone))
        r = cur.fetchone()
        cid = r and r["id"]
    if not cid and email:
        cur.execute("SELECT id FROM crm.customers WHERE lower(email::text) = %s LIMIT 2", (email,))
        r = cur.fetchall()
        cid = r[0]["id"] if len(r) == 1 else None
    city = txt(b.get("city"), 100)
    row = {"name": txt(b.get("name"), 200), "email": email, "address_line": txt(b.get("address"), 500), "city": city,
           "emirate_state": txt(b.get("state"), 100), "country_code": (b.get("country") or "").upper()[:2] or None}
    what = "same"
    if not cid:
        name = row["name"] or ("Amazon Customer - " + ", ".join(x for x in (city, row["country_code"]) if x)
                               if city or row["country_code"] else "Amazon Customer")
        cur.execute("""INSERT INTO crm.customers (name, phone_e164, email, address_line, city, emirate_state, country_code,
                                                  acquired_channel, created_by)
                       VALUES (%(name)s, %(phone)s, %(email)s, %(address_line)s, %(city)s, %(emirate_state)s,
                               %(country_code)s, %(ch)s, %(by)s) RETURNING id""",
                    {**row, "name": name, "phone": phone, "ch": CHANNEL, "by": BY})
        cid, what = cur.fetchone()["id"], "new"
        audit.write(cur, "crm.customers", cid, None, {**row, "name": name, "phone_e164": phone, "amazon_id": amazon_id},
                    by=BY)
    elif any(row.values()):
        cur.execute("""SELECT name, email::text AS email, address_line, city, emirate_state, country_code
                         FROM crm.customers WHERE id = %s FOR UPDATE""", (cid,))
        old = dict(cur.fetchone())
        new = {k: (old[k] if old[k] not in (None, "") else v) for k, v in row.items()}
        if (old["name"] or "").startswith(("Unknown (", "Amazon Customer")) and row["name"]:
            new["name"] = row["name"]
        changed = {k: v for k, v in new.items() if v != old[k]}
        if changed:
            cur.execute("UPDATE crm.customers SET " + ", ".join(f"{k} = %({k})s" for k in changed) +
                        ", updated_at = now() WHERE id = %(id)s", {**changed, "id": cid})
            audit.write(cur, "crm.customers", cid, {k: old[k] for k in changed}, changed, by=BY)
            what = "updated"
    cur.execute("""INSERT INTO crm.customer_identities (customer_id, channel_code, external_id) VALUES (%s, %s, %s)
                   ON CONFLICT (channel_code, external_id) DO NOTHING""", (cid, CHANNEL, amazon_id))
    return cid, what


SAVED = ["order_number", "customer_id", "order_date", "currency", "subtotal", "discount", "shipping_charged", "tax",
         "total", "payment_status", "payment_mode", "fulfillment_status", "ship_by", "fulfilled_at"]


def save_order(cur, o, items, b):
    """Amazon order + its items + buyer -> sales.orders / order_lines. Returns (order id, number, what)."""
    from crm_new import customer_totals, next_order_number
    from shopify_in import product_ids
    ext = o["AmazonOrderId"]
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("amazon-in order " + ext,))
    cur.execute("SELECT id, raw->'shipments' AS shipments, raw->'cancelled_here' AS cancelled_here, " + ", ".join(SAVED) + """ FROM sales.orders
                    WHERE channel_code = %s AND external_order_id = %s FOR UPDATE""", (CHANNEL, ext))
    old = cur.fetchone()
    if old is None and removed(cur, "sales.orders", "external_order_id", ext):
        return None, None, "removed before"
    v, lines = order_values(o, items)
    raw = psycopg2.extras.Json({"amazon": o, "amazon_items": items}, dumps=lambda x: json.dumps(x, default=str))
    if old is None:
        cid, _ = save_customer(cur, o, b)
        if v["fulfillment_status"] == "fulfilled":
            v["fulfilled_at"] = o.get("LastUpdateDate")
        v.update(order_number=next_order_number(cur), customer_id=cid)
        cols = [k for k in v]
        cur.execute(f"INSERT INTO sales.orders (channel_code, external_order_id, {', '.join(cols)}, raw) "
                    f"VALUES (%(ch)s, %(ext)s, {', '.join('%(' + k + ')s' for k in cols)}, %(raw)s) RETURNING id",
                    {**v, "ch": CHANNEL, "ext": ext, "raw": raw})
        oid, what = cur.fetchone()["id"], "new"
    else:
        oid, what = old["id"], "updated"
        cid = old["customer_id"]
        if not cid:
            cid, _ = save_customer(cur, o, b)
            v["customer_id"] = cid
        if not lines:                                                  # Amazon gave no products (yet): keep ours
            for k in ("subtotal", "discount", "shipping_charged", "tax"):
                v.pop(k)
            if not money(o.get("OrderTotal")):
                v.pop("total")
        v["payment_mode"] = v["payment_mode"] or old["payment_mode"]
        v["ship_by"] = v["ship_by"] or old["ship_by"]
        if old["fulfillment_status"] in ("delivered", "returned") and v["fulfillment_status"] == "fulfilled":
            v["fulfillment_status"] = old["fulfillment_status"]       # Amazon never says delivered: keep ours
        # TEST SITE (2026-12-29): marked as fulfilled on our Orders page -> Amazon's "unshipped" does not undo it
        v["fulfillment_status"] = keep_status(old["fulfillment_status"], v["fulfillment_status"], old["shipments"],
                                              old["cancelled_here"])
        if v["fulfillment_status"] == "fulfilled" and not old["fulfilled_at"]:
            v["fulfilled_at"] = o.get("LastUpdateDate")
        cur.execute("UPDATE sales.orders SET " + ", ".join(f"{k} = %({k})s" for k in v) +
                    ", raw = COALESCE(raw, '{}'::jsonb) || %(raw)s, updated_at = now() WHERE id = %(id)s",
                    {**v, "raw": raw, "id": oid})
    if lines:
        ids = product_ids(cur, [x[0] for x in lines])
        cur.execute("DELETE FROM sales.order_lines WHERE order_id = %s", (oid,))
        psycopg2.extras.execute_values(cur, """INSERT INTO sales.order_lines (order_id, product_id, bundle_id, sku, title, qty,
                                                   unit_price, discount, tax, line_total) VALUES %s""",
                                       [(oid,) + ids.get((x[0] or "").upper(), (None, None)) + x for x in lines])
    cur.execute("SELECT " + ", ".join(SAVED) + " FROM sales.orders WHERE id = %s", (oid,))
    now = cur.fetchone()
    customer_totals(cur, now["customer_id"])
    if old is None:
        audit.write(cur, "sales.orders", oid, None, {**{k: now[k] for k in SAVED}, "external_order_id": ext,
                    "products": "; ".join(f"{x[2]} x {x[0] or x[1]} at {x[3]}" for x in lines)}, by=BY)
    else:
        changed = {k: now[k] for k in SAVED if str(now[k]) != str(old[k])}
        if changed:
            audit.write(cur, "sales.orders", oid, {k: old[k] for k in changed}, changed, by=BY)
        else:
            what = "same"
    return oid, now["order_number"], what


# ============================================================ SECTION 5: every 2 minutes
def _state(cur):
    cur.execute("SELECT state FROM ops.run_state WHERE run_code = %s", (RUN_CODE,))
    r = cur.fetchone()
    r = r and (r["state"] if isinstance(r, dict) else r[0])
    return dict(r or {})


def _save_state(conn, **fields):
    cur = conn.cursor()
    cur.execute("SELECT pg_advisory_xact_lock(hashtext('amazon_in state'))")
    state = _state(cur)
    results = fields.pop("results", None)
    if results:
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        state["last_results"] = ([dict(r, at=stamp) for r in results] + (state.get("last_results") or []))[:KEEP_RESULTS]
    state.update(fields)
    cur.execute("""INSERT INTO ops.run_state (run_code, state, updated_by) VALUES (%s, %s, %s)
                   ON CONFLICT (run_code) DO UPDATE SET state = EXCLUDED.state, updated_by = EXCLUDED.updated_by,
                                                        updated_at = now()""",
                (RUN_CODE, psycopg2.extras.Json(state, dumps=lambda x: json.dumps(x, default=str)), BY))
    conn.commit()


def first_since(cur):
    """First check: from the newest Amazon order already saved (1 day earlier), at most FIRST_DAYS back."""
    cur.execute("SELECT max(order_date) AS m FROM sales.orders WHERE channel_code = %s", (CHANNEL,))
    r = cur.fetchone()
    newest = r["m"] if isinstance(r, dict) else r[0]
    floor = datetime.now(timezone.utc) - timedelta(days=FIRST_DAYS)
    return max(floor, newest - timedelta(days=1)) if newest else floor


def apply_order(conn, o, save=True):
    """Read one Amazon order's items (+ buyer for a new order) and save it. Returns a result dict."""
    ext = o["AmazonOrderId"]
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT id FROM sales.orders WHERE channel_code = %s AND external_order_id = %s", (CHANNEL, ext))
    known = cur.fetchone()
    conn.commit()                                                      # nothing open while Amazon answers
    items = order_items(ext)
    b = {} if known else buyer(ext)
    try:
        oid, number, what = save_order(cur, o, items, b)
        res = {"amazon_order": ext, "status": o.get("OrderStatus"), "order_number": number, "result": what,
               "products": len(items)}
        conn.commit() if save else conn.rollback()
    except Exception:
        conn.rollback()
        raise
    return res


def check(conn, force=False):
    """Every CHECK_SECONDS: Amazon orders created / changed since the last check -> saved.
    2026-12-29 (test: Amazon kept saying busy): the catch-up goes ONE DAY at a time and keeps how far it got
    (last_check = checked up to), so a busy Amazon only slows it down; it never starts again from the beginning."""
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    state = _state(cur)
    now = datetime.now(timezone.utc)
    last = state.get("last_check")
    if last and not force and datetime.fromisoformat(last) > now - timedelta(seconds=CHECK_SECONDS):
        conn.rollback()
        return None
    wait_until = max([datetime.fromisoformat(state[k]) + timedelta(seconds=g) for k, g in
                      (("asked_at", ASK_GAP_SECONDS), ("busy_at", BUSY_PAUSE_SECONDS)) if state.get(k)] or [now])
    if now < wait_until:                                               # shared by every website process
        conn.rollback()
        return None
    since = (datetime.fromisoformat(last) - timedelta(minutes=OVERLAP_MINUTES)) if last else first_since(cur)
    conn.rollback()
    latest = now - timedelta(minutes=3)                                # Amazon: "before" must be 2+ minutes ago
    until = min(latest, since + timedelta(days=SLICE_DAYS))
    if until <= since:
        return 0
    _save_state(conn, asked_at=now.isoformat(timespec="seconds"))
    try:
        orders = changed_orders(since, until)
    except Busy as ex:
        _save_state(conn, busy_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    last_error={"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                "error": f"{ex} - next question in {BUSY_PAUSE_SECONDS // 60} minutes"})
        log(f"[AMAZON-IN] Amazon busy - next question in {BUSY_PAUSE_SECONDS // 60} minutes")
        return None
    seen = {k: v for k, v in (state.get("seen") or {}).items() if v >= since.isoformat()}  # forget older than the window
    results = []
    for o in sorted(orders, key=lambda x: x.get("PurchaseDate") or ""):
        ext, upd = o.get("AmazonOrderId"), o.get("LastUpdateDate") or ""
        if not ext or seen.get(ext) == upd:
            continue                                                   # read at this same Amazon change before
        try:
            r = apply_order(conn, o)
            seen[ext] = upd
        except Exception as ex:
            r = {"amazon_order": ext, "result": f"NOT SAVED - {type(ex).__name__}: {str(ex)[:200]}"}
        log(f"[AMAZON-IN] {ext} ({o.get('OrderStatus')}): {r.get('result')}"
            + (f" as order {r['order_number']}" if r.get("order_number") else ""))
        results.append(r)
        time.sleep(2)                                                  # Amazon: about one order read per 2 s
    fields = {"last_check": until.isoformat(timespec="seconds"), "seen": seen, "last_error": None,
              "last_check_report": {"changed_since": since.isoformat(timespec="seconds"),
                                    "changed_before": until.isoformat(timespec="seconds"),
                                    "catching_up": until < latest, "checked_at": now.isoformat(timespec="seconds"),
                                    "orders_changed_at_amazon": len(orders), "orders_read": len(results)}}
    if not last:
        fields["first_check"] = now.isoformat(timespec="seconds")
    _save_state(conn, results=[r for r in results if r.get("result") != "same"], **fields)
    return len(results)


def tick():
    """One look (one website process at a time)."""
    conn = psycopg2.connect(os.environ["FF_DATABASE_URL"], sslmode="require")    # quiet: no log line every time
    try:
        cur = conn.cursor()
        cur.execute("SELECT to_regclass('ops.run_state') IS NOT NULL AND to_regclass('sales.orders') IS NOT NULL")
        if not cur.fetchone()[0]:
            return
        cur.execute("SELECT pg_try_advisory_lock(hashtext('amazon_in'))")
        if not cur.fetchone()[0]:
            conn.rollback()
            return
        conn.commit()
        try:
            if time.time() >= _next["at"]:
                try:
                    check(conn)
                except Exception as ex:                                # Amazon / database problem: next try in 5 min
                    conn.rollback()
                    _next["at"] = time.time() + 300
                    log(f"[AMAZON-IN] check failed (next try in 5 min): {str(ex)[:300]}")
                    try:
                        _save_state(conn, last_error={"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                                      "error": str(ex)[:300]})
                    except Exception:
                        conn.rollback()
        finally:
            cur = conn.cursor()
            cur.execute("SELECT pg_advisory_unlock(hashtext('amazon_in'))")
            conn.commit()
    finally:
        conn.close()


def loop():
    time.sleep(120)                                                    # let the website start first
    while True:
        try:
            tick()
        except Exception as ex:                                        # never stops the website; tries again
            log(f"[AMAZON-IN] ERROR (will try again): {type(ex).__name__}: {str(ex)[:300]}")
        time.sleep(30)


# ============================================================ SECTION 6: routes
def _secret_ok():
    secret = os.environ.get("RUN_SECRET", "")
    return bool(secret) and hmac.compare_digest(request.args.get("secret") or "", secret)


@amazon_in_bp.get("/amazon-in/status")
def amazon_status():
    if not _secret_ok():
        return jsonify({"ok": False, "error": "wrong secret"}), 403
    conn = _hooks["connect"]()
    try:
        state = _state(conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor))
        conn.rollback()
    finally:
        conn.close()
    keys = [k for k in ("AMAZON_CLIENT_ID", "AMAZON_CLIENT_SECRET", "AMAZON_REFRESH_TOKEN", "AMZ_REFRESH_TOKEN")
            if os.environ.get(k)]                                      # names only, never the values
    return jsonify({"running_here": on(), "check_every_seconds": CHECK_SECONDS, "amazon_keys_set": keys,
                    "buyer_details": "refused by Amazon (tried again hourly)" if time.time() < _pii["refused_until"]
                    else "asked for each new order", "first_check": state.get("first_check"),
                    "last_check": state.get("last_check"), "last_check_report": state.get("last_check_report"),
                    "last_order_list_question": state.get("asked_at"), "amazon_busy_at": state.get("busy_at"),
                    "last_error": state.get("last_error"), "last_results": state.get("last_results") or []})


@amazon_in_bp.get("/amazon-in/run")
def amazon_run():
    """Check now (in the background)."""
    if not _secret_ok():
        return jsonify({"ok": False, "error": "wrong secret"}), 403
    if not on():
        return jsonify({"ok": False, "error": "not running on this site (Amazon keys / AMAZON_IN)"})

    def job():
        conn = _hooks["connect"]()
        try:
            check(conn, force=True)
        except Exception as ex:
            log(f"[AMAZON-IN] run ERROR: {ex}\n{traceback.format_exc()[-800:]}")
        finally:
            conn.close()
    threading.Thread(target=job, daemon=True, name="amazon-in-run").start()
    return jsonify({"ok": True, "started": True, "see": "/amazon-in/status?secret=..."})


@amazon_in_bp.get("/amazon-in/test")
def amazon_test():
    """No order: Amazon connection check (the newest orders of the last 2 days, numbers only).
    ?order=403-...: what WOULD be saved for that order (nothing saved)."""
    if not _secret_ok():
        return jsonify({"ok": False, "error": "wrong secret"}), 403
    if not keys_set():
        return jsonify({"ok": False, "error": "Amazon keys not set (AMAZON_CLIENT_ID, AMAZON_CLIENT_SECRET, "
                                              "AMAZON_REFRESH_TOKEN)"})
    ext = (request.args.get("order") or "").strip()
    try:
        if not ext:
            # 2026-12-29: first the login (keys), then ONE small order-list question; Amazon allows ~1 a minute and the
            # 2-minute check uses the same allowance, so "busy" here does not mean something is wrong
            token()                                                    # (only the login; the calls below test the keys)
            # a different Amazon question with its own allowance: shows the app is allowed in for this seller
            ps, pd = call("GET", "/sellers/v1/marketplaceParticipations", waits=[])
            seller = ("works: " + ", ".join(sorted({(m.get("marketplace") or {}).get("countryCode") or "?"
                                                    for m in pd.get("payload") or []}))) if ps == 200 else amazon_error(ps, pd)
            status, data = call("GET", "/orders/v0/orders", {"MarketplaceIds": MARKETPLACE, "MaxResultsPerPage": 5,
                                "CreatedAfter": (datetime.now(timezone.utc) - timedelta(days=3)).strftime(
                                    "%Y-%m-%dT%H:%M:%SZ")}, waits=[])
            if status == 429:
                return jsonify({"ok": True, "amazon_login": "token received", "seller_account": seller,
                                "order_list_answer": amazon_error(status, data),
                                "order_list": "Amazon busy right now (it allows about one order list a minute and the "
                                              "2-minute check shares it) - open this link again in 1-2 minutes, or "
                                              "see /amazon-in/status"})
            if status != 200:
                return jsonify({"ok": False, "amazon_login": "token received", "error": amazon_error(status, data)})
            orders = (data.get("payload") or {}).get("Orders") or []
            return jsonify({"ok": True, "amazon_login": "token received", "seller_account": seller,
                            "order_list": "works",
                            "newest_orders_last_3_days": [{"amazon_order": o.get("AmazonOrderId"),
                                                           "status": o.get("OrderStatus"), "date": o.get("PurchaseDate")}
                                                          for o in orders]})
        o = order_one(ext)
        if not o:
            return jsonify({"ok": False, "error": f"order {ext} not found at Amazon"})
        v, lines = order_values(o, order_items(ext))
        conn = _hooks["connect"]()
        try:
            r = apply_order(conn, o, save=False)
        finally:
            conn.close()
    except Exception as ex:
        return jsonify({"ok": False, "error": f"{type(ex).__name__}: {str(ex)[:300]}"})
    return jsonify({"ok": True, "nothing_saved": True, **r, "would_save": {k: str(x) for k, x in v.items()},
                    "products_found": [{"sku": x[0], "title": x[1], "qty": x[2], "unit_price": str(x[3])} for x in lines]})


def init(connect):
    """app.py gives the database connection; starts the 2-minute check when this site may run it."""
    _hooks["connect"] = connect
    if on():
        threading.Thread(target=loop, daemon=True, name="amazon-in").start()
        log(f"[AMAZON-IN] started: Amazon.ae orders come in (a check every {CHECK_SECONDS} s)")
    else:
        log("[AMAZON-IN] not started (Amazon keys not set, AMAZON_IN, or live site without AMAZON_IN=on)")
