"""Supabase backend — Platform Phase 1 (durable state in Postgres instead of Monday-item hacks
and the host's wiped disk).

FEATURE-FLAGGED: everything here is inert unless SUPABASE_URL + SUPABASE_SERVICE_KEY are set, so
the app behaves EXACTLY as before until the project is connected. `configured()` gates every caller,
and each write is best-effort (a Supabase hiccup never breaks the app — it falls back to the current
Monday storage). Nothing here changes live behaviour on its own.

First slices (see docs/SUPABASE_PHASE1.md for the schema + setup):
  - reconciliations  : saved statement reconciliations (real history, not one snapshot per supplier)
  - qbo_tokens       : the QuickBooks refresh/access token (off the Monday-item hack)
  - vendor_map       : learned statement-supplier -> QuickBooks vendor mappings
  - audit_log        : who did what, when (append-only)
"""
from __future__ import annotations

import datetime as _dt

from data_sources import get_secret          # reuse the quote/whitespace-tolerant secret reader

_CLIENT = None


# Accept the common env-var spellings, so it connects however the key was named on the host
# (the Supabase dashboard calls it 'service_role' / 'Secret key'; people name the var various ways).
_URL_NAMES = ("SUPABASE_URL", "SUPABASE_PROJECT_URL")
_KEY_NAMES = ("SUPABASE_SERVICE_KEY", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_SECRET_KEY",
              "SUPABASE_KEY")


def _supabase_url():
    for n in _URL_NAMES:
        v = get_secret(n)
        if v:
            return v
    return None


def _supabase_key():
    for n in _KEY_NAMES:
        v = get_secret(n)
        if v:
            return v
    return None


def configured() -> bool:
    """True only when a Supabase project is wired up. Callers use this to decide whether to use
    Supabase or fall back to the existing Monday/disk storage."""
    return bool(_supabase_url() and _supabase_key())


def _client():
    global _CLIENT
    if _CLIENT is None:
        from supabase import create_client        # imported lazily so the app runs without the lib
        _CLIENT = create_client(_supabase_url(), _supabase_key())
    return _CLIENT


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def _json_safe(o):
    """Make a value valid JSON for a jsonb column: NaN/Infinity → null (they aren't valid JSON and
    make PostgREST 400), and anything non-primitive (datetime, Decimal, numpy, sets…) → str."""
    import math
    if isinstance(o, bool) or o is None or isinstance(o, (str, int)):
        return o
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if isinstance(o, dict):
        return {str(k): _json_safe(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_json_safe(v) for v in o]
    return str(o)


# ---- Saved reconciliations (first slice) ----------------------------------------------------
def recon_save(vid: str, snapshot: dict) -> bool:
    """Append a reconciliation snapshot for a QuickBooks vendor id. Keeps history (one row per
    save) rather than overwriting. Best-effort; returns True on success."""
    if not configured():
        return False
    try:
        _client().table("reconciliations").insert({
            "vendor_id": str(vid),
            "supplier": snapshot.get("supplier"),
            "saved_at": _now(),
            "snapshot": _json_safe(snapshot),
        }).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


def recon_save_strict(vid: str, snapshot: dict):
    """Like recon_save but RAISES on failure — used by the on-screen diagnostic so a write problem
    (RLS, key perms, a non-JSON snapshot) is surfaced instead of silently swallowed."""
    _client().table("reconciliations").insert({
        "vendor_id": str(vid), "supplier": snapshot.get("supplier"),
        "saved_at": _now(), "snapshot": _json_safe(snapshot),
    }).execute()


def recon_latest(vid: str) -> dict | None:
    """The most recent saved reconciliation snapshot for a vendor, or None."""
    if not configured():
        return None
    try:
        r = (_client().table("reconciliations").select("snapshot")
             .eq("vendor_id", str(vid)).order("saved_at", desc=True).limit(1).execute())
        rows = r.data or []
        return rows[0]["snapshot"] if rows else None
    except Exception:  # noqa: BLE001
        return None


def recon_load_all() -> dict:
    """{f"v{vendor_id}": latest snapshot} — the latest saved reconciliation PER vendor, regardless of
    how much history the table holds. Finds the newest row per vendor from lightweight metadata (no
    snapshot blob), then fetches ONLY those snapshots. This way a big history can't push older
    suppliers off a row limit (what made UPB and others vanish), and we never pull ~1000 fat snapshots
    into memory on every load (which was also feeding the OOMs). Mirrors the old return shape."""
    if not configured():
        return {}
    try:
        meta = (_client().table("reconciliations").select("id,vendor_id,saved_at")
                .order("saved_at", desc=True).limit(50000).execute())
        latest = {}
        for row in (meta.data or []):
            v = str(row.get("vendor_id") or "")
            if v and v not in latest:        # newest-first → first seen is the latest for that vendor
                latest[v] = row.get("id")
        ids = [i for i in latest.values() if i is not None]
        if not ids:
            return {}
        out = {}
        for j in range(0, len(ids), 200):    # fetch the (few, ~1 per supplier) latest snapshots only
            snaps = (_client().table("reconciliations").select("vendor_id,snapshot")
                     .in_("id", ids[j:j + 200]).execute())
            for row in (snaps.data or []):
                out[f"v{row['vendor_id']}"] = row["snapshot"]
        return out
    except Exception:  # noqa: BLE001
        # Fall back to the old row-limited read if the schema/query doesn't support the above.
        try:
            r = (_client().table("reconciliations").select("vendor_id,snapshot")
                 .order("saved_at", desc=True).limit(1000).execute())
            out = {}
            for row in (r.data or []):
                key = f"v{row['vendor_id']}"
                if key not in out:
                    out[key] = row["snapshot"]
            return out
        except Exception:  # noqa: BLE001
            return {}


def recon_delete(vid: str) -> bool:
    """Remove ALL saved reconciliation rows for a vendor (so the Remove button clears it from the
    list). Best-effort; returns True on success."""
    if not configured():
        return False
    try:
        _client().table("reconciliations").delete().eq("vendor_id", str(vid)).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


def recon_history(vid: str, limit: int = 50) -> list:
    """Recent saved reconciliations for a vendor (newest first) — the real history."""
    if not configured():
        return []
    try:
        r = (_client().table("reconciliations").select("saved_at,supplier,snapshot")
             .eq("vendor_id", str(vid)).order("saved_at", desc=True).limit(limit).execute())
        return r.data or []
    except Exception:  # noqa: BLE001
        return []


# ---- QuickBooks token (off the Monday-item hack) --------------------------------------------
def qbo_tokens_get() -> dict | None:
    if not configured():
        return None
    try:
        r = _client().table("qbo_tokens").select("tokens").eq("id", 1).limit(1).execute()
        rows = r.data or []
        return rows[0]["tokens"] if rows else None
    except Exception:  # noqa: BLE001
        return None


def qbo_tokens_set(tokens: dict) -> bool:
    if not configured():
        return False
    try:
        _client().table("qbo_tokens").upsert({"id": 1, "tokens": _json_safe(tokens),
                                              "updated_at": _now()}).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


# ---- Learned statement-supplier -> QuickBooks vendor map -----------------------------------
def vendor_map_load() -> dict:
    if not configured():
        return {}
    try:
        r = _client().table("vendor_map").select("supplier_key,vendor_id,vendor_name").execute()
        return {row["supplier_key"]: {"id": row["vendor_id"], "name": row["vendor_name"]}
                for row in (r.data or [])}
    except Exception:  # noqa: BLE001
        return {}


def vendor_map_save(supplier_key: str, vendor_id: str, vendor_name: str) -> bool:
    if not configured():
        return False
    try:
        _client().table("vendor_map").upsert({
            "supplier_key": supplier_key, "vendor_id": str(vendor_id),
            "vendor_name": vendor_name, "updated_at": _now()}).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


# ---- Audit log (append-only) ---------------------------------------------------------------
def audit_recent(limit: int = 50) -> list:
    """Recent audit-log entries (newest first) — [{at, actor, action, detail, ref}]."""
    if not configured():
        return []
    try:
        r = (_client().table("audit_log").select("at,actor,action,detail,ref")
             .order("at", desc=True).limit(limit).execute())
        return r.data or []
    except Exception:  # noqa: BLE001
        return []


def payments_recent(limit: int = 200) -> list:
    """Payments made through TradeHub (newest first) — the 'bill_payment' audit rows, each
    [{at, actor=supplier, detail, ref}]. Powers the Statements 'Payments made' log."""
    if not configured():
        return []
    try:
        r = (_client().table("audit_log").select("at,actor,detail,ref")
             .eq("action", "bill_payment").order("at", desc=True).limit(limit).execute())
        return r.data or []
    except Exception:  # noqa: BLE001
        return []


# ---- Durable invoice-parse cache (so a checked invoice is never re-read by Claude = no re-pay) --
def invoice_parse_get(key: str) -> dict | None:
    """A previously stored PDF parse for this key (asset id + parser version), or None. Lets a
    checked invoice survive restarts/redeploys without paying Claude to re-read it."""
    if not configured() or not key:
        return None
    try:
        r = _client().table("invoice_parses").select("parsed").eq("key", key).limit(1).execute()
        rows = r.data or []
        return rows[0]["parsed"] if rows else None
    except Exception:  # noqa: BLE001
        return None


def invoice_parse_set(key: str, parsed: dict) -> bool:
    """Store a successful PDF parse durably (upsert). Callers must NOT store error results."""
    if not configured() or not key or not isinstance(parsed, dict):
        return False
    try:
        _client().table("invoice_parses").upsert({"key": key, "parsed": _json_safe(parsed),
                                                  "at": _now()}).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


# ---- Small key/value config store (so the scheduled job reads the UI's settings) -----------
def config_get(key: str, default=None):
    """Read a JSON config value by key (e.g. the invoice-import folder selection). default if unset."""
    if not configured():
        return default
    try:
        r = _client().table("app_config").select("value").eq("key", key).limit(1).execute()
        rows = r.data or []
        return rows[0]["value"] if rows else default
    except Exception:  # noqa: BLE001
        return default


def config_set(key: str, value) -> bool:
    """Store a JSON config value by key (upsert)."""
    if not configured():
        return False
    try:
        _client().table("app_config").upsert({"key": key, "value": _json_safe(value),
                                              "updated_at": _now()}).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


# ---- Invoice import (de-dup + failure log for the native invoice importer) -----------------
def invoice_import_seen(internet_id: str) -> bool:
    """True if this email (by internetMessageId) has already been successfully handled
    (imported or skipped) — the de-dup guard so an invoice is never imported twice. A previous
    FAILED row does NOT count as seen, so failures auto-retry on the next run (a transient glitch
    self-heals; a genuine problem stays in the failed list for review). When Supabase isn't
    configured, returns False (the importer relies on Monday's own duplicate detection as a
    backstop)."""
    if not configured() or not internet_id:
        return False
    try:
        r = (_client().table("invoice_imports").select("status")
             .eq("internet_id", internet_id)
             .in_("status", ["imported", "skipped", "ignored", "cleared"])
             .limit(1).execute())
        return bool(r.data)
    except Exception:  # noqa: BLE001
        return False


def invoice_import_clear(internet_ids: list) -> int:
    """Clear specific failed-import rows (by internet_id) off the 'didn't import' list — mark them
    'cleared' so they drop off AND won't be retried. Returns how many were cleared."""
    ids = [str(i) for i in (internet_ids or []) if i]
    if not configured() or not ids:
        return 0
    try:
        r = (_client().table("invoice_imports").update({"status": "cleared"})
             .in_("internet_id", ids).eq("status", "failed").execute())
        return len(r.data or [])
    except Exception:  # noqa: BLE001
        return 0


def invoice_import_clear_before(before_iso: str) -> int:
    """Clear stale FAILED import rows last seen before `before_iso` (ISO date/datetime) — mark them
    'cleared' so they drop off the 'didn't import' list AND won't be retried. Returns how many."""
    if not configured() or not before_iso:
        return 0
    try:
        r = (_client().table("invoice_imports").update({"status": "cleared"})
             .eq("status", "failed").lt("at", before_iso).execute())
        return len(r.data or [])
    except Exception:  # noqa: BLE001
        return 0


def invoice_import_log(internet_id: str, status: str, **fields) -> bool:
    """Record the outcome of handling one invoice email: status = 'imported' | 'failed' |
    'skipped'. Extra fields (supplier, order_no, invoice_no, subitem_id, total, detail) are stored
    for the on-screen recent/failed lists. Upsert on internet_id so a retry overwrites."""
    if not configured() or not internet_id:
        return False
    try:
        row = {"internet_id": internet_id, "status": status, "at": _now()}
        for k in ("supplier", "order_no", "invoice_no", "subitem_id", "detail"):
            if k in fields and fields[k] is not None:
                row[k] = str(fields[k])[:500]
        if isinstance(fields.get("total"), (int, float)):
            row["total"] = fields["total"]
        _client().table("invoice_imports").upsert(row).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


def invoice_import_recent(limit: int = 50, status: str | None = None) -> list:
    """Recent invoice-import outcomes (newest first). Pass status='failed' for the retry list."""
    if not configured():
        return []
    try:
        q = (_client().table("invoice_imports")
             .select("internet_id,status,supplier,order_no,invoice_no,subitem_id,total,detail,at")
             .order("at", desc=True).limit(limit))
        if status:
            q = q.eq("status", status)
        return q.execute().data or []
    except Exception:  # noqa: BLE001
        return []


def invoice_import_delete(internet_id: str) -> bool:
    """Forget one email (so the next run re-tries it) — used by the 'retry' button on a failure."""
    if not configured() or not internet_id:
        return False
    try:
        _client().table("invoice_imports").delete().eq("internet_id", internet_id).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


# ---- Email triage (de-dup + history for the native Outlook-triage job) ----------------------
def email_triage_seen(internet_id: str) -> bool:
    """True if this email (by internetMessageId) has already been triaged and MOVED (moved/skipped),
    so it's never re-classified — the de-dup + cost guard. A 'failed' or 'no_folder' row does NOT
    count as seen, so those auto-retry next run once fixed. False when Supabase isn't configured (the
    move itself is the backstop: a moved email leaves the watched folder)."""
    if not configured() or not internet_id:
        return False
    try:
        r = (_client().table("email_triage").select("status")
             .eq("internet_id", internet_id).in_("status", ["moved", "skipped"])
             .limit(1).execute())
        return bool(r.data)
    except Exception:  # noqa: BLE001
        return False


def email_triage_log(internet_id: str, status: str, **fields) -> bool:
    """Record a triage outcome (upsert by internet_id): status = 'moved' | 'skipped' | 'no_folder' |
    'failed'. Extra fields (subject, sender, category, owner, folder, detail) feed the history view."""
    if not configured() or not internet_id:
        return False
    try:
        row = {"internet_id": internet_id, "status": status, "at": _now()}
        for k in ("subject", "sender", "category", "owner", "folder", "detail"):
            if fields.get(k) is not None:
                row[k] = str(fields[k])[:500]
        _client().table("email_triage").upsert(row).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


def email_triage_recent(limit: int = 100, status: str | None = None) -> list:
    """Recent triage outcomes (newest first). Pass status='no_folder'/'failed' for the problem list."""
    if not configured():
        return []
    try:
        q = (_client().table("email_triage")
             .select("internet_id,status,subject,sender,category,owner,folder,detail,at")
             .order("at", desc=True).limit(limit))
        if status:
            q = q.eq("status", status)
        return q.execute().data or []
    except Exception:  # noqa: BLE001
        return []


def email_triage_delete(internet_id: str) -> bool:
    """Forget one triaged email so the next run re-tries it (used after fixing a folder mapping)."""
    if not configured() or not internet_id:
        return False
    try:
        _client().table("email_triage").delete().eq("internet_id", internet_id).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


# ---- Quote-queue triage (de-dup + history for the New Orders & Quotes sorter) ----------------
def quote_triage_seen(internet_id: str) -> bool:
    """True if this quote email has already been sorted (moved/left), so it's never re-classified.
    'no_folder'/'failed' do NOT count → they auto-retry once fixed."""
    if not configured() or not internet_id:
        return False
    try:
        r = (_client().table("quote_triage").select("status")
             .eq("internet_id", internet_id).in_("status", ["moved", "left"])
             .limit(1).execute())
        return bool(r.data)
    except Exception:  # noqa: BLE001
        return False


def quote_triage_log(internet_id: str, status: str, **fields) -> bool:
    """Record a quote-triage outcome (upsert): status = 'moved' | 'left' | 'no_folder' | 'failed'."""
    if not configured() or not internet_id:
        return False
    try:
        row = {"internet_id": internet_id, "status": status, "at": _now()}
        for k in ("subject", "sender", "category", "folder", "detail"):
            if fields.get(k) is not None:
                row[k] = str(fields[k])[:500]
        _client().table("quote_triage").upsert(row).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


def quote_triage_recent(limit: int = 100, status: str | None = None) -> list:
    """Recent quote-triage outcomes (newest first)."""
    if not configured():
        return []
    try:
        q = (_client().table("quote_triage")
             .select("internet_id,status,subject,sender,category,folder,detail,at")
             .order("at", desc=True).limit(limit))
        if status:
            q = q.eq("status", status)
        return q.execute().data or []
    except Exception:  # noqa: BLE001
        return []


def quote_triage_delete(internet_id: str) -> bool:
    """Forget one triaged quote email so the next run re-tries it."""
    if not configured() or not internet_id:
        return False
    try:
        _client().table("quote_triage").delete().eq("internet_id", internet_id).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


# ---- Durable invoice-check verdicts (so a reconnect/idle timeout doesn't wipe checked results) --
def invoice_verdict_set(sub_id, verdict: dict) -> bool:
    """Store one invoice's checked verdict (order/price/incomplete/margin/missing) durably, keyed by
    subitem id, so it survives a Streamlit reconnect and the processor never has to re-check. Upsert."""
    if not configured() or sub_id is None or not isinstance(verdict, dict):
        return False
    try:
        _client().table("invoice_verdicts").upsert({
            "sub_id": str(sub_id), "verdict": _json_safe(verdict), "at": _now()}).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


def invoice_verdicts_get(sub_ids: list) -> dict:
    """Stored verdicts for a set of subitem ids → {sub_id(str): verdict}. Used to rehydrate the
    invoice checker after a reconnect so already-checked invoices show their result again."""
    if not configured() or not sub_ids:
        return {}
    try:
        out = {}
        ids = [str(s) for s in sub_ids]
        for i in range(0, len(ids), 200):                # chunk to keep the `in` filter sane
            chunk = ids[i:i + 200]
            r = (_client().table("invoice_verdicts").select("sub_id,verdict")
                 .in_("sub_id", chunk).execute())
            for row in (r.data or []):
                out[row["sub_id"]] = row.get("verdict")
        return out
    except Exception:  # noqa: BLE001
        return {}


def invoice_verdict_delete(sub_id) -> bool:
    """Forget one invoice's stored verdict (e.g. after it's deleted)."""
    if not configured() or sub_id is None:
        return False
    try:
        _client().table("invoice_verdicts").delete().eq("sub_id", str(sub_id)).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


# ---- Durable WEB-app check results -----------------------------------------------------------
# The full line-level result of a web check (lines/issues/reason/matched/missing), saved EVERY time
# an invoice is checked — matched OR not — so the invoices page shows a checked invoice's
# discrepancies again after a reload WITHOUT re-running the check, and so we can aggregate the most
# common discrepancy reasons. Stored under a 'web:' key so it never clashes with the Streamlit app's
# compact verdicts (plain sub_id) in the same table.
def invoice_web_verdict_set(sub_id, result: dict) -> bool:
    """Persist one invoice's full web check result, keyed by subitem id. Upsert (keeps only the latest)."""
    if not configured() or sub_id is None or not isinstance(result, dict):
        return False
    try:
        payload = dict(result)
        payload["checked_at"] = _now()
        _client().table("invoice_verdicts").upsert({
            "sub_id": f"web:{sub_id}", "verdict": _json_safe(payload), "at": _now()}).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


def invoice_web_verdicts_get(sub_ids: list) -> dict:
    """Stored web check results for a set of subitem ids → {sub_id(str): result}. Only checked ones."""
    if not configured() or not sub_ids:
        return {}
    try:
        out = {}
        keys = [f"web:{s}" for s in sub_ids]
        for i in range(0, len(keys), 200):                 # chunk to keep the `in` filter sane
            chunk = keys[i:i + 200]
            r = (_client().table("invoice_verdicts").select("sub_id,verdict")
                 .in_("sub_id", chunk).execute())
            for row in (r.data or []):
                out[row["sub_id"][4:]] = row.get("verdict")   # strip the 'web:' prefix
        return out
    except Exception:  # noqa: BLE001
        return {}


def invoice_web_verdicts_recent(limit: int = 3000) -> list:
    """All stored web check results (newest first) for the discrepancy summary/aggregation."""
    if not configured():
        return []
    try:
        r = (_client().table("invoice_verdicts").select("sub_id,verdict,at")
             .like("sub_id", "web:%").order("at", desc=True).limit(limit).execute())
        return [row.get("verdict") for row in (r.data or []) if isinstance(row.get("verdict"), dict)]
    except Exception:  # noqa: BLE001
        return []


def invoice_web_verdict_delete(sub_id) -> bool:
    """Forget one invoice's stored web result (e.g. after it's deleted)."""
    if not configured() or sub_id is None:
        return False
    try:
        _client().table("invoice_verdicts").delete().eq("sub_id", f"web:{sub_id}").execute()
        return True
    except Exception:  # noqa: BLE001
        return False


# ---- Claude API usage/cost log (so TradeHub can show its own daily Claude spend) ------------
def llm_usage_log(model: str, feature: str, input_tokens: int, output_tokens: int,
                  cost_usd: float) -> bool:
    """Append one Claude call's token usage + computed cost. `feature` groups spend by area
    (triage / invoice_import / invoice_read / …). Best-effort; one row per call, aggregated on read."""
    if not configured():
        return False
    try:
        import datetime as _d
        now = _dt.datetime.now(_dt.timezone.utc)
        _client().table("llm_usage").insert({
            "at": now.isoformat(), "day": now.date().isoformat(),
            "model": str(model)[:60], "feature": str(feature)[:40],
            "input_tokens": int(input_tokens or 0), "output_tokens": int(output_tokens or 0),
            "cost_usd": float(cost_usd or 0.0)}).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


def llm_usage_recent(days: int = 14) -> list:
    """Rows from the last N days (for the cost display). [{at, day, model, feature, input_tokens,
    output_tokens, cost_usd}]. Aggregated into per-day / per-feature totals by the caller."""
    if not configured():
        return []
    try:
        import datetime as _d
        cutoff = (_dt.datetime.now(_dt.timezone.utc).date()
                  - _d.timedelta(days=days)).isoformat()
        r = (_client().table("llm_usage")
             .select("at,day,model,feature,input_tokens,output_tokens,cost_usd")
             .gte("day", cutoff).order("at", desc=True).limit(20000).execute())
        return r.data or []
    except Exception:  # noqa: BLE001
        return []


# ---- Scheduled invoice-check log (skip already-handled, keep a reasons history) -------------
def invoice_check_seen(sub_id: str) -> bool:
    """True if the scheduler has already checked this invoice AND set it aside (left/failed), so it
    isn't re-checked every cycle. A pushed/held one leaves Needs Review so it won't be re-fetched
    anyway; this guards the ones that stay in the queue."""
    if not configured() or not sub_id:
        return False
    try:
        r = (_client().table("invoice_check_log").select("outcome")
             .eq("sub_id", str(sub_id)).in_("outcome", ["left", "failed"]).limit(1).execute())
        return bool(r.data)
    except Exception:  # noqa: BLE001
        return False


def invoice_check_log(sub_id: str, outcome: str, **fields) -> bool:
    """Record a scheduled-check outcome for an invoice (upsert by sub_id): outcome =
    'pushed'|'held'|'left'|'failed', plus invoice_no/order_no/supplier/reason for the history view."""
    if not configured() or not sub_id:
        return False
    try:
        row = {"sub_id": str(sub_id), "outcome": outcome, "at": _now()}
        for k in ("invoice_no", "order_no", "supplier", "reason"):
            if fields.get(k) is not None:
                row[k] = str(fields[k])[:400]
        _client().table("invoice_check_log").upsert(row).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


def invoice_check_recent(limit: int = 100, outcomes: list | None = None) -> list:
    """Recent scheduled-check outcomes (newest first). Pass outcomes=['left','failed'] for the
    'didn't go through' history."""
    if not configured():
        return []
    try:
        q = (_client().table("invoice_check_log")
             .select("sub_id,outcome,invoice_no,order_no,supplier,reason,at")
             .order("at", desc=True).limit(limit))
        if outcomes:
            q = q.in_("outcome", outcomes)
        return q.execute().data or []
    except Exception:  # noqa: BLE001
        return []


def invoice_check_clear(sub_id: str) -> bool:
    """Forget a left/failed invoice so the scheduler re-checks it next cycle (after you've fixed it)."""
    if not configured() or not sub_id:
        return False
    try:
        _client().table("invoice_check_log").delete().eq("sub_id", str(sub_id)).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


def supplier_change_log(order_no, item_id, new_supplier, source: str,
                        old_supplier=None, conf=None, stage=None, actor=None) -> bool:
    """Record a supplier assignment on an order. source='auto' (TradeHub routed it) or 'manual'
    (someone picked it in the TradeHub dropdown). Powers the routing override-rate view. Needs the
    'supplier_change_log' table."""
    if not configured():
        return False
    try:
        row = {"item_id": str(item_id), "order_no": str(order_no or "")[:40],
               "new_supplier": str(new_supplier or "")[:120], "source": str(source)[:10],
               "at": _now()}
        if old_supplier is not None:
            row["old_supplier"] = str(old_supplier)[:120]
        if conf:
            row["conf"] = str(conf)[:10]
        if stage:
            row["stage"] = str(stage)[:40]
        if actor:
            row["actor"] = str(actor)[:80]
        _client().table("supplier_change_log").insert(row).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


def supplier_change_recent(days: int = 30, limit: int = 5000) -> list:
    """Supplier assignments/changes in the last N days (newest first) — [{item_id, order_no,
    old_supplier, new_supplier, source, conf, stage, actor, at}]."""
    if not configured():
        return []
    try:
        import datetime as _d
        since = (_d.datetime.now(_d.timezone.utc) - _d.timedelta(days=days)).isoformat()
        r = (_client().table("supplier_change_log")
             .select("item_id,order_no,old_supplier,new_supplier,source,conf,stage,actor,at")
             .gte("at", since).order("at", desc=True).limit(limit).execute())
        return r.data or []
    except Exception:  # noqa: BLE001
        return []


def audit(actor: str, action: str, detail: str = "", ref: str = "") -> bool:
    if not configured():
        return False
    try:
        _client().table("audit_log").insert({
            "at": _now(), "actor": actor or "", "action": action or "",
            "detail": detail or "", "ref": ref or ""}).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


def site_fix_log_recent(limit: int = 200) -> list:
    """What Claude ACTUALLY changed (or failed to) via Site Health, newest first — the applied +
    failed product fixes. [{at, actor, action, detail, ref}] where action = 'product_fix'
    (applied) | 'product_fix_failed'. detail is a JSON string {t, status, applied/attempted, before,
    error}. Reuses the existing audit_log table, so no new table is needed."""
    if not configured():
        return []
    try:
        r = (_client().table("audit_log").select("at,actor,action,detail,ref")
             .in_("action", ["product_fix", "product_fix_failed", "product_fix_undo"])
             .order("at", desc=True).limit(limit).execute())
        return r.data or []
    except Exception:  # noqa: BLE001
        return []


# ---- Site Health tasks (Phase 1: product checks → deduped, auto-closing tasks) --------------
# One row per (kind, entity, check_type) = `key`. Re-running a scan REOPENS a fixed issue that's
# back, auto-CLOSES an open issue that's gone, and LEAVES a dismissed issue dismissed. first_seen is
# a DB default (set once on insert, never overwritten) so it survives re-sync. Schema: docs/SITE_HEALTH.md.
def site_task_sync(kind: str, entity_id: str, entity_title: str, entity_url: str,
                   findings: list) -> tuple:
    """Reconcile one entity's current findings against its stored tasks. Returns (opened, closed).
    - each current finding → upsert an OPEN task (unless it's already dismissed — then just touch it);
    - any OPEN task for this entity whose check_type is NO LONGER failing → marked 'fixed'."""
    if not configured():
        return (0, 0)
    try:
        now = _now()
        cur_types = {f["check_type"] for f in (findings or [])}
        # existing tasks for this entity (to respect 'dismissed')
        ex = (_client().table("site_tasks").select("key,check_type,status")
              .eq("kind", kind).eq("entity_id", str(entity_id)).execute())
        by_type = {row["check_type"]: row for row in (ex.data or [])}
        opened = 0
        for f in (findings or []):
            key = f"{kind}:{entity_id}:{f['check_type']}"
            prev = by_type.get(f["check_type"])
            if prev and prev.get("status") == "dismissed":
                _client().table("site_tasks").update({"last_seen": now}).eq("key", key).execute()
                continue
            _client().table("site_tasks").upsert({
                "key": key, "kind": kind, "entity_id": str(entity_id),
                "entity_title": (entity_title or "")[:300], "entity_url": entity_url,
                "check_type": f["check_type"], "severity": f.get("severity"),
                "fixable": f.get("fixable"), "title": f.get("title"),
                "detail": (f.get("detail") or "")[:1000], "fix": (f.get("fix") or "")[:500],
                "status": "open", "last_seen": now, "resolved_at": None}).execute()
            opened += 1
        stale = [row["key"] for row in (ex.data or [])
                 if row.get("status") == "open" and row["check_type"] not in cur_types]
        if stale:
            _client().table("site_tasks").update({"status": "fixed", "resolved_at": now}) \
                .in_("key", stale).execute()
        return (opened, len(stale))
    except Exception:  # noqa: BLE001
        return (0, 0)


def site_tasks_list(kind: str | None = None, status: str = "open",
                    fixable: str | None = None, limit: int = 2000) -> list:
    """Site Health tasks (newest-first by last_seen). status=None for all statuses."""
    if not configured():
        return []
    try:
        q = (_client().table("site_tasks")
             .select("key,kind,entity_id,entity_title,entity_url,check_type,severity,fixable,"
                     "title,detail,fix,status,first_seen,last_seen,resolved_at")
             .order("last_seen", desc=True).limit(limit))
        if kind:
            q = q.eq("kind", kind)
        if status:
            q = q.eq("status", status)
        if fixable:
            q = q.eq("fixable", fixable)
        return q.execute().data or []
    except Exception:  # noqa: BLE001
        return []


def site_task_set_status(key: str, status: str) -> bool:
    """Set a task's status ('open'|'dismissed'|'approved'|'fixed'). Used by the hub (dismiss/approve)."""
    if not configured() or not key:
        return False
    try:
        patch = {"status": status}
        if status in ("fixed", "dismissed"):
            patch["resolved_at"] = _now()
        _client().table("site_tasks").update(patch).eq("key", key).execute()
        return True
    except Exception:  # noqa: BLE001
        return False


def site_tasks_summary(kind: str | None = None) -> dict:
    """Counts for the Site Health badges: {open, high, claude_fixable, by_check:{...}} over open tasks."""
    rows = site_tasks_list(kind=kind, status="open", limit=5000)
    by_check: dict = {}
    high = claude = 0
    for r in rows:
        by_check[r["check_type"]] = by_check.get(r["check_type"], 0) + 1
        if r.get("severity") == "high":
            high += 1
        if r.get("fixable") == "claude":
            claude += 1
    return {"open": len(rows), "high": high, "claude_fixable": claude, "by_check": by_check}


# ===========================================================================
# CLAIMS (Aftersales) — Claims Module Phase 1. See docs/SUPABASE_CLAIMS.md for
# the table DDL. Every helper is gated by configured() and best-effort, like
# the rest of this module. Five tables: claims, claim_lines, claim_events,
# claim_credit_links, supplier_return_terms.
# ===========================================================================
def claim_insert(row: dict) -> dict | None:
    """Insert a claim row; return the stored row (with its uuid) or None."""
    if not configured():
        return None
    r = _client().table("claims").insert(_json_safe(row)).execute()
    data = r.data or []
    return data[0] if data else None


def claim_get(claim_id: str) -> dict | None:
    if not configured():
        return None
    r = _client().table("claims").select("*").eq("id", str(claim_id)).limit(1).execute()
    data = r.data or []
    return data[0] if data else None


def claim_update(claim_id: str, fields: dict) -> dict | None:
    """Patch a claim; returns the updated row or None."""
    if not configured():
        return None
    patch = _json_safe(dict(fields))
    patch["updated_at"] = _now()
    r = _client().table("claims").update(patch).eq("id", str(claim_id)).execute()
    data = r.data or []
    return data[0] if data else None


def claims_list(stage: str | None = None, supplier: str | None = None,
                order_no: str | None = None, open_only: bool = False,
                limit: int = 500) -> list:
    """List claims with optional filters. open_only excludes stage='closed'."""
    if not configured():
        return []
    q = _client().table("claims").select("*")
    if stage:
        q = q.eq("stage", stage)
    if supplier:
        q = q.eq("supplier", supplier)
    if order_no:
        q = q.eq("order_no", str(order_no))
    if open_only:
        q = q.neq("stage", "closed")
    q = q.order("created_at", desc=True).limit(int(limit))
    return q.execute().data or []


def claims_open_for_order(order_no: str) -> list:
    """Every OPEN claim whose base order number matches (for dedupe + credit linking)."""
    if not configured() or not (order_no or "").strip():
        return []
    r = (_client().table("claims").select("*")
         .eq("order_no", str(order_no).strip()).neq("stage", "closed")
         .limit(50).execute())
    return r.data or []


def claim_count() -> int:
    """Total claims — used to mint the next CL-##### human ref."""
    if not configured():
        return 0
    try:
        r = _client().table("claims").select("id", count="exact").limit(1).execute()
        return int(r.count or 0)
    except Exception:  # noqa: BLE001
        return 0


def claim_line_insert(row: dict) -> dict | None:
    if not configured():
        return None
    r = _client().table("claim_lines").insert(_json_safe(row)).execute()
    data = r.data or []
    return data[0] if data else None


def claim_lines_for(claim_id: str) -> list:
    if not configured():
        return []
    return (_client().table("claim_lines").select("*")
            .eq("claim_id", str(claim_id)).execute().data or [])


def claim_event_insert(row: dict) -> dict | None:
    if not configured():
        return None
    row = dict(row)
    row.setdefault("at", _now())
    r = _client().table("claim_events").insert(_json_safe(row)).execute()
    data = r.data or []
    return data[0] if data else None


def claim_events_for(claim_id: str, limit: int = 200) -> list:
    if not configured():
        return []
    return (_client().table("claim_events").select("*")
            .eq("claim_id", str(claim_id)).order("at", desc=True)
            .limit(int(limit)).execute().data or [])


def claim_credit_link_insert(row: dict) -> dict | None:
    if not configured():
        return None
    r = _client().table("claim_credit_links").insert(_json_safe(row)).execute()
    data = r.data or []
    return data[0] if data else None


def claim_credit_links_for(claim_id: str) -> list:
    if not configured():
        return []
    return (_client().table("claim_credit_links").select("*")
            .eq("claim_id", str(claim_id)).execute().data or [])


# --- pending credit notes (awaiting a manual link) ----------------------------------------------
def credit_pending_insert(row: dict) -> dict | None:
    if not configured():
        return None
    r = _client().table("claim_credit_pending").insert(_json_safe(row)).execute()
    data = r.data or []
    return data[0] if data else None


def credit_pending_list(status: str | None = "open", limit: int = 500) -> list:
    if not configured():
        return []
    q = _client().table("claim_credit_pending").select("*")
    if status:
        q = q.eq("status", status)
    return q.order("received_at", desc=False).limit(int(limit)).execute().data or []


def credit_pending_get(pid: str) -> dict | None:
    if not configured():
        return None
    r = _client().table("claim_credit_pending").select("*").eq("id", str(pid)).limit(1).execute()
    data = r.data or []
    return data[0] if data else None


def credit_pending_open_for_note(credit_note_no: str) -> list:
    """Open pending rows for a given credit note number (to resolve when it's linked by hand)."""
    if not configured() or not (credit_note_no or "").strip():
        return []
    return (_client().table("claim_credit_pending").select("*")
            .eq("credit_note_no", str(credit_note_no).strip()).eq("status", "open")
            .execute().data or [])


def credit_pending_update(pid: str, fields: dict) -> dict | None:
    if not configured():
        return None
    r = _client().table("claim_credit_pending").update(_json_safe(fields)).eq("id", str(pid)).execute()
    data = r.data or []
    return data[0] if data else None


def supplier_return_terms_get(supplier: str) -> dict | None:
    if not configured() or not (supplier or "").strip():
        return None
    r = (_client().table("supplier_return_terms").select("*")
         .eq("supplier", str(supplier).strip()).limit(1).execute())
    data = r.data or []
    return data[0] if data else None


def supplier_return_terms_all() -> list:
    if not configured():
        return []
    return _client().table("supplier_return_terms").select("*").limit(1000).execute().data or []


def supplier_return_terms_set(supplier: str, fields: dict) -> bool:
    if not configured() or not (supplier or "").strip():
        return False
    row = _json_safe(dict(fields))
    row["supplier"] = str(supplier).strip()
    row["updated_at"] = _now()
    _client().table("supplier_return_terms").upsert(row, on_conflict="supplier").execute()
    return True
