"""Claims (Aftersales) Module — Phase 1 core.

TradeHub becomes the system of record for aftersales claims and returns. This module holds the
business logic the `/api/claims*` endpoints call: order matching, dedupe, enrichment (sell/cost
prices, supplier), the shared claim lifecycle, Monday sync onto the Orders board (1786542990), the
Monday webhook, and credit linking. Storage is Supabase (see docs/SUPABASE_CLAIMS.md and the
claim_* helpers in supabase_db). Everything is inert until the tables exist and Supabase is wired up.

Design rules (from the spec):
  * Tradehub owns the record; Monday only SHOWS it, using columns that already exist. No new columns.
  * No email is ever sent from here — the intake skill drafts via Make; staff send.
  * Monday writes retry 3x; a persistent failure marks the claim `synced = False` for the dashboard.
"""
from __future__ import annotations

import datetime as _dt
import re as _re

import data_sources as ds
import supabase_db as sdb

# --- Orders board geography (verified live against board 1786542990) ----------------------------
ORDERS_BOARD_ID = ds.ORDERS_BOARD_ID
ORDER_NO_COL = "text_mkv6z0nt"
AFTERSALES_COL = "status_1__1"          # AfterSales status
GROUP_LOC_COL = "color_mkpesmf3"        # Group Location status
CUST_STAGE_COL = "color_mktyyf7w"       # Customer Stage status (returns)
REPL_ETD_COL = "date10__1"              # Replacement ETD (date)

GRP_AFTERSALES = "new_group96072"       # "Megan's Aftersales"
GRP_RETURNS = "group_mkpt9qpe"          # "Accepted Returns (MEGAN)"
GRP_DELIVERED = "group_mkv7mvgm"        # "Delivered Orders"

# claim type -> AfterSales label prefix (DG damaged / WG wrong / FG faulty / MG missing)
_TYPE_PREFIX = {"damaged": "DG", "wrong": "WG", "faulty": "FG", "missing": "MG",
                "not_as_described": "WG", "return": "WG"}

VALID_TYPES = {"missing", "wrong", "damaged", "faulty", "not_as_described", "return"}
VALID_STAGES = {"new", "acknowledged", "with_supplier", "awaiting_customer", "outcome_agreed",
                "replacement_sent", "refund_due", "awaiting_credit", "closed",
                # returns path
                "return_requested", "return_approved", "collection_booked", "returned"}

# Monday AfterSales label -> our stage (best-effort reverse map for the webhook / backfill)
_LABEL_TO_STAGE = {
    "DG Query Received": "acknowledged", "WG Query Received": "acknowledged",
    "FG Query Received": "acknowledged", "MG Query Received": "acknowledged",
    "ETA Query Received": "acknowledged",
    "DG Still Working on it": "with_supplier", "WG Still Working": "with_supplier",
    "ETA Still Working on it": "with_supplier",
    "DG Delayed Resolution": "with_supplier", "WG Delayed Resolution": "with_supplier",
    "Replacements Despatched": "replacement_sent",
    "Case Closed No Review": "closed", "Case Closed Review": "closed",
}


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def _base_order_no(order_no: str) -> str:
    """33071-2 -> 33071 (the base order the split belongs to)."""
    return _re.sub(r"-\d+$", "", (order_no or "").strip())


def _aftersales_label(claim: dict) -> str:
    """The AfterSales status label for a claim's current type + stage (existing board labels only)."""
    prefix = _TYPE_PREFIX.get((claim.get("type") or "").strip(), "WG")
    stage = (claim.get("stage") or "new").strip()
    if stage in ("new", "acknowledged"):
        return f"{prefix} Query Received"
    if stage == "replacement_sent":
        return "Replacements Despatched"
    if stage == "closed":
        return "Case Closed Review" if claim.get("review_requested") else "Case Closed No Review"
    # with_supplier / awaiting_customer / outcome_agreed / refund_due / awaiting_credit
    return "DG Still Working on it" if prefix == "DG" else "WG Still Working"


# --- enrichment ----------------------------------------------------------------------------------
def _monday_item_fields(item_id, token=None) -> dict:
    """Read the Orders-board columns we need off a matched item."""
    col = ds.OP_COLS
    ids = [col["order_no"], col["customer"], col["cust_email"], col["supplier"],
           col["shopify_id"], col["items"], AFTERSALES_COL]
    idstr = ",".join('"%s"' % c for c in ids)
    q = ("query($i:[ID!]){items(ids:$i){ name group{id title} "
         "column_values(ids:[%s]){id text} }}" % idstr)
    data = ds._monday_gql(q, {"i": [str(item_id)]}, token or ds.get_token())
    items = data.get("items") or []
    if not items:
        return {}
    it = items[0]
    cv = {c["id"]: (c.get("text") or "") for c in (it.get("column_values") or [])}
    return {
        "name": it.get("name"), "group": (it.get("group") or {}),
        "order_no": cv.get(col["order_no"]) or it.get("name"),
        "customer": cv.get(col["customer"]), "customer_email": cv.get(col["cust_email"]),
        "supplier": cv.get(col["supplier"]), "shopify_id": cv.get(col["shopify_id"]),
        "items": cv.get(col["items"]), "aftersales_label": cv.get(AFTERSALES_COL),
    }


def _shopify_lines(shopify_id: str) -> dict:
    """Order name + line items (sku, title, qty, ex-VAT unit sell) from Shopify, best-effort."""
    try:
        import requests
        store = ds.get_secret("SHOPIFY_STORE")
        token = ds.shopify_products_token()
        if not (store and token and shopify_id):
            return {}
        gid = "gid://shopify/Order/%s" % str(shopify_id).strip()
        q = ("query($id: ID!){ order(id:$id){ name "
             "lineItems(first:100){ edges{ node{ title sku quantity "
             "originalUnitPriceSet{ shopMoney{ amount } } } } } } }")
        r = requests.post("https://%s/admin/api/2024-10/graphql.json" % store,
                          json={"query": q, "variables": {"id": gid}},
                          headers={"X-Shopify-Access-Token": token,
                                   "Content-Type": "application/json"}, timeout=25)
        r.raise_for_status()
        order = ((r.json().get("data") or {}).get("order")) or {}
        lines = []
        for e in ((order.get("lineItems") or {}).get("edges") or []):
            n = e.get("node") or {}
            amt = (((n.get("originalUnitPriceSet") or {}).get("shopMoney") or {}).get("amount"))
            lines.append({"sku": n.get("sku") or "", "title": n.get("title") or "",
                          "qty": n.get("quantity"),
                          "unit_sell": float(amt) if amt not in (None, "") else None})
        return {"name": order.get("name"), "lines": lines}
    except Exception:  # noqa: BLE001
        return {}


def _unit_cost(sku: str):
    try:
        return ds.shopify_variant_cost(sku) if sku else None
    except Exception:  # noqa: BLE001
        return None


# --- Monday sync ---------------------------------------------------------------------------------
def _retry(fn, attempts: int = 3):
    last = None
    for _ in range(attempts):
        try:
            fn()
            return None
        except Exception as e:  # noqa: BLE001
            last = e
    return str(last)


def sync_monday(claim: dict) -> tuple[bool, str | None]:
    """Reflect a claim's stage onto its Monday item (group, Group Location, AfterSales, Replacement
    ETD). Returns (ok, error). Does NOT post an update — callers post updates on stage changes."""
    item = claim.get("monday_item_id")
    if not item:
        return False, "no monday item"
    token = ds.get_token()
    errs = []
    closed = (claim.get("stage") == "closed")
    if closed:
        errs.append(_retry(lambda: ds.move_order_to_group(item, GRP_DELIVERED, token)))
        errs.append(_retry(lambda: ds.op_set_status(item, "", GROUP_LOC_COL, token)))
    else:
        errs.append(_retry(lambda: ds.move_order_to_group(item, GRP_AFTERSALES, token)))
        errs.append(_retry(lambda: ds.op_set_status(item, "Aftersales", GROUP_LOC_COL, token)))
    errs.append(_retry(lambda: ds.op_set_status(item, _aftersales_label(claim),
                                                AFTERSALES_COL, token)))
    etd = claim.get("replacement_etd")
    if etd:
        errs.append(_retry(lambda: ds.set_order_number(item, REPL_ETD_COL, str(etd), token)))
    errs = [e for e in errs if e]
    return (not errs), ("; ".join(errs) if errs else None)


def _post_update(claim: dict, note: str | None = None):
    """Post one short Monday update for the claim's current state (intake / stage change)."""
    item = claim.get("monday_item_id")
    if not item:
        return
    bits = ["Claim %s — %s" % (claim.get("claim_ref") or "", (claim.get("type") or "").upper())]
    bits.append("Stage: %s" % (claim.get("stage") or ""))
    if note:
        bits.append(note)
    if claim.get("next_action"):
        bits.append("Next: %s" % claim["next_action"])
    if claim.get("owner"):
        bits.append("Owner: %s" % claim["owner"])
    try:
        ds.monday_post_update(item, "\n".join(b for b in bits if b), ds.get_token())
    except Exception:  # noqa: BLE001
        pass


# --- read model ----------------------------------------------------------------------------------
def claim_full(claim_id: str) -> dict | None:
    """A claim with its lines, events and credit links."""
    c = sdb.claim_get(claim_id)
    if not c:
        return None
    c["lines"] = sdb.claim_lines_for(claim_id)
    c["events"] = sdb.claim_events_for(claim_id)
    c["credit_links"] = sdb.claim_credit_links_for(claim_id)
    return c


def _recalc_money(claim: dict) -> dict:
    """net_cost = refund + extra cost - credit received. Returns {credit_received_gbp, net_cost_gbp}."""
    links = sdb.claim_credit_links_for(claim["id"]) if claim.get("id") else []
    received = sum(float(x.get("amount_gbp") or 0) for x in links)
    refund = float(claim.get("refund_gbp") or 0)
    extra = float(claim.get("extra_cost_gbp") or 0)
    return {"credit_received_gbp": received, "net_cost_gbp": refund + extra - received}


# --- intake / create -----------------------------------------------------------------------------
def create_claim(payload: dict, actor: str = "skill", sync: bool = True) -> dict:
    """Create a claim (or fold into an open duplicate). Returns {duplicate, claim}.

    payload: order_no (req), sub_order?, type (req), customer_name?, customer_email?, supplier?,
             reported_at? (ISO), reported_at_delivery?, photos?, source_message_ids?,
             lines?: [{sku, product_title?, qty_ordered?, qty_affected?, note?}]
    """
    order_no = (payload.get("order_no") or "").strip()
    base = _base_order_no(order_no) or order_no
    ctype = (payload.get("type") or "").strip() or "wrong"
    if ctype not in VALID_TYPES:
        ctype = "wrong"
    lines_in = payload.get("lines") or []
    claimed_skus = {(ln.get("sku") or "").strip().upper() for ln in lines_in if ln.get("sku")}

    # --- dedupe: an open claim on the same base order with a claimed SKU in common (or no SKUs) ---
    for oc in sdb.claims_open_for_order(base):
        oc_skus = {(l.get("sku") or "").strip().upper() for l in sdb.claim_lines_for(oc["id"])}
        if (not claimed_skus) or (claimed_skus & oc_skus):
            sdb.claim_event_insert({
                "claim_id": oc["id"], "actor": actor, "kind": "customer_in",
                "summary": "Duplicate intake folded in (reported_at kept)",
                "ref": ",".join(payload.get("source_message_ids") or []) or None})
            return {"duplicate": True, "claim": claim_full(oc["id"])}

    # --- order match on Monday ------------------------------------------------------------------
    monday_item_id = None
    sub_order = (payload.get("sub_order") or "").strip() or None
    match_note = None
    try:
        siblings = ds.find_order_items_by_number(base) or []
        if siblings:
            chosen = None
            if sub_order:
                chosen = next((s for s in siblings if (s.get("name") or s.get("order_no")) == sub_order), None)
            if not chosen and claimed_skus:
                # split order: pick the sub-order whose line items contain a claimed SKU
                for s in siblings:
                    f = _monday_item_fields(s["id"])
                    if any(sk in (f.get("items") or "").upper() for sk in claimed_skus):
                        chosen = s
                        break
            if not chosen:
                chosen = siblings[0]
            monday_item_id = chosen["id"]
            sub_order = sub_order or chosen.get("order_no")
    except Exception as e:  # noqa: BLE001
        match_note = "order match failed: %s" % e
    if not monday_item_id:
        single = None
        try:
            single = ds.find_order_item_by_number(base)
        except Exception:  # noqa: BLE001
            single = None
        if single:
            monday_item_id = single["id"]

    # --- enrichment -----------------------------------------------------------------------------
    supplier = (payload.get("supplier") or "").strip() or None
    customer_name = (payload.get("customer_name") or "").strip() or None
    customer_email = (payload.get("customer_email") or "").strip() or None
    shopify_id = None
    shop = {}
    if monday_item_id:
        try:
            mf = _monday_item_fields(monday_item_id)
            supplier = supplier or (mf.get("supplier") or None)
            customer_name = customer_name or (mf.get("customer") or None)
            customer_email = customer_email or (mf.get("customer_email") or None)
            shopify_id = mf.get("shopify_id") or None
            sub_order = sub_order or mf.get("order_no")
        except Exception:  # noqa: BLE001
            pass
    if shopify_id:
        shop = _shopify_lines(shopify_id)

    # build claim_lines with sell + cost
    shop_by_sku = {(l.get("sku") or "").strip().upper(): l for l in (shop.get("lines") or [])}
    built_lines = []
    if lines_in:
        for ln in lines_in:
            sku = (ln.get("sku") or "").strip()
            sl = shop_by_sku.get(sku.upper(), {})
            built_lines.append({
                "sku": sku, "product_title": ln.get("product_title") or sl.get("title"),
                "qty_ordered": ln.get("qty_ordered") if ln.get("qty_ordered") is not None else sl.get("qty"),
                "qty_affected": ln.get("qty_affected"),
                "unit_sell_gbp": sl.get("unit_sell"), "unit_cost_gbp": _unit_cost(sku),
                "note": ln.get("note")})

    # --- 48-hour check --------------------------------------------------------------------------
    reported_at = (payload.get("reported_at") or "").strip() or _now()
    reported_at_delivery = bool(payload.get("reported_at_delivery"))
    delivered_at = payload.get("delivered_at")  # optional; Phase 1 leaves None if unknown
    within_48h = None
    decision_needed = None
    if delivered_at:
        try:
            d = _dt.date.fromisoformat(str(delivered_at)[:10])
            r = _dt.datetime.fromisoformat(reported_at.replace("Z", "+00:00")).date()
            within_48h = (r - d).days <= 2
            if not within_48h and not reported_at_delivery:
                decision_needed = "48h exception?"
        except Exception:  # noqa: BLE001
            within_48h = None
    if not monday_item_id:
        decision_needed = decision_needed or "Order not matched"

    seq = sdb.claim_count() + 1
    row = {
        "claim_ref": "CL-%05d" % seq, "order_no": base, "sub_order": sub_order,
        "monday_item_id": int(monday_item_id) if monday_item_id else None,
        "shopify_order_id": shopify_id, "customer_name": customer_name,
        "customer_email": customer_email, "type": ctype, "supplier": supplier,
        "reported_at": reported_at, "reported_at_delivery": reported_at_delivery,
        "delivered_at": delivered_at, "within_48h": within_48h, "stage": "new",
        "photos": payload.get("photos"), "decision_needed": decision_needed,
        "next_action": "Send customer acknowledgement",
        "source_message_ids": payload.get("source_message_ids") or None,
        "credit_received_gbp": 0,
    }
    claim = sdb.claim_insert(row)
    if not claim:
        raise RuntimeError("Claims storage not configured (Supabase).")
    for bl in built_lines:
        bl["claim_id"] = claim["id"]
        sdb.claim_line_insert(bl)
    sdb.claim_event_insert({"claim_id": claim["id"], "actor": actor, "kind": "customer_in",
                            "summary": "Claim created from intake" + (" — %s" % match_note if match_note else ""),
                            "ref": ",".join(payload.get("source_message_ids") or []) or None})

    # --- Monday sync + intake update ------------------------------------------------------------
    if sync and monday_item_id:
        ok, err = sync_monday(claim)
        _post_update(claim, note="Intake: %s on order %s" % (ctype, sub_order or base))
        upd = {"synced": ok, "sync_error": err}
        claim = sdb.claim_update(claim["id"], upd) or claim

    return {"duplicate": False, "claim": claim_full(claim["id"])}


# --- patch / stage change ------------------------------------------------------------------------
_PATCHABLE = {"stage", "resolution", "photos", "next_action", "next_action_due", "owner",
              "decision_needed", "refund_gbp", "extra_cost_gbp", "credit_expected_gbp",
              "replacement_etd", "listing_fix_needed", "review_requested", "supplier",
              "supplier_route", "supplier_contact", "customer_name", "customer_email"}


def patch_claim(claim_id: str, changes: dict, actor: str = "tradehub") -> dict | None:
    cur = sdb.claim_get(claim_id)
    if not cur:
        return None
    fields = {k: v for k, v in (changes or {}).items() if k in _PATCHABLE}
    new_stage = fields.get("stage")
    if new_stage and new_stage not in VALID_STAGES:
        raise ValueError("invalid stage: %s" % new_stage)
    stage_changed = bool(new_stage and new_stage != cur.get("stage"))
    if new_stage == "closed":
        fields["closed_at"] = _now()
    if "customer_last_updated_at" not in fields and fields.get("stage") == "acknowledged":
        fields["customer_last_updated_at"] = _now()

    merged = dict(cur)
    merged.update(fields)
    merged.update(_recalc_money(merged))
    fields.update(_recalc_money(merged))

    if stage_changed:
        sdb.claim_event_insert({"claim_id": claim_id, "actor": actor, "kind": "stage_change",
                                "summary": "%s → %s" % (cur.get("stage"), new_stage)})

    updated = sdb.claim_update(claim_id, fields) or merged
    if updated.get("monday_item_id"):
        ok, err = sync_monday(updated)
        if stage_changed or "next_action" in fields:
            _post_update(updated, note="Stage → %s" % updated.get("stage") if stage_changed else None)
        updated = sdb.claim_update(claim_id, {"synced": ok, "sync_error": err}) or updated
    return claim_full(claim_id)


def add_event(claim_id: str, kind: str, summary: str, actor: str = "skill",
              ref: str | None = None) -> dict | None:
    if not sdb.claim_get(claim_id):
        return None
    return sdb.claim_event_insert({"claim_id": claim_id, "actor": actor, "kind": kind,
                                   "summary": summary, "ref": ref})


def link_credit(claim_id: str, credit_note_no: str, amount_gbp, supplier: str | None = None,
                matched_by: str = "manual", invoice_match_id: str | None = None) -> dict | None:
    claim = sdb.claim_get(claim_id)
    if not claim:
        return None
    sdb.claim_credit_link_insert({
        "claim_id": claim_id, "credit_note_no": credit_note_no,
        "amount_gbp": amount_gbp, "supplier": supplier or claim.get("supplier"),
        "matched_by": matched_by, "invoice_match_id": invoice_match_id})
    sdb.claim_event_insert({"claim_id": claim_id, "actor": "tradehub", "kind": "credit_linked",
                            "summary": "Credit %s linked (%s)" % (credit_note_no, matched_by),
                            "ref": credit_note_no})
    money = _recalc_money(claim)
    patch = dict(money)
    # close when credit covers what's expected and the outcome is done
    expected = float(claim.get("credit_expected_gbp") or 0)
    if expected and money["credit_received_gbp"] >= expected and claim.get("resolution"):
        patch["stage"] = "closed"
        patch["closed_at"] = _now()
    sdb.claim_update(claim_id, patch)
    if patch.get("stage") == "closed":
        c2 = sdb.claim_get(claim_id)
        if c2 and c2.get("monday_item_id"):
            ok, err = sync_monday(c2)
            _post_update(c2, note="Closed — credit received")
            sdb.claim_update(claim_id, {"synced": ok, "sync_error": err})
    return claim_full(claim_id)


# --- Monday webhook ------------------------------------------------------------------------------
def handle_monday_webhook(body: dict) -> dict:
    """Process a Monday 'column value changed' webhook for AfterSales / Customer Stage. Returns a
    small dict; the challenge handshake is handled by the endpoint."""
    ev = (body or {}).get("event") or {}
    item_id = ev.get("pulseId") or ev.get("itemId")
    col = ev.get("columnId")
    label = None
    val = ev.get("value") or {}
    if isinstance(val, dict):
        label = ((val.get("label") or {}) if isinstance(val.get("label"), dict) else {}).get("text") \
            or val.get("label")
    user = ev.get("userId")
    if not item_id:
        return {"ok": False, "reason": "no item"}
    rows = sdb.claims_list(limit=50)
    claim = next((c for c in rows if str(c.get("monday_item_id")) == str(item_id)), None)
    if not claim:
        return {"ok": True, "matched": False}
    summary = "Monday %s = %s" % (col, label or "(cleared)")
    sdb.claim_event_insert({"claim_id": claim["id"], "actor": "monday", "kind": "stage_change",
                            "summary": summary, "ref": str(user) if user else None})
    mapped = _LABEL_TO_STAGE.get((label or "").strip()) if col == AFTERSALES_COL else None
    patch = {}
    if mapped and mapped != claim.get("stage"):
        patch["stage"] = mapped
        if mapped == "closed":
            patch["closed_at"] = _now()
    elif col == AFTERSALES_COL and label and not mapped:
        patch["decision_needed"] = "Check stage"
    if patch:
        sdb.claim_update(claim["id"], patch)
    return {"ok": True, "matched": True, "claim_id": claim["id"], "stage": patch.get("stage")}


# --- backfill ------------------------------------------------------------------------------------
def backfill_from_monday(order_no: str, ctype: str | None = None) -> dict:
    """Create a claim that mirrors an order's CURRENT Monday aftersales state (for the 8-Dec backfill).
    Does not move anything on Monday (sync=False); infers type + stage from the AfterSales label."""
    base = _base_order_no(order_no) or order_no
    item = None
    try:
        item = ds.find_order_item_by_number(base)
    except Exception:  # noqa: BLE001
        item = None
    label = None
    if item:
        try:
            label = _monday_item_fields(item["id"]).get("aftersales_label")
        except Exception:  # noqa: BLE001
            label = None
    if not ctype:
        pref = (label or "")[:2].upper()
        ctype = {"DG": "damaged", "WG": "wrong", "FG": "faulty", "MG": "missing"}.get(pref, "wrong")
    res = create_claim({"order_no": order_no, "type": ctype}, actor="tradehub", sync=False)
    claim = res["claim"]
    mapped = _LABEL_TO_STAGE.get((label or "").strip())
    if mapped and mapped != "new" and claim:
        patch_claim(claim["id"], {"stage": mapped}, actor="tradehub")
        claim = claim_full(claim["id"])
    return {"claim": claim, "monday_label": label}
