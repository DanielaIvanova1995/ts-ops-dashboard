"""
Headless invoice auto-checker (the scheduled cloud runner).

Pulls 'Needs Review' invoices from Monday, de-dupes Eurocell's second copy (deleting it and
clearing its amount from the order's INV1..INV5 columns), runs the SAME 3-way check the app
uses (invoice_core), and files each result on Monday:
  fully matched + margin in band -> Approved (To QB)   (pushed)
  matched but below the floor     -> Matched (TradeHub) (held)
  a real problem                  -> Discrepancy        (+ reason saved)
  anything unreadable/uncertain   -> left in Needs Review

SAFETY: DRY_RUN is ON by default — it only LOGS what it would do and writes NOTHING. Set
DRY_RUN=0 (or false) to make it write to Monday.

Env:  MONDAY_API_TOKEN, SHOPIFY_STORE, (SHOPIFY_ADMIN_TOKEN | SHOPIFY_CLIENT_ID+SECRET),
      ANTHROPIC_API_KEY.
Opt:  DRY_RUN (default '1'), INV_MARGIN_MIN (5), INV_MARGIN_MAX (35), MAX_INVOICES (40 cap).
"""
import os
import sys
import json
import time

_HERE = os.path.dirname(os.path.abspath(__file__))

# Local runs can use a .env; CI provides the env directly.
_ENV = os.path.join(_HERE, ".env")
if os.path.exists(_ENV):
    for _line in open(_ENV, encoding="utf-8"):
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

import data_sources as ds          # noqa: E402  (after .env load)

# Shopify cost-per-item for SHOPIFY_COST_SUPPLIERS (Edmundson), memoised across the run so the
# scheduled checker prices those lines off Shopify cost identically to the web app.
_SHOP_COST_CACHE: dict = {}


def _shopify_cost(sku):
    k = (sku or "").strip().lower()
    if not k:
        return None
    if k in _SHOP_COST_CACHE:
        return _SHOP_COST_CACHE[k]
    try:
        v = ds.shopify_variant_cost(sku)
    except Exception:  # noqa: BLE001
        v = None
    _SHOP_COST_CACHE[k] = v
    return v
import invoice_core as core        # noqa: E402

NEEDS_REVIEW_LABEL = 3             # status7__1 "Needs Review"
MATCHED_LABEL = 9                  # status7__1 "Matched (TradeHub)" — auto-matched, awaiting approval
DRY_RUN = os.environ.get("DRY_RUN", "1").strip().lower() not in ("0", "false", "no", "off")
LO = float(os.environ.get("INV_MARGIN_MIN", core.MARGIN_PUSH_MIN))
HI = float(os.environ.get("INV_MARGIN_MAX", core.MARGIN_PUSH_MAX))
MAX_INVOICES = int(os.environ.get("MAX_INVOICES", "40"))


def log(*a):
    print(*a, flush=True)


def _load_lookup():
    p = os.path.join(_HERE, "pricing_lookup.json")
    if os.path.exists(p):
        try:
            return json.load(open(p, encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            log("WARN: couldn't read pricing_lookup.json —", e)
    return {"items": [], "supplier_titles": {}}


def _dedup(invs):
    """Delete duplicate invoices (same order + invoice number) and clear the duplicate's
    amount from the order's INV columns. Returns the kept list."""
    kept, dups = core.dedup_plan(invs)
    if not dups:
        return kept
    order_state = {}
    for d in dups:
        log(f"  DUPLICATE {d.get('invoice_no')} (order {d.get('order_no')}, "
            f"£{d.get('total')}) -> {'would delete' if DRY_RUN else 'deleting'}")
        if DRY_RUN:
            continue
        try:
            ds.delete_subitem(d.get("sub_id"))
        except Exception as e:  # noqa: BLE001
            log("     delete failed:", str(e)[:120])
            continue
        pid, amt = d.get("order_item_id"), d.get("total")
        if pid and isinstance(amt, (int, float)):
            cols = order_state.setdefault(pid, dict(d.get("inv_columns") or {}))
            col = next((c for c, v in cols.items()
                        if isinstance(v, (int, float)) and abs(v - amt) <= 0.01), None)
            if col:
                try:
                    ds.set_order_number(pid, col, None)
                    cols[col] = None
                except Exception as e:  # noqa: BLE001
                    log("     INV-column clear failed:", str(e)[:120])
    return kept


def _read_pdf(inv):
    try:
        url = ds.monday_asset_url(inv["asset_id"])
        if not url:
            return {"error": "no download link"}
        return ds.read_invoice_pdf(url)
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}


# Each run only processes MAX_INVOICES (memory-bounded PDF parsing). With a big Needs-Review backlog in
# board order (oldest first), the runner used to re-chew the same stuck front every run and never reach
# the approvable invoices behind them — so they sat until a manual run. The cooldown below records which
# invoices were CHECKED-AND-LEFT and skips them for INV_RECHECK_HOURS, so each run ADVANCES through the
# whole queue; stuck ones are revisited later (to catch any that became approvable).
_SEEN_KEY = "invoice_check_seen"
_RECHECK_H = float(os.environ.get("INV_RECHECK_HOURS", "36"))


def _now_iso():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def _load_seen():
    try:
        import supabase_db
        if supabase_db.configured():
            return dict((supabase_db.config_get(_SEEN_KEY) or {}).get("rows") or {})
    except Exception:  # noqa: BLE001
        pass
    return {}


def _save_seen(seen):
    try:
        import supabase_db
        from datetime import datetime, timezone, timedelta
        if not supabase_db.configured():
            return
        keep_after = (datetime.now(timezone.utc) - timedelta(hours=_RECHECK_H * 3)).isoformat()
        pruned = {k: v for k, v in seen.items() if v >= keep_after}
        supabase_db.config_set(_SEEN_KEY, {"rows": pruned})
    except Exception:  # noqa: BLE001
        pass


def _line_out(l):
    o = {k: v for k, v in l.items() if k != "issues" and not str(k).startswith("_")}
    o["issues"] = [list(x) for x in (l.get("issues") or [])]
    return o


def _store_verdict(sub_id, out):
    """Save this check's verdict to the SAME store the invoices page reads
    (supabase invoice_web_verdicts), so an invoice the auto-checker has looked at shows its result
    and reason on the page WITHOUT anyone pressing Check — and the 'not checked' filter reflects
    reality. Best-effort; never blocks the run. A verdict is a read-cache, not a Monday/QB write,
    but we still only persist on live runs so a dry run changes nothing anywhere."""
    try:
        import supabase_db
        if supabase_db.configured() and sub_id and isinstance(out, dict):
            supabase_db.invoice_web_verdict_set(str(sub_id), out)
    except Exception:  # noqa: BLE001
        pass


def main(check_only=False, dry_run=None, max_total=None):
    """Headless invoice auto-check. check_only=True marks clean, in-margin invoices 'Matched
    (TradeHub)' for Daniela to approve (NEVER writes the approve label / never touches QuickBooks),
    and leaves everything else in Needs Review. dry_run overrides the env DRY_RUN."""
    dry = DRY_RUN if dry_run is None else bool(dry_run)
    log(f"=== invoice auto-check — {'DRY RUN (writes NOTHING)' if dry else 'LIVE'}"
        f"{' · CHECK-ONLY (mark Matched, no approve)' if check_only else ''} "
        f"· push floor {LO:.0f}% · flag > {HI:.0f}% ===")
    lookup = _load_lookup()
    pidx = core.pricelist_index(lookup)
    tidx = core.supplier_title_index(lookup)
    cidx = core.supplier_code_index(pidx)
    log(f"pricelist: {len(pidx)} SKUs · supplier-titles: {len(tidx)} · supplier-codes: {len(cidx)}")

    # Full-auto also sweeps already-Matched invoices so the current Matched backlog gets pushed to QB
    # too; check-only only looks at Needs Review.
    labels = [NEEDS_REVIEW_LABEL] if check_only else [NEEDS_REVIEW_LABEL, MATCHED_LABEL]
    try:
        data = ds.fetch_invoices_by_status(labels, limit=500)
    except Exception as e:  # noqa: BLE001
        log("ERROR: couldn't fetch invoices from Monday —", e)
        return {"ok": False, "error": str(e)[:160]}
    invs = [i for i in data.get("invoices", []) if not core.is_excluded_supplier(i.get("supplier"))]
    skipped = len(data.get("invoices", [])) - len(invs)
    log(f"Needs Review: {len(invs)} invoice(s)"
        + (f" ({skipped} excluded supplier(s) skipped)" if skipped else ""))
    if not invs:
        log("Nothing to do.")
        return 0

    invs = _dedup(invs)
    amt_dups = core.amount_dup_ids(invs)          # same order + same £, different inv number

    # Advance through the queue: skip invoices already checked-and-left within the cooldown, so each run
    # reaches NEW/unseen ones instead of re-chewing the oldest stuck front. If everything is on cooldown,
    # revisit the whole backlog (so nothing is skipped forever).
    from datetime import datetime, timezone, timedelta
    seen = {} if dry else _load_seen()
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=_RECHECK_H)).isoformat()
    fresh = [i for i in invs if seen.get(str(i.get("sub_id")), "") < cutoff]
    n_skipped = len(invs) - len(fresh)
    if n_skipped:
        log(f"  skipping {n_skipped} checked in the last {_RECHECK_H:.0f}h — advancing the queue")
    queue = fresh if fresh else invs

    left = {}     # sub_ids left in Needs Review this run → put on cooldown so the next run moves on
    n = pushed = held = flagged = review = dupflag = fail = 0
    for inv in queue[:(max_total or MAX_INVOICES)]:
        n += 1
        no, sup, sid = inv.get("invoice_no"), inv.get("supplier"), inv.get("shopify_order_id")
        # Suspected double-invoice → never auto-approve; leave in Needs Review with a note.
        if str(inv.get("sub_id")) in amt_dups:
            dupflag += 1
            log(f"  {no} ({sup}, order {inv.get('order_no')}): POSSIBLE DUPLICATE — same £ as "
                f"invoice {amt_dups[str(inv['sub_id'])]} -> left in Needs Review")
            if not dry:
                try:
                    ds.set_subitem_text(
                        inv["sub_id"], "text_mm3gh2za",
                        f"POSSIBLE DUPLICATE — same £{inv.get('total')} as invoice "
                        f"{amt_dups[str(inv['sub_id'])]} on this order (different number). "
                        "Check you're not paying twice.")
                except Exception:  # noqa: BLE001
                    pass
            if not dry:
                _store_verdict(inv.get("sub_id"), {
                    "ok": True, "matched": False, "supplier": sup, "invoice_no": no,
                    "order_no": inv.get("order_no"), "total": inv.get("total"),
                    "margin": inv.get("order_margin_live"), "suggested_action": "hold",
                    "discrepancy_reason": (f"Possible duplicate — same £{inv.get('total')} as invoice "
                                           f"{amt_dups[str(inv['sub_id'])]} on this order.")})
            left[str(inv.get("sub_id"))] = _now_iso()
            continue
        if not inv.get("asset_id"):
            review += 1
            log(f"  {no} ({sup}): no PDF attached — left for review")
            if not dry:
                _store_verdict(inv.get("sub_id"), {
                    "ok": True, "matched": False, "no_pdf": True, "supplier": sup, "invoice_no": no,
                    "order_no": inv.get("order_no"), "margin": inv.get("order_margin_live"),
                    "suggested_action": "review", "discrepancy_reason": "No PDF attached to this invoice"})
            left[str(inv.get("sub_id"))] = _now_iso()
            continue
        parsed = _read_pdf(inv)
        if parsed.get("error"):
            fail += 1
            log(f"  {no} ({sup}): unreadable — {parsed['error'][:90]}")
            if not dry:
                _store_verdict(inv.get("sub_id"), {
                    "ok": True, "matched": False, "supplier": sup, "invoice_no": no,
                    "order_no": inv.get("order_no"), "margin": inv.get("order_margin_live"),
                    "suggested_action": "review",
                    "discrepancy_reason": "Invoice PDF couldn't be read: " + str(parsed["error"])[:120]})
            left[str(inv.get("sub_id"))] = _now_iso()
            continue
        try:
            lines = ds.fetch_order_line_items(sid) if sid else None
        except Exception:  # noqa: BLE001
            lines = None
        # Split order (Monday part like "32290-1"): keep only the live Shopify lines whose vendor maps
        # to THIS supplier — so another supplier's products don't leak in, but re-added/edited lines are
        # still caught (order 32290: RFLB36 removed then re-added). Empty filter → fall back to Monday's
        # cached part list via order_candidates.
        import re as _re
        _op = (inv.get("order_part") or "").strip()
        _on = (inv.get("order_no") or "").strip()
        if lines and bool(_re.search(r"-\d+$", _op)) and _op != _on:
            _supc = core.canon_supplier(sup)
            lines = [l for l in lines if core.canon_supplier(l.get("vendor") or "") == _supc] or None
        order = core.order_candidates(lines, inv.get("order_items"))
        ship = None
        sup_n = core.norm_code(sup)
        # Suppliers whose carriage depends on the delivery POSTCODE (zone or door-count + surcharge).
        if (core.is_carron(sup_n) or core.is_ctie(sup_n)
                or sup_n.startswith(("lpd", "jbkind", "deanta", "southern"))) and sid:
            try:
                ship = ds.fetch_order_shipping(sid)
            except Exception:  # noqa: BLE001
                ship = None
        # 'TO POST' orders come in to our Derby office free (supplier's local branch) and we post them
        # on — so the supplier should bill NO carriage; force expected delivery to £0 and flag any charge.
        _to_post = (inv.get("branch") or "").strip().upper().startswith("TO POST")
        res = core.check_invoice(parsed, sup, order, pidx, tidx, cidx, ship,
                                 agreed_cost=inv.get("agreed_cost"),
                                 single_invoice=(inv.get("n_invoices") == 1),
                                 to_post=_to_post, shopify_cost_fn=_shopify_cost)
        is_cn = isinstance(parsed.get("total"), (int, float)) and parsed["total"] < 0
        matched = res["n_issues"] == 0 or res.get("agreed_total_match")
        if res.get("agreed_total_match"):
            # Single invoice total == agreed £ to supplier → price confirmed; approve regardless of margin.
            label, action = core.APPROVED_QB_LABEL, "push"
        else:
            label, action = core.push_decision(matched, is_cn, inv.get("order_margin_live"),
                                                sup, LO, HI)
        # Order-level double-charge guard: don't auto-APPROVE when the WHOLE order has been
        # over-invoiced across ALL its invoices/credits (a 2nd invoice re-billing items a 1st already
        # covered — order 31371, each looks fine alone). Hold it in Needs Review for a human to query.
        if action == "push" and not is_cn:
            try:
                _ov = ds.order_overbilled(inv.get("order_item_id"), inv.get("to_us"),
                                          core.SUPPLIER_RULES.get(core.norm_code(sup), {}).get("push_min", LO))
            except Exception:  # noqa: BLE001
                _ov = None
            if _ov:
                action = "hold"
                log(f"  {inv.get('invoice_no')} ({sup}, order {inv.get('order_no')}): matched BUT order "
                    f"over-invoiced — {_ov['n']} invoices total £{_ov['billed']:.2f} vs sell "
                    f"£{_ov['sell']:.2f} ({_ov['projected_margin']}%) -> held (possible double-charge)")
        m = inv.get("order_margin_live")
        # Record this verdict where the invoices page reads it, so the invoice shows its result and
        # reason without anyone pressing Check (fixes the "not checked" pile looking un-checked).
        if not dry:
            _store_verdict(inv.get("sub_id"), {
                "ok": True, "matched": matched, "n_issues": res.get("n_issues"),
                "incomplete": res.get("incomplete"), "missing": res.get("missing") or [],
                "lines": [_line_out(l) for l in (res.get("lines") or [])],
                "verdict": core.verdict(res), "margin": m, "supplier": sup,
                "invoice_no": no, "order_no": inv.get("order_no"), "total": parsed.get("total"),
                "suggested_action": action, "suggested_label": label,
                "discrepancy_reason": (None if matched else core.discrepancy_reason(res))})
        verb = "would set" if dry else "set"
        # Only auto-APPROVE or auto-HOLD. Never auto-mark Discrepancy — that's set by hand
        # after review + emailing the supplier. High-margin 'flag' and real mismatches are
        # LEFT in Needs Review.
        if action == "push":
            pushed += 1
        elif action == "hold":
            held += 1
        elif action == "flag":
            flagged += 1
            log(f"  {no} ({sup}, order {inv.get('order_no')}): matched, margin {m} > {HI:.0f}% "
                "-> left in Needs Review (high margin — check for a missing invoice)")
            left[str(inv.get("sub_id"))] = _now_iso()
            continue
        else:
            review += 1
            log(f"  {no} ({sup}, order {inv.get('order_no')}): {res['n_issues']} issue(s) "
                "-> left in Needs Review for you to check")
            left[str(inv.get("sub_id"))] = _now_iso()
            continue
        # FULL-AUTO: a clean, in-margin invoice (action "push") is approved straight to QuickBooks —
        # create the bill + mark 'Approved (To QB by TradeHub)'. CHECK-ONLY instead marks it
        # 'Matched (TradeHub)' for Daniela. A 'hold' (matched but low margin) is left in Needs Review.
        if action == "push" and not check_only:
            if dry:
                log(f"  {no} ({sup}, order {inv.get('order_no')}): margin {m} -> would APPROVE to QB")
            else:
                ap = ds.qbo_approve_invoice(inv.get("invoice_no"), inv_date=parsed.get("invoice_date"))
                if ap.get("ok"):
                    log(f"  {no} ({sup}, order {inv.get('order_no')}): margin {m} -> {ap.get('detail')}")
                else:
                    held += 1; pushed -= 1    # couldn't approve → leave for review, count correction
                    log(f"  {no} ({sup}): NOT approved — {ap.get('detail')} (left in place)")
            time.sleep(0.2)
            continue
        write_label = ("Matched (TradeHub)" if (check_only and action == "push") else label)
        write_it = (not check_only) or (action == "push")
        log(f"  {no} ({sup}, order {inv.get('order_no')}): {res['n_issues']} issue(s), "
            f"margin {m if m is not None else '—'} -> {verb} {write_label if write_it else 'left in Needs Review'}")
        if not dry and write_it:
            try:
                ds.set_invoice_status(inv["sub_id"], write_label)
            except Exception as e:  # noqa: BLE001
                log("     status write failed:", str(e)[:120])
        time.sleep(0.2)

    if not dry and left:
        seen.update(left)
        _save_seen(seen)
    log(f"=== done · checked {n} · {'matched' if check_only else 'push'} {pushed} · hold {held} · "
        f"flag {flagged} · review {review} · possible-dup {dupflag} · unreadable {fail} ===")
    if dry:
        log("DRY RUN — nothing was written to Monday. Set DRY_RUN=0 to go live.")
    return {"ok": True, "checked": n, "matched": pushed, "hold": held, "flag": flagged,
            "review": review, "dup": dupflag, "fail": fail}


REPORT_BOARD_NAME = "TradeHub — Invoice Auto-check Reports"


def report_run(hours=24):
    """Daily digest: read the subitems activity log for the last `hours`, list what was moved
    to Approved (To QB) and Matched (TradeHub), and POST it to a Monday board (created on first
    run). DRY_RUN just logs it."""
    from datetime import datetime, timezone, timedelta
    to_dt = datetime.now(timezone.utc)
    from_dt = to_dt - timedelta(hours=hours)
    token = ds.get_token()
    try:
        logs = ds.fetch_board_activity(
            ds.SUBITEMS_BOARD_ID, from_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            to_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), token=token)
    except Exception as e:  # noqa: BLE001
        log("ERROR fetching activity log:", e)
        return 1
    APPROVED = {"Approved (To QB)", "CN Approved (To QB)"}
    approved, matched = {}, {}
    for lg in logs:
        if lg.get("event") != "update_column_value":
            continue
        try:
            d = json.loads(lg.get("data") or "{}")
        except Exception:  # noqa: BLE001
            continue
        if d.get("column_id") != "status7__1":
            continue
        new = (((d.get("value") or {}).get("label") or {}).get("text"))
        sid = str(d.get("pulse_id"))
        if new in APPROVED:
            approved[sid] = d.get("pulse_name")
            matched.pop(sid, None)
        elif new == "Matched (TradeHub)" and sid not in approved:
            matched[sid] = d.get("pulse_name")

    ids = list(set(approved) | set(matched))
    details = ds._fetch_subitem_details(ids, token) if ids else {}

    def _amt(sid):
        v = (details.get(sid) or {}).get("total")
        return v if isinstance(v, (int, float)) else 0.0

    def _fmt(group):
        rows = []
        for sid, no in group.items():
            det = details.get(sid) or {}
            a = f"£{_amt(sid):,.2f}" if _amt(sid) else "—"
            rows.append(f"- {det.get('invoice_no') or no}  ·  order {det.get('order_no') or '?'}"
                        f"  ·  {det.get('supplier') or '?'}  ·  {a}")
        return rows or ["- none"]

    today = to_dt.astimezone().strftime("%d %b %Y")
    ap_tot = sum(_amt(s) for s in approved)
    mt_tot = sum(_amt(s) for s in matched)
    body = "\n".join(
        [f"Invoice auto-check — {today} (last {hours}h)", "",
         f"APPROVED TO QB: {len(approved)}  (£{ap_tot:,.2f})"] + _fmt(approved)
        + ["", f"MATCHED — held for review: {len(matched)}  (£{mt_tot:,.2f})"] + _fmt(matched))
    title = f"Auto-check {today} — {len(approved)} approved, {len(matched)} matched"
    log("=== daily report ===")
    log(body)
    if DRY_RUN:
        log("\nDRY RUN — not posting to Monday.")
        return 0
    try:
        board = ds.monday_find_or_create_board(REPORT_BOARD_NAME, token)
        item = ds.monday_create_item(board, title, token)
        ds.monday_post_update(item, body, token)
        log(f"\nPosted to Monday board '{REPORT_BOARD_NAME}' (item {item}).")
    except Exception as e:  # noqa: BLE001
        log("ERROR posting report to Monday:", e)
        return 1
    return 0


if __name__ == "__main__":
    if "--report" in sys.argv:
        sys.exit(report_run(int(os.environ.get("REPORT_HOURS", "24"))))
    _r = main(check_only=("--check-only" in sys.argv))
    sys.exit(0 if (isinstance(_r, dict) and _r.get("ok")) else (_r if isinstance(_r, int) else 1))

