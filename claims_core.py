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
import os as _os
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

# Monday Customer Stage label -> return stage (for the webhook; returns drive this column)
_CUST_LABEL_TO_STAGE = {
    "Return Request": "return_requested",
    "Return Accepted - To Supplier": "return_approved",
    "Return Accepted To Us": "return_approved",
    "Returned to Supplier": "returned",
    "Refund Required": "refund_due",
    "Part Refund Required": "refund_due",
    "Refunded": "awaiting_credit",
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


# --- returns -------------------------------------------------------------------------------------
# Customer Stage labels verified live on board 1786542990 (color_mktyyf7w). "Returned" (15) is a
# deactivated label — never set it; use "Returned to Supplier".
_RETURN_APPROVED_STAGES = {"return_approved", "collection_booked", "returned", "refund_due",
                           "awaiting_credit"}
# Known supplier restocking overrides (customer-facing %) until recorded in supplier_return_terms.
_KNOWN_SUPPLIER_RESTOCK = {"nationalskirting": 40.0}


def _customer_stage_label(claim: dict) -> str | None:
    """Return-type claim's stage -> the board's Customer Stage label (existing labels only)."""
    stage = (claim.get("stage") or "").strip()
    to_us = (claim.get("return_to") or "").strip().upper() in ("TSO", "US")
    if stage == "return_requested":
        return "Return Request"
    if stage in ("return_approved", "collection_booked"):
        return "Return Accepted To Us" if to_us else "Return Accepted - To Supplier"
    if stage == "returned":
        return None if to_us else "Returned to Supplier"   # no active 'returned to us' label
    if stage == "refund_due":
        return "Refund Required"
    if stage in ("awaiting_credit", "closed"):
        return "Refunded"
    return None


def _return_policy(payload: dict, supplier: str | None, returned_sell: float,
                   delivered_at, reported_at: str) -> dict:
    """Return-window + restocking prefill. Returns {fields, decision}."""
    fields: dict = {}
    decision = None
    if delivered_at:
        try:
            d = _dt.date.fromisoformat(str(delivered_at)[:10])
            r = _dt.datetime.fromisoformat(reported_at.replace("Z", "+00:00")).date()
            if (r - d).days > 14:
                decision = "Outside 14 days?"
        except Exception:  # noqa: BLE001
            pass
    terms = sdb.supplier_return_terms_get(supplier) if supplier else None
    cust_pct = (terms or {}).get("customer_restocking_pct")
    sup_pct = (terms or {}).get("supplier_restocking_pct")
    accepts = (terms or {}).get("accepts_returns", True)
    if cust_pct is None:
        cust_pct = _KNOWN_SUPPLIER_RESTOCK.get(_norm_sup(supplier), 25.0)
    cust_pct = float(cust_pct)
    restock = round(returned_sell * cust_pct / 100.0, 2) if returned_sell else 0.0
    gap = 0.0
    if sup_pct is not None and float(sup_pct) > cust_pct and returned_sell:
        gap = round(returned_sell * (float(sup_pct) - cust_pct) / 100.0, 2)
    fields["restocking_fee_gbp"] = restock
    fields["deductions_gbp"] = restock
    fields["extra_cost_gbp"] = gap
    fields["net_cost_gbp"] = gap
    for k in ("return_reason", "unopened", "return_to"):
        if payload.get(k) is not None:
            fields[k] = payload.get(k)
    if accepts is False:
        decision = decision or "Supplier refuses returns — check"
    return {"fields": fields, "decision": decision}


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
    stage = claim.get("stage")
    closed = (stage == "closed")
    is_return = (claim.get("type") == "return")

    # group + Group Location
    if closed:
        errs.append(_retry(lambda: ds.move_order_to_group(item, GRP_DELIVERED, token)))
        errs.append(_retry(lambda: ds.op_set_status(item, "", GROUP_LOC_COL, token)))
    elif is_return and stage in _RETURN_APPROVED_STAGES:
        errs.append(_retry(lambda: ds.move_order_to_group(item, GRP_RETURNS, token)))
        errs.append(_retry(lambda: ds.op_set_status(item, "Aftersales", GROUP_LOC_COL, token)))
    else:
        errs.append(_retry(lambda: ds.move_order_to_group(item, GRP_AFTERSALES, token)))
        errs.append(_retry(lambda: ds.op_set_status(item, "Aftersales", GROUP_LOC_COL, token)))

    # status column: returns drive Customer Stage; claims drive AfterSales
    if is_return:
        cs = _customer_stage_label(claim)
        if cs:
            errs.append(_retry(lambda: ds.op_set_status(item, cs, CUST_STAGE_COL, token)))
    else:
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

    # --- returns: own start stage + policy (window + restocking prefill) ------------------------
    stage = "new"
    next_action = "Send customer acknowledgement"
    ret_fields: dict = {}
    if ctype == "return":
        stage = "return_requested"
        next_action = "Review return request"
        returned_sell = 0.0
        for bl in built_lines:
            q = bl.get("qty_affected") or bl.get("qty_ordered") or 1
            returned_sell += float(bl.get("unit_sell_gbp") or 0) * float(q or 1)
        pol = _return_policy(payload, supplier, returned_sell, delivered_at, reported_at)
        ret_fields = pol["fields"]
        if pol.get("decision"):
            decision_needed = decision_needed or pol["decision"]

    seq = sdb.claim_count() + 1
    row = {
        "claim_ref": "CL-%05d" % seq, "order_no": base, "sub_order": sub_order,
        "monday_item_id": int(monday_item_id) if monday_item_id else None,
        "shopify_order_id": shopify_id, "customer_name": customer_name,
        "customer_email": customer_email, "type": ctype, "supplier": supplier,
        "reported_at": reported_at, "reported_at_delivery": reported_at_delivery,
        "delivered_at": delivered_at, "within_48h": within_48h, "stage": stage,
        "photos": payload.get("photos"), "decision_needed": decision_needed,
        "next_action": next_action,
        "source_message_ids": payload.get("source_message_ids") or None,
        "credit_received_gbp": 0,
    }
    row.update(ret_fields)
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
              "supplier_route", "supplier_contact", "customer_name", "customer_email",
              # returns
              "return_reason", "unopened", "return_to", "collection_date",
              "restocking_fee_gbp", "deductions_gbp"}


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
    # clear this credit note off the review queue if it was sitting there
    try:
        for p in sdb.credit_pending_open_for_note(credit_note_no):
            sdb.credit_pending_update(p["id"], {"status": "linked", "resolved_claim_id": claim_id,
                                                "resolved_at": _now()})
    except Exception:  # noqa: BLE001
        pass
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


# --- Phase 3: credit note matching from the invoice pipeline -------------------------------------
def _norm_sup(s: str) -> str:
    return _re.sub(r"[^a-z0-9]", "", (s or "").lower())


def match_credit_note(order_no: str, amount_gbp, credit_note_no: str, supplier: str | None = None,
                      invoice_match_id: str | None = None) -> dict:
    """Called by invoice matching when it processes a supplier credit note. Finds open claims on the
    same base order (and supplier, when given):
      * exactly one open claim with an expected amount within ±£1  -> auto-link, matched_by=auto;
      * several claims / no expected amount / a gap over £1        -> queue for manual review;
      * no open claim                                              -> not ours, stays in invoicing.
    """
    base = _base_order_no(order_no) or (order_no or "")
    amount = float(amount_gbp or 0)
    opens = sdb.claims_open_for_order(base)
    if supplier and opens:
        s = _norm_sup(supplier)
        narrowed = [c for c in opens if _norm_sup(c.get("supplier")) == s]
        if narrowed:
            opens = narrowed

    if not opens:
        return {"matched": False, "queued": False, "reason": "no_claim", "order_no": base}

    if len(opens) == 1:
        claim = opens[0]
        expected = float(claim.get("credit_expected_gbp") or 0)
        if expected and abs(amount - expected) <= CREDIT_GAP:
            link_credit(claim["id"], credit_note_no, amount, supplier=supplier or claim.get("supplier"),
                        matched_by="auto", invoice_match_id=invoice_match_id)
            return {"matched": True, "auto": True, "claim_id": claim["id"],
                    "claim_ref": claim.get("claim_ref")}
        reason = "no_expected" if not expected else "gap"
    else:
        reason = "several_claims"

    pending = sdb.credit_pending_insert({
        "credit_note_no": credit_note_no, "supplier": supplier, "order_no": base,
        "amount_gbp": amount, "invoice_match_id": invoice_match_id, "reason": reason,
        "candidate_claim_ids": [c["id"] for c in opens], "status": "open"})
    return {"matched": False, "queued": True, "reason": reason,
            "pending_id": (pending or {}).get("id"),
            "candidates": [c.get("claim_ref") for c in opens]}


def resolve_pending_credit(pending_id: str, claim_id: str) -> dict | None:
    """Staff link a queued credit note to a claim by hand."""
    p = sdb.credit_pending_get(pending_id)
    if not p:
        return None
    full = link_credit(claim_id, p.get("credit_note_no"), p.get("amount_gbp"),
                       supplier=p.get("supplier"), matched_by="manual",
                       invoice_match_id=p.get("invoice_match_id"))
    # link_credit already flips matching pending rows to 'linked'; ensure this one is too
    if sdb.credit_pending_get(pending_id) and (sdb.credit_pending_get(pending_id) or {}).get("status") == "open":
        sdb.credit_pending_update(pending_id, {"status": "linked", "resolved_claim_id": claim_id,
                                               "resolved_at": _now()})
    return full


def dismiss_pending_credit(pending_id: str) -> bool:
    if not sdb.credit_pending_get(pending_id):
        return False
    sdb.credit_pending_update(pending_id, {"status": "dismissed", "resolved_at": _now()})
    return True


# --- Phase 5: returns intake ---------------------------------------------------------------------
def create_return_from_shopify(payload: dict) -> dict:
    """Turn a Shopify return webhook into a return case. Shapes vary, so be defensive: resolve the
    order number from order_id, pull a reason, and create a type=return claim. Line specifics are
    left for staff — the case is what matters."""
    body = payload or {}
    ret = body.get("return") or body            # some topics nest under "return"
    order_id = (ret.get("order_id") or body.get("order_id")
                or ((ret.get("order") or {}).get("id")))
    if not order_id:
        return {"ok": False, "reason": "no order_id"}
    shop = _shopify_lines(str(order_id).split("/")[-1])
    order_name = (shop.get("name") or "").lstrip("#")
    if not order_name:
        return {"ok": False, "reason": "order not found", "order_id": order_id}
    rlis = ret.get("return_line_items") or ret.get("returnLineItems") or []
    reason = None
    for rli in (rlis if isinstance(rlis, list) else []):
        reason = (rli.get("return_reason") or rli.get("returnReason")
                  or (rli.get("return_reason_note")) or reason)
        if reason:
            break
    reason = reason or ret.get("note") or "Shopify return request"
    ret_id = ret.get("id") or ret.get("admin_graphql_api_id")
    res = create_claim({
        "order_no": order_name, "type": "return", "return_reason": reason,
        "source_message_ids": [str(ret_id)] if ret_id else None,
    }, actor="skill")
    return {"ok": True, **res}


def set_return_terms(supplier: str, fields: dict) -> bool:
    return sdb.supplier_return_terms_set(supplier, fields)


def list_return_terms() -> list:
    return sdb.supplier_return_terms_all()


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
    if col == CUST_STAGE_COL:
        mapped = _CUST_LABEL_TO_STAGE.get((label or "").strip())
    elif col == AFTERSALES_COL:
        mapped = _LABEL_TO_STAGE.get((label or "").strip())
    else:
        mapped = None
    patch = {}
    if mapped and mapped != claim.get("stage"):
        patch["stage"] = mapped
        if mapped == "closed":
            patch["closed_at"] = _now()
    elif col in (AFTERSALES_COL, CUST_STAGE_COL) and label and not mapped:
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


# --- Phase 2: dashboard + alerts -----------------------------------------------------------------
# Thresholds (working days unless marked calendar) — proposals from the spec, confirm with Daniela.
GONE_QUIET_WD = 2          # customer silent > 2 working days
DELAYED_WD = 5             # customer silent >= 5 working days -> Delayed Resolution
SUPPLIER_NOREPLY_WD = 2    # supplier not replied 2 working days after we contacted them
DECISION_WD = 1            # decision_needed open > 1 working day
RETURN_COLLECT_WD = 5      # return approved >= 5 working days, no collection date
REFUND_RETURN_DAYS = 10    # goods returned, no refund after 10 calendar days (legal limit 14)
CREDIT_OVERDUE_DAYS = 14   # 14 calendar days in awaiting_credit
CREDIT_GAP = 1.0           # a credit gap over £1 queues for manual review

_STAGE_ORDER = ["new", "acknowledged", "with_supplier", "awaiting_customer", "outcome_agreed",
                "replacement_sent", "refund_due", "awaiting_credit",
                "return_requested", "return_approved", "collection_booked", "returned"]


def _as_dt(s):
    if not s:
        return None
    try:
        d = _dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:  # noqa: BLE001
        try:
            d = _dt.datetime.fromisoformat(str(s)[:10])
        except Exception:  # noqa: BLE001
            return None
    return d.replace(tzinfo=_dt.timezone.utc) if d.tzinfo is None else d


def _cal_days_since(s):
    d = _as_dt(s)
    if not d:
        return None
    return (_dt.datetime.now(_dt.timezone.utc) - d).days


def _working_days_since(s):
    d = _as_dt(s)
    if not d:
        return None
    cur, end, n = d.date(), _dt.datetime.now(_dt.timezone.utc).date(), 0
    while cur < end:
        cur += _dt.timedelta(days=1)
        if cur.weekday() < 5:
            n += 1
    return n


def _card(c: dict, **extra) -> dict:
    """Compact per-claim shape for a dashboard list."""
    out = {k: c.get(k) for k in ("id", "claim_ref", "order_no", "sub_order", "customer_name",
                                 "supplier", "type", "stage", "owner", "decision_needed",
                                 "next_action", "next_action_due", "synced")}
    out.update(extra)
    return out


def _silence_since(c: dict):
    """When the customer last heard from / updated us — falls back to report date."""
    return c.get("customer_last_updated_at") or c.get("reported_at")


def _awaiting_credit_since(c: dict) -> str | None:
    """When the claim entered awaiting_credit — from the latest stage-change event, else updated_at."""
    try:
        for ev in sdb.claim_events_for(c["id"]):   # newest first
            if ev.get("kind") == "stage_change" and str(ev.get("summary", "")).endswith("awaiting_credit"):
                return ev.get("at")
    except Exception:  # noqa: BLE001
        pass
    return c.get("updated_at")


def dashboard() -> dict:
    """The claims dashboard: 7 live views + the 9 alert conditions (data only; sending is wired
    separately). One claims pull; per-claim event lookups only for the awaiting_credit set."""
    rows = sdb.claims_list(limit=1000)
    today = _dt.date.today().isoformat()
    open_rows = [c for c in rows if (c.get("stage") or "") != "closed"]

    # 1. Today — decision needed, or a next action due today/overdue
    today_view = []
    for c in open_rows:
        due = (c.get("next_action_due") or "")[:10]
        if c.get("decision_needed") or (due and due <= today):
            today_view.append(_card(c, due=due or None, age_days=_cal_days_since(c.get("reported_at"))))
    today_view.sort(key=lambda x: (x.get("decision_needed") is None, x.get("age_days") or 0), reverse=True)

    # 2. Gone quiet — customer silent > 2 working days
    quiet = []
    for c in open_rows:
        wd = _working_days_since(_silence_since(c))
        if wd is not None and wd > GONE_QUIET_WD:
            quiet.append(_card(c, silence_wd=wd, last_customer=_silence_since(c)))
    quiet.sort(key=lambda x: x.get("silence_wd") or 0, reverse=True)

    # 3. Pipeline — open claims by stage x supplier (counts)
    suppliers = sorted({(c.get("supplier") or "—") for c in open_rows})
    grid, stage_tot = {}, {}
    for c in open_rows:
        st, sup = (c.get("stage") or "new"), (c.get("supplier") or "—")
        grid.setdefault(st, {}).setdefault(sup, 0)
        grid[st][sup] += 1
        stage_tot[st] = stage_tot.get(st, 0) + 1
    stages_present = [s for s in _STAGE_ORDER if s in grid] + [s for s in grid if s not in _STAGE_ORDER]
    pipeline = {"stages": stages_present, "suppliers": suppliers, "grid": grid,
                "stage_totals": stage_tot, "total": len(open_rows)}

    # 4. Money owed back — awaiting_credit aging
    money_owed = []
    for c in rows:
        if (c.get("stage") or "") != "awaiting_credit":
            continue
        exp = float(c.get("credit_expected_gbp") or 0)
        rec = float(c.get("credit_received_gbp") or 0)
        owed = round(exp - rec, 2)
        since = _awaiting_credit_since(c)
        days = _cal_days_since(since)
        money_owed.append(_card(c, credit_expected_gbp=exp, credit_received_gbp=rec, owed_gbp=owed,
                                days_waiting=days, overdue=(days is not None and days >= CREDIT_OVERDUE_DAYS),
                                since=since))
    money_owed.sort(key=lambda x: x.get("owed_gbp") or 0, reverse=True)

    # 5. Credit review queue — credit notes the invoice pipeline couldn't auto-link
    id2ref = {c["id"]: c.get("claim_ref") for c in rows if c.get("id")}
    credit_review = []
    for p in sdb.credit_pending_list(status="open"):
        cands = [id2ref.get(cid, cid) for cid in (p.get("candidate_claim_ids") or [])]
        credit_review.append({
            "id": p.get("id"), "credit_note_no": p.get("credit_note_no"),
            "supplier": p.get("supplier"), "order_no": p.get("order_no"),
            "amount_gbp": float(p.get("amount_gbp") or 0), "reason": p.get("reason"),
            "candidate_claim_ids": p.get("candidate_claim_ids") or [],
            "candidates": cands, "received_at": p.get("received_at")})

    # 6. Not synced — last Monday write failed
    not_synced = [_card(c, sync_error=c.get("sync_error"), since=c.get("updated_at"))
                  for c in rows if c.get("synced") is False]
    not_synced.sort(key=lambda x: x.get("since") or "")

    # 7. Monthly — by month: net cost, 48h breach share, listing fixes, supplier split
    months: dict[str, dict] = {}
    for c in rows:
        mk = (c.get("reported_at") or c.get("created_at") or "")[:7]
        if len(mk) != 7:
            continue
        m = months.setdefault(mk, {"month": mk, "n_claims": 0, "net_cost_gbp": 0.0,
                                   "n_with_48h": 0, "n_outside_48h": 0, "listing_fixes": 0,
                                   "_sup": {}})
        m["n_claims"] += 1
        m["net_cost_gbp"] += float(c.get("net_cost_gbp") or 0)
        if c.get("within_48h") is True:
            m["n_with_48h"] += 1
        elif c.get("within_48h") is False:
            m["n_outside_48h"] += 1
        if c.get("listing_fix_needed"):
            m["listing_fixes"] += 1
        sup = c.get("supplier") or "—"
        sd = m["_sup"].setdefault(sup, {"supplier": sup, "n": 0, "net_cost_gbp": 0.0})
        sd["n"] += 1
        sd["net_cost_gbp"] += float(c.get("net_cost_gbp") or 0)
    monthly = []
    for mk in sorted(months, reverse=True):
        m = months[mk]
        graded = m["n_with_48h"] + m["n_outside_48h"]
        m["pct_outside_48h"] = round(100.0 * m["n_outside_48h"] / graded, 1) if graded else None
        m["net_cost_gbp"] = round(m["net_cost_gbp"], 2)
        m["suppliers"] = sorted(m.pop("_sup").values(), key=lambda s: s["net_cost_gbp"], reverse=True)
        for s in m["suppliers"]:
            s["net_cost_gbp"] = round(s["net_cost_gbp"], 2)
        monthly.append(m)

    # --- alerts (data the daily digest will send; sending/auto-actions wired separately) ---------
    supplier_no_reply, decision_waiting, delayed, return_not_collected, refund_overdue, listing = \
        [], [], [], [], [], []
    for c in open_rows:
        contacted = c.get("supplier_last_contacted_at")
        reply = c.get("supplier_last_reply_at")
        if contacted and (not reply or _as_dt(reply) < _as_dt(contacted)):
            wd = _working_days_since(contacted)
            if wd is not None and wd >= SUPPLIER_NOREPLY_WD:
                supplier_no_reply.append(_card(c, supplier_silence_wd=wd))
        if c.get("decision_needed"):
            wd = _working_days_since(c.get("updated_at"))
            if wd is not None and wd >= DECISION_WD:
                decision_waiting.append(_card(c, decision_wd=wd))
        qwd = _working_days_since(_silence_since(c))
        if qwd is not None and qwd >= DELAYED_WD:
            delayed.append(_card(c, silence_wd=qwd))
        if c.get("type") == "return" and c.get("stage") == "return_approved" and not c.get("collection_date"):
            wd = _working_days_since(c.get("updated_at"))
            if wd is not None and wd >= RETURN_COLLECT_WD:
                return_not_collected.append(_card(c, approved_wd=wd))
        if c.get("type") == "return" and c.get("stage") == "returned" \
                and not float(c.get("refund_gbp") or 0):
            d = _cal_days_since(c.get("updated_at"))
            if d is not None and d >= REFUND_RETURN_DAYS:
                refund_overdue.append(_card(c, days_since_return=d))
        if c.get("listing_fix_needed"):
            listing.append(_card(c))
    supplier_credit_overdue = [i for i in money_owed if i.get("overdue")]

    alerts = {
        "supplier_no_reply": supplier_no_reply,
        "decision_waiting": decision_waiting,
        "customer_gone_quiet": quiet,
        "delayed_resolution": delayed,
        "return_not_collected": return_not_collected,
        "refund_overdue": refund_overdue,
        "supplier_credit_overdue": supplier_credit_overdue,
        "listing_fix_needed": listing,
    }
    counts = {
        "open": len(open_rows), "today": len(today_view), "gone_quiet": len(quiet),
        "awaiting_credit": len(money_owed), "credit_review": len(credit_review),
        "not_synced": len(not_synced), "decisions": sum(1 for c in open_rows if c.get("decision_needed")),
        "owed_total_gbp": round(sum(i.get("owed_gbp") or 0 for i in money_owed), 2),
    }
    return {
        "generated_at": _now(), "today": today_view, "gone_quiet": quiet, "pipeline": pipeline,
        "money_owed": money_owed, "credit_review": credit_review, "not_synced": not_synced,
        "monthly": monthly, "alerts": alerts, "counts": counts,
    }


# --- Phase 2: alert sending (daily digest + the auto actions) ------------------------------------
# Safe by default. Nothing leaves TradeHub unless CLAIMS_ALERTS_LIVE is truthy AND the caller does
# not pass dry_run. Even live, NO email is ever sent — the digest is posted as a Monday update on
# CLAIMS_DIGEST_ITEM (if set) and returned for Make to turn into a hello@ draft; the only Monday
# writes are the two internal actions the spec asks for (Delayed Resolution label, listing-fix
# update), both things sync_monday already does in kind.
def _env_true(name: str) -> bool:
    return (_os.environ.get(name) or "").strip().lower() in ("1", "true", "yes", "on")


def _delayed_label(claim: dict) -> str:
    """Board only has DG / WG Delayed Resolution; damaged -> DG, everything else -> WG."""
    return "DG Delayed Resolution" if (claim.get("type") == "damaged") else "WG Delayed Resolution"


def _digest_line(it: dict, extra: str | None = None) -> str:
    ref = it.get("claim_ref") or "?"
    order = it.get("sub_order") or it.get("order_no") or "?"
    sup = it.get("supplier") or "—"
    tail = extra or it.get("decision_needed") or it.get("next_action") or ""
    return "  • %s · order %s · %s%s" % (ref, order, sup, (" — %s" % tail if tail else ""))


def build_digest(d: dict | None = None) -> dict:
    """Readable daily digest from the dashboard: top (decisions + refund overdue), then the
    chase/awareness sections. Pure read — no side effects."""
    d = d or dashboard()
    a = d.get("alerts") or {}
    c = d.get("counts") or {}
    CAP = 12
    lines = ["Claims digest — %s" % _dt.date.today().isoformat(),
             "Open %s · decisions %s · gone quiet %s · awaiting credit %s (£%.2f owed) · not synced %s"
             % (c.get("open", 0), c.get("decisions", 0), c.get("gone_quiet", 0),
                c.get("awaiting_credit", 0), c.get("owed_total_gbp", 0) or 0, c.get("not_synced", 0))]

    def block(title, items, extra=None):
        if not items:
            return
        lines.append("")
        lines.append("%s (%d):" % (title, len(items)))
        for it in items[:CAP]:
            lines.append(_digest_line(it, extra(it) if extra else None))
        if len(items) > CAP:
            lines.append("  … +%d more" % (len(items) - CAP))

    # TOP — things that need a person today
    block("TOP · Decisions waiting", a.get("decision_waiting") or [])
    block("TOP · Refunds overdue on returns", a.get("refund_overdue") or [],
          extra=lambda it: "%s days since return" % it.get("days_since_return"))
    # awareness / chases
    block("Supplier hasn't replied", a.get("supplier_no_reply") or [],
          extra=lambda it: "%s wkg days" % it.get("supplier_silence_wd"))
    block("Supplier credit overdue (chase)", a.get("supplier_credit_overdue") or [],
          extra=lambda it: "£%.2f owed, %s days" % (it.get("owed_gbp") or 0, it.get("days_waiting")))
    block("Customer gone quiet", a.get("customer_gone_quiet") or [],
          extra=lambda it: "%s wkg days silent" % it.get("silence_wd"))
    block("Returns not collected", a.get("return_not_collected") or [],
          extra=lambda it: "approved %s wkg days ago" % it.get("approved_wd"))
    block("Listing fixes (Natasha)", a.get("listing_fix_needed") or [])
    if len(lines) <= 2:
        lines.append("")
        lines.append("Nothing needs attention today.")
    return {"generated_at": _now(), "date": _dt.date.today().isoformat(),
            "text": "\n".join(lines), "counts": c,
            "top": {"decision_waiting": a.get("decision_waiting") or [],
                    "refund_overdue": a.get("refund_overdue") or []},
            "chases": {"supplier_no_reply": a.get("supplier_no_reply") or [],
                       "supplier_credit_overdue": a.get("supplier_credit_overdue") or []}}


def run_alerts(dry_run: bool = True) -> dict:
    """Run the daily alert actions. dry_run (default) computes everything and changes nothing.
    Live (dry_run False AND CLAIMS_ALERTS_LIVE set): (5) set AfterSales -> Delayed Resolution on
    claims silent >= 5 working days, (9) post a Monday listing-fix update naming Natasha (once per
    claim), and post the digest as a Monday update on CLAIMS_DIGEST_ITEM if set. Never sends email."""
    live = (not dry_run) and _env_true("CLAIMS_ALERTS_LIVE")
    d = dashboard()
    digest = build_digest(d)
    a = d.get("alerts") or {}
    token = ds.get_token() if live else None
    actions = {"delayed_resolution": [], "listing_fix": [], "digest_posted": False}

    # 5. Delayed resolution -> AfterSales label (DG/WG Delayed Resolution)
    for it in (a.get("delayed_resolution") or []):
        label = _delayed_label(it)
        rec = {"claim_ref": it.get("claim_ref"), "monday_item_id": it.get("monday_item_id"),
               "label": label, "done": False}
        if live and it.get("monday_item_id"):
            err = _retry(lambda: ds.op_set_status(it["monday_item_id"], label, AFTERSALES_COL, token))
            if err:
                rec["error"] = err
            else:
                rec["done"] = True
                sdb.claim_event_insert({"claim_id": it["id"], "actor": "tradehub",
                                        "kind": "stage_change",
                                        "summary": "Alert: AfterSales → %s (customer silent)" % label})
        actions["delayed_resolution"].append(rec)

    # 9. Listing fix -> one Monday update naming Natasha, deduped on prior note
    for it in (a.get("listing_fix_needed") or []):
        rec = {"claim_ref": it.get("claim_ref"), "monday_item_id": it.get("monday_item_id"), "done": False}
        already = False
        try:
            already = any((e.get("kind") == "note" and "listing fix" in (e.get("summary") or "").lower())
                          for e in sdb.claim_events_for(it["id"]))
        except Exception:  # noqa: BLE001
            already = False
        if already:
            rec["skipped"] = "already flagged"
        elif live and it.get("monday_item_id"):
            body = ("Listing fix needed — Natasha (product pages). Claim %s · order %s. %s"
                    % (it.get("claim_ref"), it.get("sub_order") or it.get("order_no"),
                       it.get("next_action") or ""))
            err = _retry(lambda: ds.monday_post_update(it["monday_item_id"], body, token))
            if err:
                rec["error"] = err
            else:
                rec["done"] = True
                sdb.claim_event_insert({"claim_id": it["id"], "actor": "tradehub", "kind": "note",
                                        "summary": "Listing fix flagged to Natasha"})
        actions["listing_fix"].append(rec)

    # digest delivery — Monday update on a configured item (internal); Make can also use the payload
    digest_item = _os.environ.get("CLAIMS_DIGEST_ITEM")
    if live and digest_item:
        err = _retry(lambda: ds.monday_post_update(int(digest_item), digest["text"], token))
        actions["digest_posted"] = not err
        if err:
            actions["digest_error"] = err

    return {"dry_run": dry_run, "live": live,
            "live_switch": _env_true("CLAIMS_ALERTS_LIVE"),
            "digest": digest, "actions": actions}
