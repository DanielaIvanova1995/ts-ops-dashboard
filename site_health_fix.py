"""Site Health — fixing flow (Phase 1b): DRAFT fixes for the "Claude can fix" product tasks.

Covers the safe product-data fixes only: image ALT text (rule-based = the product title), and the
SEO title / SEO meta description / product description (drafted by Claude, cheap Haiku model). This
module ONLY DRAFTS — it never writes to Shopify. Applying a draft (with Daniela's batch approval) is a
separate, logged step (site_health_apply + /site/fix/apply).

Grounding rule: Claude writes from the product's OWN title/vendor/type/description — it must not invent
specs, sizes or claims. Keep it factual and on-brand (UK building-supplies retailer).
"""
from __future__ import annotations

import json
import re

import requests

import data_sources as ds
import site_health as sh

FIX_MODEL = "claude-haiku-4-5"   # cheap; drafting short copy, no suffix (API 400s on dated ids)

CLAUDE_FIXABLE = {"missing_alt", "missing_seo_title", "missing_seo_desc", "short_description"}


def fetch_product(pid) -> dict:
    """Fresh product data for drafting (by legacyResourceId or gid)."""
    gid = pid if str(pid).startswith("gid://") else f"gid://shopify/Product/{pid}"
    q = ("query($id: ID!) { product(id: $id) { id legacyResourceId title vendor productType "
         "descriptionHtml seo { title description } "
         "media(first: 25) { nodes { ... on MediaImage { id alt } } } } }")
    return sh._gql(q, {"id": gid})["product"]


def _claude(prompt: str, max_tokens: int = 700) -> str:
    key = ds.get_secret("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("No ANTHROPIC_API_KEY configured")
    body = {"model": FIX_MODEL, "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}]}
    r = requests.post(ds.ANTHROPIC_API,
                      headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                               "content-type": "application/json"},
                      json=body, timeout=90)
    r.raise_for_status()
    j = r.json()
    try:
        ds._track_usage(FIX_MODEL, "site_health_fix", j)
    except Exception:  # noqa: BLE001
        pass
    return "".join(b.get("text", "") for b in j.get("content", []) if b.get("type") == "text")


STORE_SUFFIX = " | Trade Superstore"


def _with_store_suffix(t: str, limit: int = 70) -> str:
    """Append ' | Trade Superstore' to an SEO title when it fits, cleanly (never truncated mid-suffix).
    The product's brand/range is already in the title text, so this just adds the store name after it."""
    core = (t or "").strip()[:limit]
    if "trade superstore" in core.lower():
        return core  # model already included it
    if len(core) + len(STORE_SUFFIX) <= limit:
        return core + STORE_SUFFIX
    room = limit - len(STORE_SUFFIX)
    if room >= 25:
        return core[:room].rstrip(" |-–—:") + STORE_SUFFIX
    return core  # too tight for a clean suffix — leave the product title as-is


def _strip_supplier(text: str, vendor: str, title: str) -> str:
    """Remove the supplier/merchant name from customer-facing copy. A name is kept ONLY when it
    already appears in the product title (i.e. it's being used as the product's brand/range, e.g.
    'Velux'). Otherwise it's a supplier (e.g. 'Eurocell', 'GAP', 'Travis Perkins') and is stripped —
    the real brand stays because it lives in the title."""
    if not text or not vendor:
        return text
    if vendor.strip().lower() in (title or "").lower():
        return text  # legitimately part of the product name → it's the brand, keep it
    v = re.escape(vendor.strip())
    t = re.sub(r"\s*[|\-–—:]\s*" + v + r"\s*$", "", text, flags=re.I)          # trailing "| Eurocell"
    t = re.sub(r"\s*\b(?:by|from)\s+" + v + r"\b", "", t, flags=re.I)            # "by Eurocell"
    t = re.sub(r"\b" + v + r"\b", "", t, flags=re.I)                             # any stray mention
    t = re.sub(r"\s{2,}", " ", t)
    return t.strip(" |-–—:")


def _text_prompt(product: dict, need: list) -> str:
    title = product.get("title") or ""
    vendor = product.get("vendor") or ""
    ptype = product.get("productType") or ""
    cur = sh._plain(product.get("descriptionHtml"))[:600]
    want = []
    if "missing_seo_title" in need:
        want.append('"seo_title": ~45-55 characters. Start from the product brand/range + product name '
                    '(the brand is in the product title above) and add ONE key term or the category. '
                    'Do NOT add the store name — that is appended automatically. No quotes.')
    if "missing_seo_desc" in need:
        want.append('"seo_description": a 150-160 character meta description (benefit + what it is; no quotes)')
    if "short_description" in need:
        want.append('"description_html": 2-3 short HTML <p> paragraphs describing the product (features/uses), no headings, no made-up specs')
    if vendor:
        vrule = (f'"{vendor}" is our supplier/merchant, NOT the product brand. Do NOT put "{vendor}" '
                 "in any copy unless that exact word already appears in the product title above. Use "
                 "the brand or range name from the product title itself (e.g. the gutter/door range), "
                 "never the supplier.")
    else:
        vrule = ("Do NOT add any merchant, supplier or distributor name. Use only the brand or range "
                 "name that appears in the product title itself.")
    return (
        "You write product copy for Trade Superstore Online, a UK building-supplies retailer. "
        "Using ONLY the facts below, write accurate, on-brand copy. Do NOT invent sizes, materials, "
        "specifications, certifications or claims that aren't given.\n\n"
        f"Product title: {title}\n"
        f"Type: {ptype}\n"
        f"Existing description (may be empty): {cur}\n\n"
        f"Brand rule: {vrule}\n\n"
        "Reply with ONLY a JSON object containing exactly these keys:\n{ "
        + ", ".join(want) + " }"
    )


def draft_for_product(product: dict, check_types: list) -> dict:
    """Draft fixes for one product → {check_type: {draft fields + 'before'}}. Read-only."""
    out = {}
    title = product.get("title") or ""
    media = [m for m in ((product.get("media") or {}).get("nodes") or []) if m]

    if "missing_alt" in check_types:
        no_alt = [m for m in media if not (m.get("alt") or "").strip()]
        out["missing_alt"] = {"alt": title, "image_ids": [m["id"] for m in no_alt],
                              "before": f"{len(no_alt)} image(s) with no alt",
                              "after": f'Set alt = "{title}" on {len(no_alt)} image(s)'}

    need = [c for c in check_types if c in ("missing_seo_title", "missing_seo_desc", "short_description")]
    if need:
        vendor = product.get("vendor") or ""
        txt = _claude(_text_prompt(product, need))
        m = re.search(r"\{.*\}", txt, re.S)
        data = json.loads(m.group(0)) if m else {}
        seo = product.get("seo") or {}
        if "missing_seo_title" in need and data.get("seo_title"):
            val = _with_store_suffix(_strip_supplier(str(data["seo_title"]).strip(), vendor, title))
            out["missing_seo_title"] = {"seo_title": val,
                                        "before": seo.get("title") or "(none)", "after": val}
        if "missing_seo_desc" in need and data.get("seo_description"):
            val = _strip_supplier(str(data["seo_description"]).strip(), vendor, title)[:320]
            out["missing_seo_desc"] = {"seo_description": val,
                                       "before": seo.get("description") or "(none)", "after": val}
        if "short_description" in need and data.get("description_html"):
            val = _strip_supplier(str(data["description_html"]).strip(), vendor, title)
            out["short_description"] = {"description_html": val,
                                        "before": (sh._plain(product.get("descriptionHtml"))[:160] or "(empty)"),
                                        "after": sh._plain(val)[:220]}
    return out


def prepare(keys: list) -> dict:
    """Draft fixes for a batch of task keys (each 'product:<id>:<check_type>'). Groups by product so
    the text ones share a single Claude call. Returns {key: draft|{'error':...}}. Read-only."""
    by_product = {}
    for key in (keys or []):
        parts = str(key).split(":")
        if len(parts) != 3 or parts[0] != "product" or parts[2] not in CLAUDE_FIXABLE:
            continue
        by_product.setdefault(parts[1], []).append((key, parts[2]))
    out = {}
    for pid, items in by_product.items():
        try:
            product = fetch_product(pid)
            drafts = draft_for_product(product, [c for _, c in items])
            for key, ct in items:
                out[key] = drafts.get(ct) or {"error": "nothing to draft"}
        except Exception as e:  # noqa: BLE001
            for key, _ct in items:
                out[key] = {"error": str(e)[:200]}
    return out
