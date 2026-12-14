# Supabase schema — Claims (Aftersales) Module, Phase 1

Run this **once** in the Supabase SQL editor (project that backs TradeHub) before the claims
endpoints are used. Everything is inert until these tables exist — `supabase_db` helpers are gated by
`configured()` and fail soft, and `api/main.py` only touches them on the `/api/claims*` routes.

The tables mirror the data model in the **Tradehub Claims Module — Technical Spec**. Two columns are
added beyond the spec to support the dashboard's *Not synced* view: `claims.synced` and
`claims.sync_error`.

```sql
-- 1. claims --------------------------------------------------------------
create table if not exists claims (
  id                        uuid primary key default gen_random_uuid(),
  claim_ref                 text unique,              -- CL-00001
  order_no                  text,                     -- base order number, e.g. 33071
  sub_order                 text,                     -- Monday item name, e.g. 33071-2
  monday_item_id            bigint,
  shopify_order_id          text,
  customer_name             text,
  customer_email            text,
  type                      text,                     -- missing|wrong|damaged|faulty|not_as_described|return
  supplier                  text,
  supplier_route            text,                     -- po_thread|email|portal|unknown
  supplier_contact          text,
  delivered_at              date,
  reported_at               timestamptz,
  reported_at_delivery      boolean default false,    -- shortage flagged to driver/supplier at delivery
  within_48h                boolean,
  stage                     text default 'new',
  resolution                text,                     -- replacement|part_replacement|refund|part_refund|credit_only|goodwill|rejected
  photos                    text,                     -- received|requested|not_needed
  replacement_etd           date,
  customer_last_updated_at  timestamptz,
  supplier_last_contacted_at timestamptz,
  supplier_last_reply_at    timestamptz,
  next_action               text,
  next_action_due           date,
  owner                     text,
  decision_needed           text,
  refund_gbp                numeric,
  extra_cost_gbp            numeric,
  credit_expected_gbp       numeric,
  credit_received_gbp       numeric default 0,
  net_cost_gbp              numeric,
  listing_fix_needed        boolean default false,
  review_requested          boolean default false,    -- picks Case Closed Review vs No Review
  source_message_ids        text[],
  -- returns-only fields (Phase 5; created now so the table is stable)
  return_reason             text,
  unopened                  boolean,
  return_to                 text,                     -- supplier|TSO
  collection_date           date,
  restocking_fee_gbp        numeric,
  deductions_gbp            numeric,
  -- sync state (dashboard "Not synced")
  synced                    boolean default true,
  sync_error                text,
  created_at                timestamptz default now(),
  updated_at                timestamptz default now(),
  closed_at                 timestamptz
);
create index if not exists claims_order_no_idx on claims(order_no);
create index if not exists claims_stage_idx    on claims(stage);
create index if not exists claims_supplier_idx on claims(supplier);
create index if not exists claims_monday_idx   on claims(monday_item_id);

-- 2. claim_lines (what is affected) --------------------------------------
create table if not exists claim_lines (
  id             uuid primary key default gen_random_uuid(),
  claim_id       uuid references claims(id) on delete cascade,
  sku            text,
  product_title  text,
  qty_ordered    int,
  qty_affected   int,
  unit_sell_gbp  numeric,
  unit_cost_gbp  numeric,
  note           text
);
create index if not exists claim_lines_claim_idx on claim_lines(claim_id);

-- 3. claim_events (history) ----------------------------------------------
create table if not exists claim_events (
  id         uuid primary key default gen_random_uuid(),
  claim_id   uuid references claims(id) on delete cascade,
  at         timestamptz default now(),
  actor      text,          -- megan|skill|tradehub|monday
  kind       text,          -- customer_in|customer_draft|customer_out|supplier_draft|supplier_out|supplier_reply|stage_change|note|credit_linked
  summary    text,
  ref        text           -- message id, credit note number or Monday update id
);
create index if not exists claim_events_claim_idx on claim_events(claim_id, at desc);

-- 4. claim_credit_links --------------------------------------------------
create table if not exists claim_credit_links (
  id               uuid primary key default gen_random_uuid(),
  claim_id         uuid references claims(id) on delete cascade,
  credit_note_no   text,
  supplier         text,
  amount_gbp       numeric,
  matched_by       text,          -- auto|manual
  invoice_match_id text,
  at               timestamptz default now()
);
create index if not exists claim_credit_links_claim_idx on claim_credit_links(claim_id);

-- 5. supplier_return_terms (edited in Tradehub) --------------------------
create table if not exists supplier_return_terms (
  supplier                 text primary key,     -- Monday Supplier label
  customer_restocking_pct  numeric default 25,   -- what TSO charges the customer
  supplier_restocking_pct  numeric,              -- what the supplier charges TSO, when known
  accepts_returns          boolean default true,
  notes                    text,
  updated_at               timestamptz default now()
);

-- 6. claim_credit_pending (credit notes awaiting a manual link — Phase 3) -
create table if not exists claim_credit_pending (
  id                  uuid primary key default gen_random_uuid(),
  credit_note_no      text,
  supplier            text,
  order_no            text,                      -- base order number
  amount_gbp          numeric,
  invoice_match_id    text,
  reason              text,                      -- several_claims | no_expected | gap | no_claim
  candidate_claim_ids text[],                    -- claims it might belong to
  status              text default 'open',       -- open | linked | dismissed
  received_at         timestamptz default now(),
  resolved_at         timestamptz,
  resolved_claim_id   uuid
);
create index if not exists credit_pending_status_idx on claim_credit_pending(status);
create index if not exists credit_pending_note_idx   on claim_credit_pending(credit_note_no);
```

## Render environment variables

| Var | Purpose |
|---|---|
| `TRADEHUB_INTAKE_KEY` | Bearer token the `aftersales-claim-intake` skill sends on `POST /api/claims`. If unset, the skill can use the shared `X-TradeHub-Key` instead. |
| `MONDAY_SIGNING_SECRET` | Verifies `POST /api/monday/webhook`. If unset, the webhook is accepted without signature check (set it once the webhook is wired up). |
| `SHOPIFY_WEBHOOK_SECRET` | Verifies `POST /api/shopify/returns-webhook` (Shopify return requests → return cases). If unset, the webhook is accepted without an HMAC check. |

Monday API write token (board 1786542990) and the Shopify token already exist on the service.

## Monday webhook (board 1786542990)

Create a Monday integration/webhook that POSTs **column value changed** for the **AfterSales**
(`status_1__1`) and **Customer Stage** (`color_mktyyf7w`) columns to
`https://<tradehub-api>/api/monday/webhook`. On the first call Monday sends a `challenge`; the
endpoint echoes it back automatically. AfterSales labels drive claim stages; Customer Stage labels
drive return stages (Return Request / Return Accepted … / Returned to Supplier / Refund Required /
Refunded).

## Shopify returns webhook (Phase 5)

Create a Shopify webhook for the **Return request** (and optionally **Return approve**) topics
pointing at `https://<tradehub-api>/api/shopify/returns-webhook`. TradeHub resolves the order
number from the payload and creates a `type=return` case (deduped against any open return on the
order). Set `SHOPIFY_WEBHOOK_SECRET` to the webhook's signing secret to enforce the HMAC check.
The `aftersales-claim-intake` skill creates email-based returns (Meg - Returns folder) by sending
`POST /api/claims` with `type: "return"`.
