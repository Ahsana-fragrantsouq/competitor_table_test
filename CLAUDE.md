# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Fragrant Souq's **Competitor Table** service: a Flask app (deployed on Render, started by gunicorn) that downloads competitor perfume shops (UAE, prices in AED) into Postgres, matches them to our products, works out the least competitor price and a suggested price, and pushes prices and stock to Shopify. The UI is server-rendered HTML built inside Python (mainly `competitors_page.py`). There is no build step, no test suite and no linter.

**This repo is the TEST copy.** It runs the same code as production with `TEST_SITE=on`, its own database copy, and `SHOPIFY_SHOP`/`SHOPIFY_API_TOKEN` pointing at the **dev store (devfragrantsouq)**. Don't add code paths that touch the live store or the production database (`french_fragrance_db`, see `DB_IS_PRODUCTION` in `app.py`) when `TEST_SITE` is on.

## Commands

```bash
pip install -r requirements.txt              # flask, requests, gunicorn, psycopg2-binary, curl_cffi
python app.py                                # local run on $PORT (default 5000); needs FF_DATABASE_URL etc.
python suggested_price.py                    # self-test of the suggested-price rule (the only built-in test)
python sql.py "SELECT ... FROM competitor_table WHERE sku = 'X'"   # one-off SQL; reads FF_DATABASE_URL from daily_update.bat
python daily_update.py --test                # RUN 1 dry run (PC only, prints, saves nothing)
python daily_update.py --shop es | --brands "Dior,Chanel" | --full-lists --force
```

Shop jobs are started from the browser: `/<shop>/test?secret=RUN_SECRET` (reads page 1 only, saves nothing), then `/<shop>/run?secret=...`, then `/competitor/match-<prefix>?secret=...`. Progress is at `/<shop>/status`. The full ordered list is in the docstring at the top of `app.py`. Parts of that docstring are out of date (it still talks about Airtable), so go by the code.

## Architecture

**`app.py` is the hub** (~3,700 lines). It's split into numbered `SECTION n` comments (the file map is at the top of the file). It holds the matching logic (`match_one`), the `SHOPS` registry (prefix, loader and `trust_barcode` for each competitor), loading our products (`ct_load_fi`), the price SQL (`LEAST_SQL`, `SUGGEST_SQL`), background workers with a single `run_lock`, and most routes. Every other page or job is its own module exposing a Flask `Blueprint`, imported and registered in SECTION 1. A new page means a new file plus registering its blueprint there.

**Competitor shop modules** (`samawa_catalog.py`, `amberiya.py`, `ajmal.py`, …) each download one shop into `<shop>_catalog` and expose `/test`, `/run` and `/status`. Each shop has a 2-letter prefix (`vp`, `aj`, `on`, `am`, `ng`, `jm`, `ah`, …), used as the column prefix in `competitor_table` (`<prefix>_link`, `<prefix>_price`, stock). Adding a shop touches: the shop module, the `SHOPS` entry plus its `*_entries_from_db` loader in `app.py`, `SHOP_LISTS`/`COMPETITORS` in `db_triggers.py`, and the tabs in `competitors_page.py`. "Brands Store" shops and the shops listed as "NOT LINKED" (near SECTION 2) are downloaded and shown, but they are left out of matching and least price.

**`*_scraper.py` files run on the PC, not on Render.** Some shops block Render or need a real Chrome (`bp_scraper.py`, `es_scraper.py`, `on_scraper.py`, …). `daily_update.py` has two runs:
- RUN 1: Windows Task Scheduler runs `daily_update.bat` (gitignored; holds the DB URL and secret) on the PC.
- RUN 2: `run2_scheduler()` runs as a thread inside the website. `app.py` starts it at import, and `RUN2_SCHEDULER=off` disables it.

**Pricing pipeline.** The single rule is in `suggested_price.py`: cheapest in-stock competitor price minus X% (`discount_rate.py`), rounded half-up, then clamped to LOP/MOP (`price_limits.py`). **The same rule exists in three places**: `suggested_price.py`, `SUGGEST_SQL`/`price_limits.clamp_sql` in `app.py`, and the Postgres triggers in `db_triggers.py`. Change all three together. The triggers recalculate automatically:
- Trigger A: a competitor list's price changes, and the new price is copied into `competitor_table`.
- Trigger B: a row in `competitor_table` changes, and its least and suggested price are recalculated.

`price_triggers.recalc_product()` does the same for one product in Python. `skip_auto.py` excludes a product from automatic price updates.

**Airtable has been removed** (`AIRTABLE_ON`, default off). Our product list is now the `item_master` table (`item_master.py`, `item_create.py`, `item_edit.py`). Prices, barcodes and stock go straight to Shopify through the Admin GraphQL helpers in `shopify_create.py`/`item_edit.py` (`shopify_set_prices`, `shopify_set_uae_price`). Every Airtable write is guarded by `in_airtable(fid)`, which returns False when Airtable is off or on the test site. Product ids are `rec…` (from Airtable) or `new…` (created here).

**Database v2 (in progress, design of 25 Nov 2026).** New tables are built *next to* the old ones in 8 Postgres schemas (`ops`, `core`, `competitor`, `pricing`, `sales`, `crm`, `purchasing`, `extractor`). `db_v2/NNN_*.sql` are numbered migrations, each run once (tracked in `public.newdb_migrations`); never edit one that has run, add a new file. `newdb.py` applies them and copies reference data (`/newdb/test` = dry run that rolls back, `/newdb/run`, `/newdb/status`), and refuses to run on `french_fragrance_db`. `/newdb-cost/test|run` imports Airtable "Cost" into `core.cost_history` (read-only on Airtable). Step 3: `/newdb-shops/test|run?shops=...` copies the old `<shop>_catalog` tables into `competitor.listings` (price always with VAT), and a background thread in `newdb.py` copies changed catalog rows every 15 minutes (`NEWDB_SYNC=off` stops it; `/newdb-sync/run` runs it now). Scrapers still write only to the old catalogs. Step 4: `/newdb-matches/test|run` copies `competitor_table` links/suggestions/rejected into `competitor.matches` / `match_suggestions` (the 15-minute thread mirrors them too). Step 5: `/newdb-compare/run[&ignore_age=1]` compares old vs new suggested price (read-only); the Competitor table page (only that tab, only its own request) reads view `pricing.competitor_table` = old table with `suggested_price` / `least_price` / `least_priced_website` from `pricing.v_suggested_price` (`newdb.use_new_prices`, switch `PAGE_READS_NEW_PRICES`). Everything else (Update price, automatic brands, Shopify, triggers) still uses `public.competitor_table`. Step 6 (in progress): `/newdb-bundles/test|run` copies the old `bundles` table once into `sales.bundles` + `sales.bundle_items` (same ids; a second bundle with the same SKU is a duplicate and is left out, also on "Load bundles from Airtable"; junk-record bundle left out); after that SAVED report the Bundles page (`bundle.py` SECTION 2b, `use_new`, switch `BUNDLES_NEW_TABLES`) reads/saves the new tables and works out the bundle price live, while product name/price/stock still come from `item_master` + `competitor_table`. Item Master move (`/newdb-items/test|run`, `newdb.py` SECTION 3i): copies the latest `item_master` into `core.products` / `product_listings` / `stock_levels` / `product_images`, renames the old table to `item_master_old` (backup) and creates a VIEW `public.item_master` with the same columns plus an INSTEAD OF trigger (`item_master_write`) that sends every INSERT/UPDATE/DELETE into the core tables. So after the run all existing `item_master` SQL keeps working but reads and writes the new tables; never ALTER/INDEX `item_master` then (`newdb.item_master_moved()`, `item_master.create_table()` guard it), and `/item-master/load` (Airtable) is off. Photo extractor (step 6c): the old separate "Perfume Photo Extractor" app now lives in `extractor.py` (`/extractor/...`, screens in `extractor_templates/extractor/`, same screens as the old app, only links changed) and saves to `extractor.batches` / `items` / `corrections` + physical shops in `competitor.shops`; Generate SKU goes through `item_create` (Brand SKU counter, `item_master` view). `/newdb-extractor/test|run` (`newdb.py` SECTION 3j) copies the old app's database once (env `EXTRACTOR_OLD_DATABASE_URL`, read only). Role management (test site, 2026-12-11): `/newdb-users/test|run` (`newdb.py` SECTION 3k) moves the logins from `app_users` (renamed `app_users_old`) into `ops.users`; after that each role's ticked permissions (`ops.role_permissions`, page Settings → Role management = `roles.py`) control every page and button: code checks `auth.can("items.edit")` (also `{% if can('...') %}` in pages, and `auth.PATH_PERMISSIONS` for pages/job links); `auth.is_admin()` now means `users.manage`. Before the run: admin = all, user = `competitor.view` + `pricing.update`. Item Master, Bundles and CRM have separate `.view` (tick next to the heading) / `.create` / `.edit` / `.delete` permissions (2026-12-19; `auth.SPLIT_PERMISSIONS` adds them once and gives them to the roles that had the old ones). Since 2026-12-31 every menu page has its own permission: `shops.view`, `brandstore.view`, `settings.view/pricing/automate/orders`, `runs.view`, `history.view`, `brands.*`, `orders.*`, `customers.*`, `whatsapp.view`, `extractor.view/create/edit/delete`; the old `crm.view/create/edit/delete` and `extractor.use` are `auth.RETIRED` (kept in the database, never checked). A new page needs a line in `auth.PATH_PERMISSIONS`, `SPLIT_PERMISSIONS`, `ALL_PERMISSIONS` and `roles.py`. CRM and purchasing pages are not built yet; steps 7–8 not done. Only do what the design files say; ask before adding anything else.

**Other cross-cutting pieces:**
- `auth.py`: logins stored in the `app_users` table (admin/user roles). Everything except `/`, `/login` and the secret-protected run/status/test URLs needs a login.
- `safe_output.py`: must be imported first in `app.py`. It stops stuck stdout from causing 500s under gunicorn.
- Edit modules (`link_edit.py`, `new_link.py`, `barcode_edit.py`, `stock_edit.py`, `bundle.py`): admin-only POST endpoints behind the buttons on the product cards.
- `app_settings` table: stores run progress and settings.

## Environment variables

`FF_DATABASE_URL` (Postgres), `RUN_SECRET`, `SECRET_KEY`, `TEST_SITE`, `SHOPIFY_SHOP`, `SHOPIFY_API_TOKEN` (or `SHOPIFY_CLIENT_ID`/`SHOPIFY_CLIENT_SECRET`), `SHOPIFY_API_VERSION`, `AIRTABLE`, `RUN2_SCHEDULER`, `BR_QUICK_CHECK`, `MATCH_THRESHOLD` (name-match score, default 0.85), `SUGGESTIONS`, `RESET_ADMIN` (emergency admin reset), `OUR_SITE`.

## Code conventions in this repo

- Comments and docstrings use plain, non-technical English for a non-developer owner. When behaviour changes because the user asked, add a dated comment quoting the request, e.g. `# TEST SITE (2026-11-24, user: "..."): ...`. Follow that style.
- Long jobs run in background threads that update a status dict polled by `/status` routes. Only one long job runs at a time (`run_lock`).
- Postgres access is raw `psycopg2` with `execute_values` for bulk upserts. Tables are created on demand with `CREATE TABLE IF NOT EXISTS` / `to_regclass(...)` checks. There are no migrations.
- `database doc.docx` documents the database tables.
