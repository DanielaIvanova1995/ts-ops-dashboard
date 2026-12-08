"""Native invoice importer — replaces the ~24 Make "Process Invoices & Credit notes - <supplier>"
scenarios with ONE supplier-agnostic job that runs inside TradeHub.

Flow (per new email with a PDF, in the accounts@ mailbox's invoice folders):
  1. skip if we've already handled it (de-dup by internetMessageId, in Supabase)
  2. read the PDF with Claude -> total, invoice number, due date, order (PO) number, doc type
  3. find the order on Monday by number (text_mkv6z0nt)
  4. create the invoice subitem (total -> numbers4, Payment Status -> Needs Review,
     due date -> date0) and attach the PDF (file_mm38gx3j)
  5. log the outcome (imported / failed / skipped) for the on-screen list + de-dup

Safe by design: `dry_run=True` does everything EXCEPT writing to Monday (and doesn't mark the
email handled) — so we can shadow-run alongside Make and eyeball that it matches before cutover.
Every email is handled independently; one bad PDF never stops the batch. De-dup means a re-run
never double-creates. Reuses the same Claude parser + Monday/Outlook plumbing the app already has.
"""
from __future__ import annotations

import base64
import hashlib
import re

import data_sources as ds
import order_routing

try:
    import supabase_db
except Exception:  # noqa: BLE001 — importer still runs without Supabase (Monday dedup is the backstop)
    supabase_db = None


def _failed_pos_from_log(limit: int = 800) -> list:
    """Distinct order/PO numbers of invoices that FAILED to import because the order wasn't on the
    main board ('no order on Monday for PO …') — read from the durable import log."""
    if not (supabase_db and supabase_db.configured()):
        return []
    rows = supabase_db.invoice_import_recent(limit=limit, status="failed") or []
    pos, seen = [], set()
    for r in rows:
        d = r.get("detail") or ""
        m = re.search(r"no order on Monday for PO\s+['\"]?([A-Za-z0-9][A-Za-z0-9/_-]*)", d)
        if not m:
            continue
        po = m.group(1).strip().strip("'\"")
        if po and po.lower() not in ("none", "null") and po.lower() not in seen:
            seen.add(po.lower())
            pos.append(po)
    return pos


def restore_archived_orders(dry_run: bool = False, limit: int = 25) -> dict:
    """Move orders that invoices failed to import against — because they'd been archived — from the
    'Archive 2026' board BACK to the main Orders board's 'Delivered Orders' group, so the invoices
    can be re-imported. Reads the failed-import log itself. Maps every safe field across by name, and
    re-sets the Supplier by label after the move (a dropdown can't be mapped by index across boards).
    Skips any order that's already live, or not found on the archive. dry_run reports only.
    Returns {ok, failed_pos, already_live, not_found, restored, would_restore, failed, capped, items}."""
    out = {"ok": True, "dry_run": dry_run, "failed_pos": 0, "already_live": 0, "not_found": 0,
           "restored": 0, "would_restore": 0, "failed": 0, "capped": False, "items": [], "error": None}
    pos = _failed_pos_from_log()
    out["failed_pos"] = len(pos)
    if not pos:
        return out
    colmap = None
    if not dry_run:
        try:
            colmap = ds.archive_to_orders_column_map()
        except Exception as e:  # noqa: BLE001
            out.update(ok=False, error=f"couldn't map columns: {str(e)[:150]}")
            return out
    done = 0
    for po in pos:
        rec = {"po": po}
        try:
            live = ds.find_order_item_by_number(po)
        except Exception:  # noqa: BLE001
            live = None
        if live:
            out["already_live"] += 1
            rec["status"] = "already on Orders — skipped"
            out["items"].append(rec)
            continue
        try:
            arc = ds.find_archive_order_items(po)
        except Exception:  # noqa: BLE001
            arc = []
        if not arc:
            out["not_found"] += 1
            rec["status"] = "not found on Archive 2026"
            out["items"].append(rec)
            continue
        a = arc[0]
        rec.update(archive_item=a["id"], name=a.get("name"), supplier=a.get("supplier"))
        if dry_run:
            out["would_restore"] += 1
            rec["status"] = "would restore → Delivered Orders"
            out["items"].append(rec)
            continue
        if done >= limit:
            out["capped"] = True
            break
        try:
            ds.move_item_to_board(a["id"], ds.ORDERS_BOARD_ID, ds.ORDERS_DELIVERED_GROUP, colmap)
            # Re-set the supplier by label (the dropdown can't map by index across boards).
            if a.get("supplier"):
                try:
                    ds.op_set_supplier(a["id"], a["supplier"])
                except Exception:  # noqa: BLE001
                    pass
            out["restored"] += 1
            done += 1
            rec["status"] = "restored → Delivered Orders"
        except Exception as e:  # noqa: BLE001
            out["failed"] += 1
            rec["status"] = f"move failed: {str(e)[:90]}"
        out["items"].append(rec)
    return out


def _norm_sup(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _resolve_supplier_label(name: str) -> str | None:
    """Best-guess Monday Supplier label for a free-text invoice supplier name, via order_routing's
    CANON map — so a trading name resolves to who we file under (e.g. 'Roxor Group' → Nuie,
    'Painters World' → Decor8). Longest matching CANON key wins to avoid short false hits."""
    n = _norm_sup(name)
    if not n:
        return None
    best = None
    for key, label in order_routing.CANON.items():
        if key and key in n and (best is None or len(key) > len(best[0])):
            best = (key, label)
    return best[1] if best else None


def _sup_match(invoice_supplier: str, monday_supplier: str) -> bool:
    """True if an invoice's supplier is the same company as a Monday order line's supplier —
    tolerant of trading names (via CANON) and of extra words like 'Ltd'."""
    a, b = _norm_sup(invoice_supplier), _norm_sup(monday_supplier)
    if not a or not b:
        return False
    inv_label, mon_label = _resolve_supplier_label(invoice_supplier), _resolve_supplier_label(monday_supplier)
    for x in (inv_label, invoice_supplier):
        for y in (mon_label, monday_supplier):
            nx, ny = _norm_sup(x), _norm_sup(y)
            if nx and ny and (nx == ny or nx in ny or ny in nx):
                return True
    return a in b or b in a

# Bump if _INVOICE_HEADER_SYSTEM changes, so the durable parse cache re-reads once then re-caches.
HEADER_PARSE_VERSION = 2   # v2: added customer_name + customer_postcode (name/address matching)


def _parse_header_cached(pdf_bytes: bytes) -> dict:
    """Read an invoice PDF header with Claude, but reuse a durable parse (Supabase, keyed by the
    PDF's content hash) so a re-run — a failed-to-match invoice retried, or the same PDF re-sent —
    never re-pays Claude to read the identical file. Only SUCCESSFUL parses are cached, so a genuine
    API error (e.g. no credit) still retries next run. Falls back to a live read with no Supabase."""
    key = None
    if supabase_db:
        key = f"imp:{hashlib.sha1(pdf_bytes).hexdigest()}:v{HEADER_PARSE_VERSION}"
        try:
            hit = supabase_db.invoice_parse_get(key)
            if hit:
                return hit
        except Exception:  # noqa: BLE001
            pass
    parsed = ds.parse_invoice_header(base64.b64encode(pdf_bytes).decode())
    if key and isinstance(parsed, dict):
        try:
            supabase_db.invoice_parse_set(key, parsed)
        except Exception:  # noqa: BLE001
            pass
    return parsed

# Where invoices live: every subfolder under Inbox's "Suppliers" folder (Daniela 2026-09-06). When
# no explicit folder list is given, the importer scans ALL of these automatically.
INVOICE_PARENT_FOLDER = "Suppliers"
# Processed emails are always moved here (created if missing) — one fixed archive, no per-run choice.
DEFAULT_ARCHIVE_FOLDER = "Fully Processed - Claude"
# Optional explicit override (folder NAMES). Normally left empty so all Suppliers subfolders scan.
INVOICE_SCAN_FOLDERS: list[str] = []


def _order_no_candidates(po_number: str | None) -> list[str]:
    """Order-number forms to try against Monday, mirroring Make (base = first 5 chars of the PO
    ref). Tries the 5-char base first, then the full reference."""
    raw = (po_number or "").strip()
    if not raw:
        return []
    # Some suppliers prefix OUR order number with a label — 'ref30720', 'Ref: 30720', and (Eurocell)
    # 'po-32498-2', 'PO 32498', 'Order 32498'. Strip the label so it matches the bare order number on
    # Monday. Without this, the 5-char base of 'po-32498-2' is 'po-32' and it never tries 32498/32498-2
    # (confirmed: Eurocell inv 337918887, PO 'po-32498-2', while order 32498-2 was on Monday).
    stripped = re.sub(r"^\s*(?:ref|p\.?o\.?|order)[:\s#.\-]*", "", raw, flags=re.I).strip()
    if stripped:
        raw = stripped
    compact = re.sub(r"\s", "", raw)
    base = compact[:5]
    out = []
    for c in (base, compact, raw):
        if c and c not in out:
            out.append(c)
    return out


def _resolve_folder_ids(folder_names: list[str], mailbox: str, token) -> list[dict]:
    """Map folder NAMES to {id, name} using the mailbox's folder tree (case/space-insensitive)."""
    tree = ds.list_mail_folders_tree(mailbox, token=token)
    by_norm = {}
    for f in tree:
        by_norm.setdefault(ds._norm(f["name"]), f)
    out = []
    for nm in folder_names:
        f = by_norm.get(ds._norm(nm))
        if f:
            out.append({"id": f["id"], "name": f["name"]})
    return out


def backfill_imported_margins(limit: int = 500) -> dict:
    """One-off repair: for every ORDER we've imported invoices into (from the log), reconcile its
    INV slots against its actual invoice subitems — fixes orders whose margin is wrong because the
    slot step was missing. Email-independent (uses the import log). Duplicate-safe (matches counts,
    never overwrites). Returns {orders, filled, no_order, items:[...]}."""
    out = {"orders": 0, "filled": 0, "no_order": 0, "items": []}
    if not supabase_db:
        return out
    seen = set()
    for r in supabase_db.invoice_import_recent(limit=limit):
        if r.get("status") != "imported":
            continue
        ono = r.get("order_no")
        if not ono or ono in seen:
            continue
        seen.add(ono)
        try:
            order = ds.find_order_item_by_number(str(ono))
        except Exception:  # noqa: BLE001
            order = None
        if not order:
            out["no_order"] += 1
            continue
        out["orders"] += 1
        try:
            n = ds.reconcile_order_inv_slots(order["id"])
        except Exception:  # noqa: BLE001
            n = 0
        if n:
            out["filled"] += n
            out["items"].append({"order": ono, "slots_added": n})
    return out


def _norm_no(s: str) -> str:
    """Normalise an invoice number for duplicate comparison — strip a leading branch prefix
    ('01/1839520' -> '1839520', LPD), drop non-alphanumerics, lowercase, and strip a leading 'i'
    before a digit (PJH's 'I11703035' == Monday's '11703035')."""
    s = re.sub(r"^\s*\d{1,3}\s*/\s*", "", str(s or ""))     # LPD branch prefix
    n = re.sub(r"[^a-z0-9]", "", s.lower())
    if n[:1] == "i" and n[1:2].isdigit():
        n = n[1:]
    return n


def run_import(folders: list[str] | None = None, dry_run: bool = False,
               limit_per_folder: int = 40, mailbox: str | None = None,
               archive_folder_id: str | None = None, since_days: int | None = None,
               max_total: int | None = None, should_cancel=None,
               restore_archived: bool = True, restore_limit: int = 50) -> dict:
    """Scan the invoice folders and import each new invoice as a Monday subitem.

    folders: folder NAMES to scan (defaults to all Inbox/Suppliers subfolders).
    dry_run: parse + match + report, but write NOTHING and don't mark anything handled.
    archive_folder_id: if set (and not a dry run), a fully-handled email is MOVED here so the
        invoice folders empty out and it can't be re-read.
    since_days: only look at emails received within the last N days (recent invoices only).
    max_total: stop after this many emails have been handled this run (keeps each run bounded so a
        big backlog is chewed through over several runs instead of one giant, session-freezing pass).
    Returns a summary: {ok, scanned, imported, skipped, failed, archived, capped, items:[{...}]}.
    """
    mailbox = mailbox or ds.INVOICE_IMPORT_MAILBOX
    names = folders if folders is not None else (INVOICE_SCAN_FOLDERS or None)
    summary = {"ok": True, "dry_run": dry_run, "scanned": 0, "imported": 0,
               "skipped": 0, "failed": 0, "ignored": 0, "archived": 0, "capped": False,
               "items": [], "error": None}
    try:
        token = ds.ms_token()
    except Exception as e:  # noqa: BLE001
        summary.update(ok=False, error=f"Outlook not reachable: {str(e)[:160]}")
        return summary

    if names:                                          # explicit folder names given
        folders_resolved = _resolve_folder_ids(names, mailbox, token)
    else:                                              # default: all Inbox/Suppliers subfolders
        try:
            folders_resolved = [{"id": f["id"], "name": f["name"]}
                                for f in ds.list_child_folders(mailbox, INVOICE_PARENT_FOLDER, token)]
        except Exception as e:  # noqa: BLE001
            summary.update(ok=False, error=f"Couldn't list Suppliers folders: {str(e)[:160]}")
            return summary
    if not folders_resolved:
        summary.update(ok=False,
                       error=f"No invoice folders found (looked under '{INVOICE_PARENT_FOLDER}').")
        return summary

    # Resolve the fixed archive folder for live runs (create it if it doesn't exist).
    if not dry_run and not archive_folder_id:
        try:
            archive_folder_id = ds.find_or_create_mail_folder(mailbox, DEFAULT_ARCHIVE_FOLDER, token)
        except Exception:  # noqa: BLE001
            archive_folder_id = None

    # Before scanning (live runs), bring back any ARCHIVED order that has an invoice waiting to import
    # against it — otherwise that invoice can never match the live board and sits in the inbox forever
    # (Daniela 2026-12-04). Targeted: restore_archived_orders only un-archives orders named in the
    # failed-import log. The failed emails stay in the inbox and a failed row isn't 'seen', so they
    # auto-retry THIS run and now match the restored order. Bounded; never blocks the scan.
    if not dry_run and restore_archived:
        try:
            rr = restore_archived_orders(limit=restore_limit)
            summary["restored_orders"] = rr.get("restored", 0)
            summary["restore"] = {k: rr.get(k) for k in
                                  ("failed_pos", "restored", "already_live", "not_found", "failed")}
        except Exception as e:  # noqa: BLE001
            summary["restore_error"] = str(e)[:160]

    handled = 0
    for fol in folders_resolved:
        if max_total and handled >= max_total:
            summary["capped"] = True
            break
        if should_cancel and should_cancel():          # cooperative stop from the hub
            summary["cancelled"] = True
            break
        try:
            msgs = ds.list_folder_invoice_messages(mailbox, fol["id"], limit=limit_per_folder,
                                                   token=token, since_days=since_days)
        except Exception as e:  # noqa: BLE001
            summary["items"].append({"folder": fol["name"], "status": "folder_error",
                                     "detail": str(e)[:160]})
            continue
        for m in msgs:
            if max_total and handled >= max_total:
                summary["capped"] = True
                break
            if should_cancel and should_cancel():
                summary["cancelled"] = True
                break
            _handle_message(mailbox, m, fol["name"], dry_run, summary, token, archive_folder_id)
            handled += 1
        if summary.get("cancelled"):
            break
    return summary


def _handle_message(mailbox, msg, folder_name, dry_run, summary, token, archive_folder_id=None):
    """Process one email: may hold more than one invoice PDF (each handled separately)."""
    try:
        pdfs = ds.fetch_message_pdf_attachments(mailbox, msg["id"], token=token, max_items=6)
    except Exception as e:  # noqa: BLE001
        summary["failed"] += 1
        summary["items"].append({"folder": folder_name, "subject": msg.get("subject"),
                                 "status": "failed", "detail": f"couldn't read attachments: {e}"})
        return
    if not pdfs:
        return  # nothing to import (email without a PDF)

    all_clear = True   # every PDF imported or safely skipped → the email can be archived
    for i, a in enumerate(pdfs):
        outcome = _handle_pdf(mailbox, msg, folder_name, a, i, len(pdfs), dry_run, summary, token)
        if outcome not in ("imported", "skipped"):
            all_clear = False

    # Archive the email once everything on it is handled (live runs only).
    if archive_folder_id and not dry_run and all_clear:
        try:
            ds.move_message_to_folder(mailbox, msg["id"], archive_folder_id, token=token)
            summary["archived"] += 1
        except Exception:  # noqa: BLE001 — archiving is a convenience; dedup already protects us
            pass


def _handle_pdf(mailbox, msg, folder_name, a, i, n_pdfs, dry_run, summary, token):
    """Handle one invoice PDF. Returns the outcome string (imported/skipped/failed/would_import)."""
    key = f"{msg['internet_id']}#{i}" if n_pdfs > 1 else msg["internet_id"]
    # De-dup #1: this exact email already handled?
    if not dry_run and supabase_db and supabase_db.invoice_import_seen(key):
        summary["skipped"] += 1
        return "skipped"
    summary["scanned"] += 1
    rec = {"folder": folder_name, "subject": msg.get("subject"), "from": msg.get("from"),
           "file": a.get("name")}
    try:
        parsed = _parse_header_cached(a["bytes"])   # durable cache → failed retries don't re-pay
    except Exception as e:  # noqa: BLE001
        rec.update(status="failed", detail=f"couldn't read the PDF: {str(e)[:120]}")
        _finish(key, "failed", rec, summary, dry_run)
        return "failed"

    inv_no = (parsed.get("invoice_number") or "").strip() or (a.get("name") or "invoice")
    total = parsed.get("total")
    due = parsed.get("due_date")
    inv_date = parsed.get("invoice_date")
    po = parsed.get("po_number")
    doc_type = (parsed.get("document_type") or "").strip().lower()
    rec.update(invoice_no=inv_no, supplier=parsed.get("supplier_name"), total=total,
               doc_type=doc_type)

    # Only invoices and credit notes become subitems. Statements (and anything else — order
    # confirmations, delivery notes) are IGNORED, not failed: logged so they aren't re-read, and
    # left in the folder (not archived) in case they're needed elsewhere.
    if doc_type not in ("invoice", "credit_note"):
        rec.update(status="ignored", detail=f"ignored ({doc_type or 'not an invoice'})")
        summary["ignored"] = summary.get("ignored", 0) + 1
        summary["items"].append(rec)
        if not dry_run and supabase_db:
            supabase_db.invoice_import_log(key, "ignored", invoice_no=inv_no,
                                           supplier=parsed.get("supplier_name"), detail=rec["detail"])
        return "ignored"

    order = None
    for c in _order_no_candidates(po):
        try:
            order = ds.find_order_item_by_number(c, token=None)
        except Exception:  # noqa: BLE001
            order = None
        if order:
            rec["order_no"] = c
            break
    # Split order: the invoice shows the BASE number (e.g. 32100) but Monday holds the split parts
    # (32100-1, 32100-2). Find the parts and attach to the one whose SUPPLIER matches the invoice.
    if not order and po:
        inv_sup0 = parsed.get("supplier_name")
        for c in _order_no_candidates(po):
            try:
                parts = ds.find_order_items_by_number(c, token=None)
            except Exception:  # noqa: BLE001
                parts = []
            if not parts:
                continue
            sm = [p for p in parts if inv_sup0 and _sup_match(inv_sup0, p.get("supplier"))]
            chosen = sm[0] if len(sm) == 1 else (parts[0] if len(parts) == 1 else None)
            if chosen:
                order = {"id": chosen["id"], "name": chosen.get("name")}
                rec["order_no"] = chosen.get("order_no") or c
                if "-" in (chosen.get("order_no") or ""):
                    rec["detail"] = (f"matched split part {chosen.get('order_no')} "
                                     f"({chosen.get('supplier')})")
                break
    # Credit notes reference the ORIGINAL invoice number, not our PO — if the PO didn't match an
    # order, find the order that invoice number is logged under and credit it there.
    if not order and doc_type == "credit_note":
        for cand in (po, parsed.get("invoice_number")):
            if not cand:
                continue
            try:
                o2 = ds.find_order_by_subitem_invoice_no(str(cand))
            except Exception:  # noqa: BLE001
                o2 = None
            if o2:
                order = o2
                rec["order_no"] = o2.get("order_no") or rec.get("order_no")
                rec["detail"] = (f"credit note linked via invoice {cand} → order "
                                 f"{o2.get('order_no') or o2.get('name')}")
                break
    # Already on Monday? (added manually, or imported under another ref) → skip, don't show as failed.
    if not order:
        try:
            o_exist = ds.find_order_by_subitem_invoice_no(inv_no)
        except Exception:  # noqa: BLE001
            o_exist = None
        if o_exist:
            rec.update(status="skipped",
                       detail=f"already on Monday (order {o_exist.get('order_no') or o_exist.get('name')})")
            summary["skipped"] += 1
            summary["items"].append(rec)
            if not dry_run and supabase_db:
                supabase_db.invoice_import_log(key, "skipped", invoice_no=inv_no,
                                               order_no=o_exist.get("order_no"), detail=rec["detail"])
            return "skipped"
    # No order yet → try the CUSTOMER name + postcode on the invoice (drop-ship delivery address).
    # Runs even when a po_number was parsed but didn't resolve to a Monday order — Travis Perkins and
    # other merchants print their OWN ref (captured as po_number) rather than our order number, so the
    # only reliable link is the delivery address. Conservative: only auto-attach on a single confident
    # match (postcode + supplier/amount), so a parsed-but-unmatched ref can't cause a wrong attach.
    # Diagnostics for WHY the customer fallback didn't rescue this — appended to the failure detail so
    # we can tell apart "no customer parsed" / "customer not found on the live board" / "ambiguous".
    _mc = {"cust": False, "pc": False, "raw": None, "final": None}
    if not order:
        cust = (parsed.get("customer_name") or "").strip()
        cpc = (parsed.get("customer_postcode") or "").strip()
        _mc["cust"], _mc["pc"] = bool(cust), bool(cpc)
        if cust:
            try:
                cands = ds.find_orders_by_customer(cust, cpc or None)
            except Exception:  # noqa: BLE001
                cands = []
            _mc["raw"] = len(cands)
            inv_sup0 = parsed.get("supplier_name")
            if len(cands) > 1 and inv_sup0:
                sm2 = [c for c in cands if _sup_match(inv_sup0, c.get("supplier"))]
                if sm2:
                    cands = sm2
            if len(cands) > 1 and isinstance(total, (int, float)):
                am = [c for c in cands if isinstance(c.get("total"), (int, float))
                      and abs(c["total"] - total) <= 0.02]
                if am:
                    cands = am
            _mc["final"] = len(cands)
            if len(cands) == 1:
                order = {"id": cands[0]["id"], "name": cands[0].get("name")}
                rec["order_no"] = cands[0].get("order_no")
                rec["detail"] = (f"matched by customer {cust}{(' ' + cpc) if cpc else ''} → order "
                                 f"{cands[0].get('order_no')}")
    if not order:
        # Prefix the invoice date so the 'didn't import' list can show it (no schema change needed).
        _dp = f"{inv_date} · " if inv_date else ""
        _md = (f" [cust={'Y' if _mc['cust'] else 'N'} pc={'Y' if _mc['pc'] else 'N'}"
               f" cands={_mc['raw'] if _mc['raw'] is not None else '-'}"
               f"/{_mc['final'] if _mc['final'] is not None else '-'}]")
        rec.update(status="failed", detail=f"{_dp}no order on Monday for PO {po!r}{_md}")
        _finish(key, "failed", rec, summary, dry_run)
        return "failed"
    rec["order"] = order.get("name")

    # SPLIT ORDERS: one order number can have sibling lines (e.g. 31146-1, 31146-2), each a DIFFERENT
    # supplier. Attach THIS invoice to the sibling whose SUPPLIER matches the invoice's supplier, so a
    # Decor8 invoice never lands on the Nuie line and vice versa. Only reassigns on an unambiguous
    # single supplier match; keeps the number-matched line otherwise (and flags a clear mismatch).
    inv_sup = parsed.get("supplier_name")
    if inv_sup and rec.get("order_no"):
        try:
            sibs = ds.find_order_items_by_number(rec["order_no"], token=None)
        except Exception:  # noqa: BLE001
            sibs = []
        if len(sibs) > 1:
            matches = [s for s in sibs if _sup_match(inv_sup, s.get("supplier"))]
            cur_sup = next((s.get("supplier") for s in sibs
                            if str(s["id"]) == str(order["id"])), "") or ""
            if len(matches) == 1 and str(matches[0]["id"]) != str(order["id"]):
                m = matches[0]
                order = {"id": m["id"], "name": m["name"]}
                rec["order_no"] = m.get("order_no") or rec["order_no"]
                rec["order"] = m.get("name")
                rec["detail"] = (f"split: invoice supplier '{inv_sup}' → line "
                                 f"{m.get('order_no')} ({m.get('supplier')})")
            elif not matches and cur_sup and not _sup_match(inv_sup, cur_sup):
                rec["detail"] = (f"⚠️ split: invoice supplier '{inv_sup}' doesn't match line "
                                 f"{rec['order_no']} ({cur_sup}) and no sibling matched — check the split")

    # De-dup #2: is this invoice number ALREADY a subitem on the order? (re-sent email / Make copy)
    try:
        existing = {_norm_no(x) for x in ds.order_subitem_invoice_numbers(order["id"])}
    except Exception:  # noqa: BLE001
        existing = set()
    if _norm_no(inv_no) and _norm_no(inv_no) in existing:
        rec.update(status="skipped", detail=f"invoice {inv_no} already on order {rec['order_no']}")
        # Self-heal: make the order's INV slots match its invoice subitems (duplicate-safe), so an
        # invoice created before the slot step gets its total counted toward the margin.
        if not dry_run:
            try:
                if ds.reconcile_order_inv_slots(order["id"]):
                    rec["detail"] += " (added missing total to order margin)"
            except Exception:  # noqa: BLE001
                pass
        summary["skipped"] += 1
        summary["items"].append(rec)
        if not dry_run and supabase_db:
            supabase_db.invoice_import_log(key, "skipped", invoice_no=inv_no,
                                           order_no=rec.get("order_no"), detail=rec["detail"])
        return "skipped"

    if dry_run:
        rec["status"] = "would_import"
        summary["items"].append(rec)
        summary["imported"] += 1
        return "would_import"

    # Live: create subitem + attach PDF.
    try:
        sub = ds.create_invoice_subitem(order["id"], inv_no, total, due_date=due,
                                        invoice_date=inv_date)
        sub_id = sub.get("id")
        try:
            attached = ds.add_pdf_to_subitem_file(
                sub_id, a["bytes"], a.get("name") or f"{inv_no}.pdf")
            rec["detail"] = "PDF attached" if attached else "subitem made (PDF unverified)"
            if not inv_date:                     # no date on the PDF → defaulted to today
                rec["detail"] += " · invoice date defaulted to today"
        except Exception as e:  # noqa: BLE001
            rec["detail"] = f"subitem made but PDF attach failed: {str(e)[:100]}"
        # Put the invoice total into the order's INV slot (feeds profit + margin) — the step the Make
        # scenarios did after creating the subitem. Reconcile matches slots to the subitems, so a
        # second invoice with the same amount still gets its own slot.
        try:
            if not ds.reconcile_order_inv_slots(order["id"]) and isinstance(total, (int, float)):
                rec["detail"] = (rec.get("detail") or "") + " · ⚠️ no free INV slot for the total"
        except Exception:  # noqa: BLE001
            pass
        rec.update(status="imported", subitem_id=sub_id)
        _finish(key, "imported", rec, summary, dry_run)
        return "imported"
    except Exception as e:  # noqa: BLE001
        rec.update(status="failed", detail=f"couldn't create subitem: {str(e)[:120]}")
        _finish(key, "failed", rec, summary, dry_run)
        return "failed"


def _finish(key, status, rec, summary, dry_run):
    summary["items"].append(rec)
    if status == "imported":
        summary["imported"] += 1
    elif status == "failed":
        summary["failed"] += 1
    if not dry_run and supabase_db:
        supabase_db.invoice_import_log(
            key, status, supplier=rec.get("supplier"), order_no=rec.get("order_no"),
            invoice_no=rec.get("invoice_no"), subitem_id=rec.get("subitem_id"),
            total=rec.get("total"), detail=rec.get("detail"))
