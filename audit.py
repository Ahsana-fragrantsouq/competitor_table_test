"""
Change history  (QA FIX M6, 2026-12-02)
=======================================
User: "i need to do m6" -> chose: record ALL changes, written by the app on each save, shown on a
"Change history" page + a "History" link on each product card.

Every save button (price, LOP / MOP, Skip automatic price, links, suggestions, stock, barcode, Item Master
edit / create / delete, bundles, discount rate, brand rates, automatic brands, users ...) and every automatic
price update writes ONE row in ops.audit_log (database v2 design, 001_schema.sql):
    table_name   which list was changed       e.g. competitor_table, item_master, bundles, app_settings
    record_id    which row                     product id (rec... / new...), bundle id, setting name, brand ...
    action       insert / update / delete
    changed_by   the user who clicked (or "automatic" for runs without a person)
    changed_at   when
    old_values   ONLY the fields that changed, before   e.g. {"uae_price": 120}
    new_values   ONLY the fields that changed, after    e.g. {"uae_price": 115}
Not recorded: competitor downloads / matching runs (scrapers) - they change thousands of rows a day.

How a save uses it (2 lines around the change, same database transaction):
    ch = audit.track(cur, "competitor_table", "fi_record_id", fid)
    cur.execute("UPDATE competitor_table SET ...")
    ch.done()                                  # compares before / after and writes the changed fields
A problem in the history NEVER stops the save (SAVEPOINT). No ops.audit_log table in this database
(e.g. the production database before the move) -> nothing is written, the save works as before.

Page: /history                      all changes, newest first (admins)
      /history?record=rec...        one product / bundle / setting    ("History" link on each product card)
      &user=... &table=... &q=...   filters

Where things are:
  SECTION 1  settings        -> SKIP_FIELDS, HIDDEN_FIELDS, PER_PAGE, TABLE_LABELS
  SECTION 2  record changes  -> snap(), write(), track
  SECTION 3  page            -> HIST_HTML, /history
"""

import json
from datetime import date, datetime
from decimal import Decimal

import psycopg2.extras
from flask import Blueprint, request, render_template_string, g, has_request_context, redirect

audit_bp = Blueprint("audit", __name__)
_hooks = {}


def log(*a):
    """Print to the Render log (lines start with [AUDIT])."""
    print(*a, flush=True)


# ============================================================ SECTION 1: settings
# fields that change on every save by themselves -> never shown as a change
SKIP_FIELDS = {"updated_at", "loaded_at", "limits_at", "no_auto_at", "created_at", "edited_fields", "id",
               "limits_by", "no_auto_by", "updated_by", "created_by", "failed_logins", "locked_until", "last_login",
               "desc_created_at"}      # "who" is already in changed_by
# never written to the history at all (secrets)
HIDDEN_FIELDS = {"password_hash"}
PER_PAGE = 100
TABLE_LABELS = {
    "competitor_table": "Product (Competitor table)", "item_master": "Item Master",
    "bundles": "Bundle", "app_settings": "Setting",
    "brand_discount": "Brand rate", "brand_automation": "Automatic brand", "app_users": "User",
    "brand_sku": "Brand SKU",
}


def _json(v):
    """Value that fits in JSON (numbers, dates ...)."""
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    return v


def who(default="automatic"):
    """User who clicked; "automatic" when there is no person (background run)."""
    if has_request_context():
        return g.get("user") or default
    return default


# ============================================================ SECTION 2: record changes
_ready = {"ok": None}


def _has_table(c):
    """True when ops.audit_log exists (database v2). Remembered once it is found."""
    if _ready["ok"]:
        return True
    c.execute("SELECT to_regclass('ops.audit_log') IS NOT NULL")
    ok = bool(c.fetchone()[0])
    if ok:
        _ready["ok"] = True
    return ok


def snap(cur, table, key_col, key):
    """The row now (dict) or None. Reads inside the SAME transaction, so it sees changes not committed yet."""
    c = cur.connection.cursor()
    try:
        c.execute(f"SELECT to_jsonb(t) FROM {table} t WHERE {key_col} = %s LIMIT 1", (key,))
        r = c.fetchone()
        return r[0] if r else None
    finally:
        c.close()


def write(cur, table, record_id, old, new, by=None, action=None):
    """One history row with only the fields that changed. Returns True when a row was written.
    old None = new row (insert), new None = removed (delete). Never raises."""
    old = {k: _json(v) for k, v in (old or {}).items() if k not in HIDDEN_FIELDS} if old is not None else None
    new = {k: _json(v) for k, v in (new or {}).items() if k not in HIDDEN_FIELDS} if new is not None else None
    if old is None and new is None:
        return False
    if action is None:
        action = "insert" if old is None else "delete" if new is None else "update"
    if old is not None and new is not None:
        keys = [k for k in sorted(set(old) | set(new)) if k not in SKIP_FIELDS and old.get(k) != new.get(k)]
        if not keys:
            return False                                   # saved, but nothing really changed
        old, new = {k: old.get(k) for k in keys}, {k: new.get(k) for k in keys}
    elif old is not None:
        old = {k: v for k, v in old.items() if k not in SKIP_FIELDS and v is not None and v != ""}
    else:
        new = {k: v for k, v in new.items() if k not in SKIP_FIELDS and v is not None and v != ""}
    c = cur.connection.cursor()
    try:
        if not _has_table(c):
            return False
        c.execute("SAVEPOINT audit_write")
        try:
            c.execute("""INSERT INTO ops.audit_log (table_name, record_id, action, changed_by, old_values, new_values)
                         VALUES (%s, %s, %s, %s, %s, %s)""",
                      (table, str(record_id), action, by or who(),
                       psycopg2.extras.Json(old) if old is not None else None,
                       psycopg2.extras.Json(new) if new is not None else None))
            c.execute("RELEASE SAVEPOINT audit_write")
            return True
        except Exception as ex:
            c.execute("ROLLBACK TO SAVEPOINT audit_write")
            log(f"[AUDIT] {table} {record_id}: history not written ({str(ex)[:150]}) - the save itself is kept")
            return False
    except Exception as ex:                                # e.g. the transaction was already broken
        log(f"[AUDIT] {table} {record_id}: history skipped ({str(ex)[:150]})")
        return False
    finally:
        c.close()


class track:
    """ch = track(cur, table, key_col, key)  ->  change the row  ->  ch.done()"""

    def __init__(self, cur, table, key_col, key, record_id=None):
        self.cur, self.table, self.key_col, self.key = cur, table, key_col, key
        self.record_id = record_id if record_id is not None else key
        try:
            self.before = snap(cur, table, key_col, key)
        except Exception as ex:
            log(f"[AUDIT] {table} {key}: could not read the row before the change ({str(ex)[:120]})")
            self.before, self.cur = None, None

    def done(self, by=None, key=None):
        """key: the row's key when it was only known after an INSERT (e.g. a new bundle id)."""
        if self.cur is None:
            return False
        if key is not None:
            self.key = key
            self.record_id = key
        try:
            after = snap(self.cur, self.table, self.key_col, self.key)
        except Exception as ex:
            log(f"[AUDIT] {self.table} {self.key}: could not read the row after the change ({str(ex)[:120]})")
            return False
        return write(self.cur, self.table, self.record_id, self.before, after, by=by)


def write_many(cur, table, changes, by=None):
    """Many history rows in one go (e.g. "Load prices from Shopify"). changes = [(record_id, old dict, new dict)]
    with only the changed fields. Never raises. Returns rows written."""
    rows = [(table, str(rid), "update", by or who(), psycopg2.extras.Json({k: _json(v) for k, v in o.items()}),
             psycopg2.extras.Json({k: _json(v) for k, v in n.items()})) for rid, o, n in changes if o != n]
    if not rows:
        return 0
    c = cur.connection.cursor()
    try:
        if not _has_table(c):
            return 0
        c.execute("SAVEPOINT audit_write")
        try:
            psycopg2.extras.execute_values(c, """INSERT INTO ops.audit_log (table_name, record_id, action, changed_by,
                                                  old_values, new_values) VALUES %s""", rows, page_size=1000)
            c.execute("RELEASE SAVEPOINT audit_write")
            return len(rows)
        except Exception as ex:
            c.execute("ROLLBACK TO SAVEPOINT audit_write")
            log(f"[AUDIT] {table}: {len(rows)} history rows not written ({str(ex)[:150]}) - the save itself is kept")
            return 0
    except Exception as ex:
        log(f"[AUDIT] {table}: history skipped ({str(ex)[:150]})")
        return 0
    finally:
        c.close()


def track_many(cur, table, key_col, keys):
    """track() for several rows at once (e.g. brands saved together). Returns a function: call it after the change."""
    trackers = [track(cur, table, key_col, k) for k in keys]
    return lambda by=None: sum(1 for t in trackers if t.done(by=by))


# ============================================================ SECTION 3: page
HIST_HTML = """<!doctype html><html><head><title>Change history</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
 :root{--bg:#1c1b19;--card:#252420;--line:#3a3833;--text:#f2efe9;--muted:#a9a397;--gold:#d8b76e;--grey:#8b877f;
       --green:#8cc58c;--red:#e0806c}
 *{box-sizing:border-box}
 body{margin:0;background:var(--bg);color:var(--text);font-family:Roboto,-apple-system,Segoe UI,Arial,sans-serif}
 .page{max-width:920px;margin:0 auto;padding:22px 18px 40px}   /* same width as the other pages */
 h1{font-size:26px;margin:4px 0 14px}
 {{ nav_css|safe }}
 form.f{display:flex;gap:8px;flex-wrap:wrap;margin:10px 0 14px}
 form.f input,form.f select{background:var(--card);color:var(--text);border:1px solid var(--line);border-radius:8px;
   padding:7px 10px;font-size:14px;min-width:0}
 form.f button{background:var(--gold);color:#1c1b19;border:0;border-radius:8px;padding:7px 14px;font-weight:600}
 .info{color:var(--muted);font-size:14px;margin:8px 2px} .info a{color:var(--gold)}
 .wrap{overflow-x:auto}
 table{width:100%;border-collapse:collapse;font-size:14px}
 th,td{border-bottom:1px solid var(--line);padding:8px 6px;text-align:left;vertical-align:top}
 th{color:var(--muted);font-weight:500;font-size:12px;text-transform:uppercase;letter-spacing:.04em}
 td.when{white-space:nowrap;color:var(--grey);font-family:Consolas,monospace;font-size:12px}
 .act{font-weight:600} .act.insert{color:var(--green)} .act.delete{color:var(--red)} .act.update{color:var(--gold)}
 .rec a{color:var(--gold);text-decoration:none} .rec small{display:block;color:var(--muted)}
 .chg{margin:1px 0} .chg b{color:var(--muted);font-weight:500} .old{color:var(--red);text-decoration:line-through}
 .new{color:var(--green)} .pager a{color:var(--gold);margin-right:12px}
 .none{color:var(--muted);padding:40px 0;text-align:center}
</style></head><body>
{{ nav_html|safe }}
<div class="page">
<h1>Change history</h1>
<form class="f" method="get" action="/history">
  <input name="q" value="{{ q }}" placeholder="Product, SKU, bundle, setting ...">
  <input name="user" value="{{ user }}" placeholder="User">
  <select name="table"><option value="">All lists</option>
  {% for k, v in labels %}<option value="{{ k }}" {{ 'selected' if k == table }}>{{ v }}</option>{% endfor %}</select>
  {% if record %}<input type="hidden" name="record" value="{{ record }}">{% endif %}
  <button>Search</button>
</form>
<div class="info">{{ total }} change{{ '' if total == 1 else 's' }}{% if record %} for <b>{{ record_name or record }}</b>
 · <a href="/history">show all</a>{% endif %}. Times are UTC. Old value in red, new value in green.
 {% if not ready %}<br><b>The history table (ops.audit_log) is not in this database yet, so nothing is recorded.</b>{% endif %}</div>
{% if rows %}
<div class="wrap"><table>
<tr><th>When</th><th>Who</th><th>What</th><th>Which</th><th>Change</th></tr>
{% for r in rows %}<tr>
 <td class="when">{{ r.changed_at.strftime('%d %b %Y %H:%M') }}</td>
 <td>{{ r.changed_by or '-' }}</td>
 <td><span class="act {{ r.action }}">{{ {'insert':'Added','update':'Changed','delete':'Removed'}[r.action] }}</span><br>
     <small>{{ r.label }}</small></td>
 <td class="rec"><a href="/history?record={{ r.record_id|urlencode }}">{{ r.name or r.record_id }}</a>
     {% if r.name %}<small>{{ r.record_id }}</small>{% endif %}</td>
 <td>{% for k, o, n in r.changes %}<div class="chg"><b>{{ k }}:</b>
   {% if r.action != 'insert' %}<span class="old">{{ o }}</span>{% endif %}
   {% if r.action == 'update' %} → {% endif %}
   {% if r.action != 'delete' %}<span class="new">{{ n }}</span>{% endif %}</div>{% endfor %}</td>
</tr>{% endfor %}
</table></div>
<div class="pager">{% if page > 1 %}<a href="{{ link(page - 1) }}">← Newer</a>{% endif %}
{% if page < pages %}<a href="{{ link(page + 1) }}">Older →</a>{% endif %} Page {{ page }} of {{ pages }}</div>
{% else %}<div class="none">No changes found.</div>{% endif %}
</div></body></html>"""


def _show(v):
    """Value as text on the page."""
    if v is None or v == "":
        return "(empty)"
    if v is True:
        return "yes"
    if v is False:
        return "no"
    if isinstance(v, (list, dict)):
        t = json.dumps(v, ensure_ascii=False)
    else:
        t = str(v)
    return t if len(t) <= 300 else t[:300] + " ..."


@audit_bp.route("/history")
def history_page():
    """All recorded changes, newest first. Admins only."""
    if g.get("role") != "admin":
        log(f"[AUDIT] page refused: {g.get('user')} is not an admin")
        return redirect("/competitors")
    import competitors_page                                  # here = no import loop
    from urllib.parse import urlencode
    record = (request.args.get("record") or "").strip()
    user = (request.args.get("user") or "").strip()
    table = (request.args.get("table") or "").strip()
    q = (request.args.get("q") or "").strip()
    try:
        page = max(1, int(request.args.get("page", "1")))
    except ValueError:
        page = 1
    rows, total, ready, record_name = [], 0, False, None
    conn = _hooks["connect"]()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        counts = competitors_page.tab_counts(cur)
        cur.execute("SELECT to_regclass('ops.audit_log') IS NOT NULL AS ok")
        ready = cur.fetchone()["ok"]
        if ready:
            # product name / SKU for product rows (Item Master, or the Competitor table card when it was deleted)
            name_sql = """COALESCE((SELECT COALESCE(NULLIF(im.sku, '') || ' · ', '') || im.product_name
                                      FROM item_master im WHERE im.fi_record_id = a.record_id),
                                   (SELECT COALESCE(NULLIF(ct.sku, '') || ' · ', '') || ct.product_name
                                      FROM competitor_table ct WHERE ct.fi_record_id = a.record_id),
                                   (SELECT COALESCE(NULLIF(d.sku, '') || ' · ', '') || d.product_name
                                      FROM item_master_deleted d WHERE d.fi_record_id = a.record_id))"""
            if not all(_exists(cur, t) for t in ("item_master", "competitor_table", "item_master_deleted")):
                name_sql = "NULL"
            where, params = [], []
            if record:
                where.append("a.record_id = %s"); params.append(record)
            if user:
                where.append("a.changed_by ILIKE %s"); params.append(f"%{user}%")
            if table:
                where.append("a.table_name = %s"); params.append(table)
            if q:
                where.append(f"(a.record_id ILIKE %s OR ({name_sql}) ILIKE %s OR a.old_values::text ILIKE %s "
                             f"OR a.new_values::text ILIKE %s)")
                params += [f"%{q}%"] * 4
            w = ("WHERE " + " AND ".join(where)) if where else ""
            cur.execute(f"SELECT COUNT(*) AS n FROM ops.audit_log a {w}", params)
            total = cur.fetchone()["n"]
            cur.execute(f"""SELECT a.*, ({name_sql}) AS name FROM ops.audit_log a {w}
                            ORDER BY a.changed_at DESC, a.id DESC LIMIT %s OFFSET %s""",
                        params + [PER_PAGE, (page - 1) * PER_PAGE])
            rows = cur.fetchall()
            if record:
                cur.execute(f"SELECT ({name_sql}) AS name FROM (SELECT %s::text AS record_id) a", (record,))
                record_name = cur.fetchone()["name"]
    finally:
        conn.close()
    for r in rows:
        old, new = r["old_values"] or {}, r["new_values"] or {}
        r["changes"] = [(k, _show(old.get(k)), _show(new.get(k))) for k in sorted(set(old) | set(new))]
        r["label"] = TABLE_LABELS.get(r["table_name"], r["table_name"])
    pages = max(1, -(-total // PER_PAGE))
    base = {k: v for k, v in (("record", record), ("user", user), ("table", table), ("q", q)) if v}

    def link(p):
        return "/history?" + urlencode({**base, "page": p})
    log(f"[AUDIT] page shown to {g.get('user')}: {total} changes" + (f" for {record}" if record else ""))
    return render_template_string(HIST_HTML, nav_html=competitors_page.render_nav("item", "im-changes", counts),
                                  nav_css=competitors_page.NAV_CSS, rows=rows, total=total, page=page, pages=pages,
                                  record=record, record_name=record_name, user=user, table=table, q=q, ready=ready,
                                  labels=sorted(set(TABLE_LABELS.items()), key=lambda kv: kv[1]), link=link)


def _exists(cur, name):
    cur.execute("SELECT to_regclass(%s) IS NOT NULL AS ok", (name,))
    return cur.fetchone()["ok"]


def init(connect):
    """connect() -> new Postgres connection (app.pg_conn)."""
    _hooks["connect"] = connect
    log("[AUDIT] Linked to app.py: every save -> ops.audit_log, page /history")
