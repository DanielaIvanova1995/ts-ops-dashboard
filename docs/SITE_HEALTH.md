# Site Health — TradeHub website monitoring

A feature that watches the Shopify store and turns problems into **tasks** you work through in the hub.
Built in phases. **Phase 1 = live product checks.** It is **switched OFF by default** — nothing runs on
its own until you turn it on (planned: the new year), so it costs nothing extra until then.

## What Phase 1 checks (per product)
Plain rule checks, no AI needed:
- **Missing main image** / **too few images**
- **Images missing alt text** *(Claude can draft fixes later)*
- **Thin / missing description** *(Claude can draft)*
- **Missing SEO title / description** *(Claude can draft)*
- **Not in any collection**
- **£0 / missing price**
- **Selling below cost** *(high severity)*
- **Low margin** — below the **15% target** (ex VAT). Sell = Shopify price; cost = cheapest Airtable
  cost (from `pricing_lookup.json`). Editable in settings.

Each finding becomes a **task** with the product link, the issue, the suggested fix, a severity, and a
**"Claude can fix" / "Needs a human"** badge. Tasks de-duplicate, **auto-close when fixed**, and a
**dismissed** task stays dismissed.

## On / off switch
Stored in Supabase `app_config` under key `site_health`:
```json
{ "enabled": false, "min_images": 2, "min_desc_chars": 60, "margin_min": 15 }
```
`enabled: false` = dormant (no webhooks, no scheduled scans, no cost). Set `enabled: true` to go live.
You can still run an **on-demand scan** any time from the hub, even while dormant, to try it.

## The one table to create (Supabase SQL editor)
```sql
create table if not exists site_tasks (
  key          text primary key,                 -- "<kind>:<entity_id>:<check_type>"
  kind         text not null,                     -- 'product' (later: order/homepage/theme/speed/ad)
  entity_id    text not null,
  entity_title text,
  entity_url   text,
  check_type   text not null,
  severity     text,                              -- high | medium | low
  fixable      text,                              -- claude | human
  title        text,
  detail       text,
  fix          text,
  status       text not null default 'open',      -- open | fixed | dismissed | approved
  first_seen   timestamptz not null default now(),-- set once, never overwritten
  last_seen    timestamptz not null default now(),
  resolved_at  timestamptz,
  data         jsonb
);
create index if not exists site_tasks_kind_status on site_tasks (kind, status);
create index if not exists site_tasks_entity on site_tasks (entity_id);
```

## Phase 2 — order checks (below cost / low margin)
The **Orders** tab checks recent paid orders for sales **below cost or under target margin — after
discounts** (what product-level checks miss, since a discount code is applied at the order). Net uses
the order's `currentSubtotalPriceSet` (line items minus discounts and returns, ex-VAT, excludes
shipping); cost uses the same `pricing_lookup.json` cheapest cost as Phase 1 (SKU match is tolerant of
the Shopify `TSO` prefix). It only flags when it has cost data for the order's lines, so missing prices
never cause a false "below cost". These are **review** (human) tasks — the fix is to check the product
price / discount, not an automated write. Lookback window = `order_days` (default 30) in settings.

## Phase 3 — homepage check (`Homepage` tab)
Checks the live homepage (the shop's primary domain) loads and has content, plus a cheap Claude (Haiku)
pass that flags anything **expired or out of season for today** — an ended sale, stale seasonal copy, a
passed delivery cut-off, an old year. Human review tasks (kind='homepage'); never touches the theme.

## Phase 4 — speed check (`Speed` tab)
Measures **Core Web Vitals** via Google PageSpeed Insights on the homepage + the all-products page, and
flags a low performance score, slow LCP, or high CLS, each linking to the full report. Human review
tasks (kind='speed'); read-only. **Needs a free `PAGESPEED_API_KEY`** (Google Cloud → enable PageSpeed
Insights API → create key → set it in Render env): without a key the shared quota 429s and the scan
reports an error rather than measuring. Thresholds (`perf_min`, `lcp_max`, `cls_max`) are in settings.

## Daily digest
`/site/digest` returns open/high counts across Products, Orders, Homepage and Speed — shown as the
"Site at a glance" strip at the top of the hub. On-demand only (no auto-email yet).

## How it's wired (for maintenance)
- `site_health.py` — the product check engine: `scan(limit)` fetches products from the Shopify Admin
  API and runs the rule checks; `check_product(p)` is the per-product logic.
- `site_health_orders.py` — the order check engine: `scan_orders(days, limit)` fetches recent paid
  orders; `check_order(o)` is the per-order below-cost / low-margin logic.
- `site_health_homepage.py` — homepage check (`scan_homepage`); `site_health_speed.py` — speed check
  (`scan_speed`, PageSpeed Insights). Endpoints: `/site/{orders,homepage,speed}/scan` (+ `-status`),
  `/site/digest`. All share the kind-aware `site_task_*` store and the one hub page (tab per kind).
- `supabase_db.py` — `site_task_sync(...)` reconciles one entity's findings into tasks (open / close /
  leave-dismissed); `site_tasks_list`, `site_task_set_status`, `site_tasks_summary` for the hub.
- API endpoints + the `products/*` webhook + the hub's **Site Health** tab are added next (still dormant).

## Safety (hard rules, all phases)
Never auto-change a price, publish a theme, or bulk-edit products. Product-data fixes go out only in
batches you approve; theme changes only on an unpublished duplicate theme you preview first. Every
change is logged before/after so it can be undone.

## To pause / restart
Set `site_health.enabled` to `false` in `app_config` (or in the hub settings) — everything stops. No
data is lost; turning it back on resumes. Nothing here can change the live site on its own.
