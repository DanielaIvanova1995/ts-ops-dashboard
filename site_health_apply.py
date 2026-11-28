"""Site Health — APPLY approved product-data fixes to Shopify.

WRITES to the live store, so this only ever runs from /site/fix/apply with Daniela's explicit approval
of the drafted change. Scope is strictly the safe product-data fields: SEO title / meta description,
product description, and image ALT text. It NEVER touches prices, variants, publication status, or the
theme. Every change captures the BEFORE state and logs it (supabase_db.audit) so it can be undone.

Uses the Admin API 2026-10 — verified against the live schema: productUpdate(product: ProductUpdateInput)
with {id, descriptionHtml, seo:{title,description}}, and fileUpdate(files:[{id, alt}]) for image alt.
"""
from __future__ import annotations

import json

import requests

import data_sources as ds
import supabase_db as sdb

API_VERSION = "2026-10"

_LBL = {"missing_seo_title": "SEO title", "missing_seo_desc": "meta description",
        "short_description": "description", "missing_alt": "image alt text"}


def _gql(query: str, variables: dict | None = None) -> dict:
    store = (ds.get_secret("SHOPIFY_STORE") or ds.get_secret("SHOPIFY_STORE_DOMAIN")
             or ds.SHOPIFY_DOMAIN_DEFAULT)
    token = ds.shopify_products_token()
    r = requests.post(
        f"https://{store}/admin/api/{API_VERSION}/graphql.json",
        json={"query": query, "variables": variables or {}},
        headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
        timeout=40,
    )
    r.raise_for_status()
    body = r.json()
    if body.get("errors"):
        raise RuntimeError(str(body["errors"])[:300])
    return body["data"]


def _gid(pid) -> str:
    return pid if str(pid).startswith("gid://") else f"gid://shopify/Product/{pid}"


def _fetch(pid: str) -> dict:
    q = "query($id: ID!) { product(id: $id) { id title seo { title description } descriptionHtml } }"
    return _gql(q, {"id": _gid(pid)})["product"]


def _product_update(product_input: dict):
    q = ("mutation($p: ProductUpdateInput!) { productUpdate(product: $p) "
         "{ product { id } userErrors { field message } } }")
    errs = ((_gql(q, {"p": product_input}).get("productUpdate") or {}).get("userErrors")) or []
    if errs:
        raise RuntimeError(f"productUpdate: {errs}")


def _file_update(files: list):
    q = ("mutation($f: [FileUpdateInput!]!) { fileUpdate(files: $f) "
         "{ files { id } userErrors { field message } } }")
    errs = ((_gql(q, {"f": files}).get("fileUpdate") or {}).get("userErrors")) or []
    if errs:
        raise RuntimeError(f"fileUpdate: {errs}")


def apply(items: list) -> dict:
    """items: [{key:'product:<id>:<check_type>', draft:{...}}]. Groups by product → one productUpdate
    (SEO/description) + one fileUpdate (alt). Logs before/after, marks each applied task 'fixed'.
    Returns {key: {ok:True} | {ok:False, error}}."""
    by_product: dict = {}
    for it in (items or []):
        key = (it or {}).get("key")
        draft = (it or {}).get("draft") or {}
        parts = str(key).split(":")
        if len(parts) != 3 or parts[0] != "product":
            continue
        pid, ct = parts[1], parts[2]
        g = by_product.setdefault(pid, {"items": [], "seo": {}, "desc": None,
                                        "alt_ids": [], "alt_text": None, "drafts": {}})
        g["items"].append((key, ct))
        g["drafts"][ct] = draft
        if ct == "missing_seo_title" and draft.get("seo_title"):
            g["seo"]["title"] = str(draft["seo_title"])[:70]
        if ct == "missing_seo_desc" and draft.get("seo_description"):
            g["seo"]["description"] = str(draft["seo_description"])[:320]
        if ct == "short_description" and draft.get("description_html"):
            g["desc"] = str(draft["description_html"])
        if ct == "missing_alt" and draft.get("alt"):
            g["alt_text"] = str(draft["alt"])
            g["alt_ids"] = [i for i in (draft.get("image_ids") or []) if i]

    results: dict = {}
    for pid, g in by_product.items():
        before: dict = {}
        types = [c for _, c in g["items"]]
        title = pid
        try:
            before = _fetch(pid) or {}                 # capture BEFORE (for undo)
            title = before.get("title") or pid
            pinput = {"id": _gid(pid)}
            if g["seo"]:
                pinput["seo"] = g["seo"]
            if g["desc"]:
                pinput["descriptionHtml"] = g["desc"]
            if len(pinput) > 1:
                _product_update(pinput)
            if g["alt_ids"] and g["alt_text"]:
                _file_update([{"id": m, "alt": g["alt_text"]} for m in g["alt_ids"]])
            # LOG the actual change (success) — readable summary (t) + before state (for undo).
            # Keep the log small: only store the description when we changed it (it's thin by
            # definition), and the image ids only when we set alt — enough to fully reverse.
            before_log = {"seo": before.get("seo")}
            if "short_description" in types:
                before_log["descriptionHtml"] = (before.get("descriptionHtml") or "")[:2500]
            if g["alt_text"] and g["alt_ids"]:
                before_log["alt_image_ids"] = g["alt_ids"]
            detail = {"t": f"{title}: updated {', '.join(_LBL.get(c, c) for c in types)}",
                      "status": "applied", "applied": types, "before": before_log}
            sdb.audit("Claude (Site Health)", "product_fix", json.dumps(detail)[:3500], str(pid))
            for key, _ct in g["items"]:
                sdb.site_task_set_status(key, "fixed")
                results[key] = {"ok": True}
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if "write_products" in msg or "Access denied" in msg:
                msg = ("Shopify hasn't granted this app permission to edit products "
                       "(needs the 'write_products' scope). Add it to the app in your Shopify "
                       "admin and reinstall, then try again. Check /diag → shopify.")
            else:
                msg = msg[:200]
            # LOG the failure too
            detail = {"t": f"{title}: FAILED — {msg[:160]}", "status": "failed",
                      "attempted": types, "error": msg}
            try:
                sdb.audit("Claude (Site Health)", "product_fix_failed", json.dumps(detail)[:1500], str(pid))
            except Exception:  # noqa: BLE001
                pass
            for key, _ct in g["items"]:
                results[key] = {"ok": False, "error": msg}
    return results


def undo(ref, before: dict, applied: list) -> dict:
    """Reverse an applied fix by writing the logged BEFORE-state back to Shopify.
    ref = product id; before = {seo, descriptionHtml?, alt_image_ids?} from the change log;
    applied = the check_types that were applied. Fields that were empty before are cleared (so the
    page falls back to the product name). Reopens the affected tasks and logs the reversal."""
    before = before or {}
    applied = applied or []
    pid = ref
    pinput = {"id": _gid(pid)}
    bseo = before.get("seo") or {}
    seo = {}
    if "missing_seo_title" in applied:
        seo["title"] = bseo.get("title") or ""
    if "missing_seo_desc" in applied:
        seo["description"] = bseo.get("description") or ""
    if seo:
        pinput["seo"] = seo
    if "short_description" in applied and "descriptionHtml" in before:
        pinput["descriptionHtml"] = before.get("descriptionHtml") or ""
    try:
        if len(pinput) > 1:
            _product_update(pinput)
        ids = before.get("alt_image_ids") or []
        if "missing_alt" in applied and ids:
            _file_update([{"id": m, "alt": ""} for m in ids])
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        if "write_products" in msg or "Access denied" in msg:
            msg = ("Shopify hasn't granted this app permission to edit products "
                   "(needs the 'write_products' scope).")
        return {"ok": False, "error": msg[:200]}
    try:
        sdb.audit("Claude (Site Health)", "product_fix_undo",
                  json.dumps({"t": f"Reverted {', '.join(_LBL.get(c, c) for c in applied)}",
                              "status": "undone", "reverted": applied})[:1500], str(pid))
    except Exception:  # noqa: BLE001
        pass
    for ct in applied:
        try:
            sdb.site_task_set_status(f"product:{pid}:{ct}", "open")
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True}
