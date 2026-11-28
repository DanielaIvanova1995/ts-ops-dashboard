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


def _text_prompt(product: dict, need: list) -> str:
    title = product.get("title") or ""
    vendor = product.get("vendor") or ""
    ptype = product.get("productType") or ""
    cur = sh._plain(product.get("descriptionHtml"))[:600]
    want = []
    if "missing_seo_title" in need:
        want.append('"seo_title": a 55-60 character SEO page title (include the product + a key term; no quotes)')
    if "missing_seo_desc" in need:
        want.append('"seo_description": a 150-160 character meta description (benefit + what it is; no quotes)')
    if "short_description" in need:
        want.append('"description_html": 2-3 short HTML <p> paragraphs describing the product (features/uses), no headings, no made-up specs')
    return (
        "You write product copy for Trade Superstore Online, a UK building-supplies retailer. "
        "Using ONLY the facts below, write accurate, on-brand copy. Do NOT invent sizes, materials, "
        "specifications, certifications or claims that aren't given.\n\n"
        f"Product title: {title}\n"
        f"Brand/vendor: {vendor}\n"
        f"Type: {ptype}\n"
        f"Existing description (may be empty): {cur}\n\n"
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
        txt = _claude(_text_prompt(product, need))
        m = re.search(r"\{.*\}", txt, re.S)
        data = json.loads(m.group(0)) if m else {}
        seo = product.get("seo") or {}
        if "missing_seo_title" in need and data.get("seo_title"):
            out["missing_seo_title"] = {"seo_title": str(data["seo_title"]).strip()[:70],
                                        "before": seo.get("title") or "(none)",
                                        "after": str(data["seo_title"]).strip()[:70]}
        if "missing_seo_desc" in need and data.get("seo_description"):
            out["missing_seo_desc"] = {"seo_description": str(data["seo_description"]).strip()[:320],
                                       "before": seo.get("description") or "(none)",
                                       "after": str(data["seo_description"]).strip()[:320]}
        if "short_description" in need and data.get("description_html"):
            out["short_description"] = {"description_html": str(data["description_html"]).strip(),
                                        "before": (sh._plain(product.get("descriptionHtml"))[:160] or "(empty)"),
                                        "after": sh._plain(str(data["description_html"]))[:220]}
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
