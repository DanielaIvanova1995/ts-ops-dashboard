"""Site Health — Phase 1: live PRODUCT checks for the Shopify store.

Part of the "Site Health" TradeHub feature (24/7 website monitoring → tasks). This module is the
CHECK ENGINE only: it fetches products from the Shopify Admin API and runs plain-code RULE checks
(no Claude needed in Phase 1), returning findings. Turning findings into deduped, auto-closing tasks
is done via supabase_db.site_task_* ; the API endpoints + webhook + the hub's Site Health tab wire
it together.

DORMANT BY DEFAULT: nothing here runs on a schedule or a webhook on its own — a caller (an on-demand
scan or, later, the webhook/scheduler once Daniela switches it on in the new year) invokes scan().

Cost rule: every check here is a cheap Python rule. Claude is only used in later phases where judgment
is needed (homepage season/expiry, ad copy, theme narrative).

Config (overridable via supabase app_config 'site_health' or env): MIN_IMAGES, MIN_DESC_CHARS,
MARGIN_MIN (target margin, Daniela 2026-11-28 = 15% ex-VAT; below → task, negative/sell<cost → high).
"""
from __future__ import annotations

import json
import os
import re
from html import unescape
from pathlib import Path

import requests

import data_sources as ds

API_VERSION = "2024-10"

# ---- tunable thresholds (defaults; a caller can pass overrides) -----------------------------
DEFAULTS = {
    "min_images": 2,        # fewer than this → flag
    "min_desc_chars": 60,   # plain-text description shorter than this → flag
    "margin_min": 15.0,     # target margin % (ex VAT); below → low-margin task
}


def _store() -> str:
    return (ds.get_secret("SHOPIFY_STORE") or ds.get_secret("SHOPIFY_STORE_DOMAIN")
            or ds.SHOPIFY_DOMAIN_DEFAULT)


def _gql(query: str, variables: dict | None = None) -> dict:
    """One Shopify Admin GraphQL call (products read scope). Raises on transport/throttle error."""
    store = _store()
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
        raise RuntimeError(f"Shopify GraphQL error: {body['errors']}")
    return body["data"]


_PRODUCT_FIELDS = """
  id legacyResourceId title handle status
  descriptionHtml
  seo { title description }
  featuredMedia { id }
  media(first: 25) { nodes { ... on MediaImage { id alt } } }
  collections(first: 1) { nodes { id } }
  variants(first: 100) { nodes { id sku price } }
"""


def fetch_products(limit: int | None = None, status: str = "ACTIVE"):
    """Yield product dicts from the Admin API (paginated). status filters the Shopify query
    (ACTIVE by default — draft products are often intentionally incomplete)."""
    q = ("query($cursor: String, $q: String) { products(first: 50, after: $cursor, query: $q) {"
         "pageInfo { hasNextPage endCursor } nodes {" + _PRODUCT_FIELDS + "} } }")
    cursor = None
    n = 0
    sq = f"status:{status.lower()}" if status else None
    while True:
        data = _gql(q, {"cursor": cursor, "q": sq})
        conn = data["products"]
        for p in conn["nodes"]:
            yield p
            n += 1
            if limit and n >= limit:
                return
        if not conn["pageInfo"]["hasNextPage"]:
            return
        cursor = conn["pageInfo"]["endCursor"]


_COST_MAP = None
_COST_MTIME = None


def _cost_map() -> dict:
    """{norm_sku: cheapest ex-VAT cost} from pricing_lookup.json (the Airtable-derived feed).
    Re-reads when the file changes."""
    global _COST_MAP, _COST_MTIME
    p = Path(__file__).with_name("pricing_lookup.json")
    try:
        m = p.stat().st_mtime
    except Exception:  # noqa: BLE001
        return _COST_MAP or {}
    if _COST_MAP is None or m != _COST_MTIME:
        out = {}
        try:
            d = json.loads(p.read_text("utf-8"))
            for it in d.get("items", []):
                c = it.get("cheapest_cost")
                if isinstance(c, (int, float)) and c > 0:
                    out[_norm(it.get("sku"))] = float(c)
        except Exception:  # noqa: BLE001
            out = {}
        _COST_MAP, _COST_MTIME = out, m
    return _COST_MAP


def _norm(s) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _plain(html: str) -> str:
    return unescape(re.sub(r"<[^>]+>", " ", html or "")).strip()


def _admin_url(p: dict) -> str:
    return f"https://{_store()}/admin/products/{p.get('legacyResourceId')}"


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


# check_type -> (severity, fixable) metadata for the task
META = {
    "no_featured_image": ("medium", "human"),
    "few_images":        ("low",    "human"),
    "missing_alt":       ("low",    "claude"),
    "short_description": ("low",    "claude"),
    "missing_seo_title": ("low",    "claude"),
    "missing_seo_desc":  ("low",    "claude"),
    "no_collection":     ("medium", "human"),
    "zero_price":        ("high",   "human"),
    "sell_below_cost":   ("high",   "human"),
    "low_margin":        ("medium", "human"),
}


def check_product(p: dict, cfg: dict | None = None, costs: dict | None = None) -> list[dict]:
    """Run all Phase-1 rule checks on one product dict (shape from fetch_products). Returns a list of
    findings: {check_type, severity, title, detail, fix, fixable}."""
    cfg = {**DEFAULTS, **(cfg or {})}
    costs = _cost_map() if costs is None else costs
    out = []

    def add(check_type, detail, fix):
        sev, fixable = META[check_type]
        out.append({"check_type": check_type, "severity": sev, "fixable": fixable,
                    "title": _TITLES[check_type], "detail": detail, "fix": fix})

    media = [m for m in ((p.get("media") or {}).get("nodes") or []) if m]
    # images
    if not (p.get("featuredMedia") or {}).get("id"):
        add("no_featured_image", "No featured image set.", "Add a main product image.")
    elif len(media) < cfg["min_images"]:
        add("few_images", f"Only {len(media)} image(s).",
            f"Add more product images (aim for {cfg['min_images']}+).")
    # alt text
    no_alt = [m for m in media if not (m.get("alt") or "").strip()]
    if media and no_alt:
        add("missing_alt", f"{len(no_alt)} of {len(media)} image(s) have no alt text.",
            "Add descriptive alt text to each image (helps SEO + accessibility).")
    # description
    plain = _plain(p.get("descriptionHtml"))
    if len(plain) < cfg["min_desc_chars"]:
        add("short_description", f"Description is {len(plain)} chars (min {cfg['min_desc_chars']}).",
            "Write a fuller product description (features, specs, benefits).")
    # SEO
    seo = p.get("seo") or {}
    if not (seo.get("title") or "").strip():
        add("missing_seo_title", "No custom SEO title — the page currently uses the product name.",
            "Add a keyword-rich SEO title (brand + product + key term).")
    if not (seo.get("description") or "").strip():
        add("missing_seo_desc", "No SEO meta description set.",
            "Add an SEO meta description (~140-160 chars).")
    # collections
    if not ((p.get("collections") or {}).get("nodes")):
        add("no_collection", "Not in any collection.",
            "Add the product to its relevant collection(s) so it's findable.")
    # price / margin
    variants = (p.get("variants") or {}).get("nodes") or []
    worst_margin = None
    zero = False
    below = None
    for v in variants:
        price = _f(v.get("price"))
        if price is None or price <= 0:
            zero = True
            continue
        cost = costs.get(_norm(v.get("sku")))
        if cost is None:
            continue
        if price < cost:
            below = (v.get("sku"), price, cost)
            continue
        margin = (price - cost) / price * 100.0
        if worst_margin is None or margin < worst_margin[0]:
            worst_margin = (margin, v.get("sku"), price, cost)
    if zero:
        add("zero_price", "A variant has a £0 or missing price.", "Set a correct sell price.")
    if below:
        sku, price, cost = below
        add("sell_below_cost", f"SKU {sku}: sell £{price:,.2f} is BELOW cost £{cost:,.2f}.",
            "Reprice above cost — currently a loss on every sale.")
    elif worst_margin and worst_margin[0] < cfg["margin_min"]:
        margin, sku, price, cost = worst_margin
        add("low_margin", f"SKU {sku}: margin {margin:.1f}% (sell £{price:,.2f} vs cost £{cost:,.2f}) "
            f"— below the {cfg['margin_min']:.0f}% target.",
            "Review the sell price (or the cost) to reach target margin.")
    return out


_TITLES = {
    "no_featured_image": "Missing main image",
    "few_images": "Too few images",
    "missing_alt": "Images missing alt text",
    "short_description": "Thin / missing description",
    "missing_seo_title": "SEO title not optimised",
    "missing_seo_desc": "Missing SEO description",
    "no_collection": "Not in any collection",
    "zero_price": "£0 / missing price",
    "sell_below_cost": "Selling below cost",
    "low_margin": "Low margin",
}


def scan(limit: int | None = None, cfg: dict | None = None, status: str = "ACTIVE"):
    """Scan products and yield (product, findings) for every product that has at least one finding.
    `limit` caps how many products are fetched (None = all). Caller turns findings into tasks."""
    costs = _cost_map()
    for p in fetch_products(limit=limit, status=status):
        findings = check_product(p, cfg=cfg, costs=costs)
        if findings:
            yield {
                "entity_id": str(p.get("legacyResourceId") or p.get("id")),
                "entity_title": p.get("title"),
                "entity_url": _admin_url(p),
                "handle": p.get("handle"),
                "findings": findings,
            }
