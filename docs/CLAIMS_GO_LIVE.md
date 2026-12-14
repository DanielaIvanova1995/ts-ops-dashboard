# Claims (Aftersales) module — go-live checklist

Everything is built and deployed but **inert**. The module does nothing until the steps below are
done. `supabase_db` helpers are gated by `configured()` and fail soft, so until the tables exist the
`/api/claims*` routes simply return empty. Work top to bottom; you can stop after step 4 and still
have a working manual module (dashboard + create + Monday sync). Steps 5–7 switch on the automated
intake and alerts.

---

## 1. Create the Supabase tables (required — nothing works without this)

Open the Supabase project that backs TradeHub → **SQL editor** → paste and run the whole SQL block
in [`docs/SUPABASE_CLAIMS.md`](SUPABASE_CLAIMS.md). It creates 6 tables (`claims`, `claim_lines`,
`claim_events`, `claim_credit_links`, `supplier_return_terms`, `claim_credit_pending`) and their
indexes. Safe to re-run — every statement is `create table if not exists`.

**Check:** open the Claims page in TradeHub. The dashboard should load with empty counts instead of
an error.

---

## 2. Grant staff access to the module

In TradeHub **Users**, give Megan (and anyone else who works claims/returns) the **claims** module.
The nav item is hidden for users who don't have it.

---

## 3. Set the Render environment variables

Render → TradeHub API service → **Environment**. Add what you need, then let it redeploy.

| Var | When to set | What it does |
|---|---|---|
| `TRADEHUB_INTAKE_KEY` | Step 5 | Bearer token the intake skill sends on `POST /api/claims`. If unset, the skill falls back to the shared `X-TradeHub-Key`. |
| `MONDAY_SIGNING_SECRET` | Step 4 | Verifies `POST /api/monday/webhook`. If unset the webhook is accepted **without** a signature check — fine for testing, set it once wired. |
| `SHOPIFY_WEBHOOK_SECRET` | Step 6 | Verifies `POST /api/shopify/returns-webhook` (HMAC). If unset the webhook is accepted without the check. |
| `CLAIMS_ALERTS_LIVE` | Step 7 | **Kill switch for auto-actions.** Leave unset → alerts stay dry-run (digest + previews only, nothing written to Monday). Set truthy → alerts may set AfterSales "Delayed Resolution" and post the Natasha listing-fix / digest updates. |
| `CLAIMS_DIGEST_ITEM` | Step 7 | Monday item id the daily digest is posted to as an update. If unset, the digest is only returned by the API, not posted. |

The Monday write token (board 1786542990) and the Shopify token are already on the service.

---

## 4. Wire the Monday webhook (claim + return stage sync)

Create a Monday webhook/integration that POSTs **"when a column changes"** to
`https://<tradehub-api>/api/monday/webhook` for board **1786542990**, for these two columns:

- **AfterSales** (`status_1__1`) → drives **claim** stages
- **Customer Stage** (`color_mktyyf7w`) → drives **return** stages

Monday sends a `challenge` on the first call; the endpoint echoes it back automatically. Then set
`MONDAY_SIGNING_SECRET` (step 3) to the integration's signing secret.

**Check:** change the AfterSales label on a test item → the matching claim's stage updates in
TradeHub within a few seconds.

---

## 5. Point the intake skill at the API (email-based claims + returns)

Set `TRADEHUB_INTAKE_KEY` (step 3), then update the **`aftersales-claim-intake`** skill so it sends
`POST /api/claims` with `Authorization: Bearer <TRADEHUB_INTAKE_KEY>`. Claims come through with the
claim `type` (missing/wrong/damaged/faulty/not_as_described); returns from the Meg - Returns folder
come through with `type: "return"`.

**Check:** run the skill on one real email → a claim/return appears in the Claims list, linked to the
right order.

---

## 6. Wire the Shopify returns webhook (customer-initiated returns)

Shopify admin → **Settings → Notifications → Webhooks** (or the app) → create a webhook on the
**Return request** topic (optionally also **Return approve**) pointing at
`https://<tradehub-api>/api/shopify/returns-webhook`. Copy its signing secret into
`SHOPIFY_WEBHOOK_SECRET` (step 3). TradeHub resolves the order number from the payload and creates a
`type=return` case, deduped against any open return already on that order.

**Check:** fire a test return request → a return case appears with the 14-day window applied.

---

## 7. Switch on alerts (daily digest + auto-chases)

1. First run it **dry** to see what it would do: `POST /api/claims/alerts/run?dry_run=true`. Read the
   returned digest and the previewed actions.
2. Schedule a **daily** call to `POST /api/claims/alerts/run?dry_run=false` (a Make scenario or a
   Render cron, early morning). With `CLAIMS_ALERTS_LIVE` unset it still only produces the digest —
   nothing is written — so it is safe to schedule before you flip the switch.
3. When you're happy, set `CLAIMS_DIGEST_ITEM` (where the digest posts) and `CLAIMS_ALERTS_LIVE`
   (step 3) to turn on the auto-actions.

The module **never sends email.** Live alerts only: set AfterSales → "DG/WG Delayed Resolution",
post the Natasha listing-fix update (deduped), and post the digest to the Monday item. Customer and
supplier chasing stays with Megan.

---

## 8. Cutover (Phase 4 — no code, ~2 weeks)

Once 1–7 are live and Megan is logging through TradeHub: every new claim/return goes through the
module, and manual logging in the old Monday columns stops. The old columns stay as the *display*
(TradeHub writes them); they are no longer hand-edited. Review after two weeks, then retire any
columns the module no longer needs.

---

### Quick reference — endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/claims/dashboard` | 7 views + alerts + digest preview |
| GET | `/api/claims/digest` | digest text only |
| POST | `/api/claims` | create a claim/return (intake skill) |
| POST | `/api/claims/alerts/run?dry_run=` | run alerts (schedule daily) |
| GET | `/api/claims/credit-pending` | credit notes awaiting a manual link |
| POST | `/api/claims/credit-pending/{id}/link` · `/dismiss` | resolve a pending credit |
| POST | `/api/claims/credit-match` | credit-note auto-link hook (from invoice matching) |
| GET/POST | `/api/claims/return-terms` | per-supplier return terms |
| POST | `/api/monday/webhook` | Monday stage sync (claims + returns) |
| POST | `/api/shopify/returns-webhook` | Shopify return requests → return cases |
