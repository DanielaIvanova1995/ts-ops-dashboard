"""Site Health — Phase 2: live ORDER checks for the Shopify store.

Catches orders sold BELOW COST or under the target margin AFTER discounts — the thing the product-level
checks (Phase 1) can't see, because a discount code is applied at the order, not on the product. Net
revenue uses `currentSubtotalPriceSet` (line items minus discounts and returns, ex-VAT, excludes
shipping), and cost uses the same Airtable-derived `pricing_lookup.json` cheapest cost as Phase 1.

DORMANT BY DEFAULT: nothing runs on a schedule on its own — a caller (on-demand scan, or the scheduler
once Daniela switches it on) invokes scan_orders(). Read-only: this never changes an order or the store.

Conservative by design: it only flags when it HAS cost data for the order's lines (unknown costs make
the margin look better, never worse), so there are no false "below cost" alarms from missing prices.
Findings are 'human' tasks — the fix is to review the pricing / discount, not an automated write.
"""
from __future__ import annotations

import datetime as _dt

import site_health as sh

# tunables (caller can override via the site_health config)
DEFAULTS = {
    "order_days": 30,        # how far back to look
    "margin_min": 15.0,      # target goods margin % (ex VAT); below → low-margin task
}

META = {
    "order_below_cost": ("high", "human"),
    "order_low_margin": ("medium", "human"),
}
_TITLES = {
    "order_below_cost": "Order sold below cost",
    "order_low_margin": "Order below target margin",
}

_ORDER_FIELDS = """
  id legacyResourceId name createdAt displayFinancialStatus
  currentSubtotalPriceSet { shopMoney { amount } }
  totalDiscountsSet { shopMoney { amount } }
  lineItems(first: 100) { nodes {
    sku title quantity currentQuantity
    originalUnitPriceSet { shopMoney { amount } }
    discountedUnitPriceSet { shopMoney { amount } }
  } }
"""


def _money(node) -> float | None:
    try:
        return float(((node or {}).get("shopMoney") or {}).get("amount"))
    except (TypeError, ValueError):
        return None


def _order_admin_url(o: dict) -> str:
    return f"https://{sh._store()}/admin/orders/{o.get('legacyResourceId')}"


def _cost_for(sku, costs: dict):
    """Cost for a SKU, tolerant of the Shopify 'TSO' prefix vs the Airtable feed's bare supplier SKU
    (tries the SKU as-is, with the TSO prefix stripped, and with it added)."""
    n = sh._norm(sku)
    if not n:
        return None
    if n in costs:
        return costs[n]
    if n.startswith("tso") and n[3:] in costs:
        return costs[n[3:]]
    if ("tso" + n) in costs:
        return costs["tso" + n]
    return None


def fetch_orders(days: int, limit: int | None = None):
    """Yield paid orders created in the last `days` days (newest first). `limit` caps how many."""
    since = (_dt.datetime.utcnow() - _dt.timedelta(days=max(1, int(days)))).strftime("%Y-%m-%d")
    sq = f"created_at:>={since} AND financial_status:paid"
    q = ("query($cursor: String, $q: String) { orders(first: 50, after: $cursor, query: $q, "
         "sortKey: CREATED_AT, reverse: true) { pageInfo { hasNextPage endCursor } nodes {"
         + _ORDER_FIELDS + "} } }")
    cursor = None
    n = 0
    while True:
        data = sh._gql(q, {"cursor": cursor, "q": sq})
        conn = data["orders"]
        for o in conn["nodes"]:
            yield o
            n += 1
            if limit and n >= limit:
                return
        if not conn["pageInfo"]["hasNextPage"]:
            return
        cursor = conn["pageInfo"]["endCursor"]


def check_order(o: dict, cfg: dict | None = None, costs: dict | None = None) -> list[dict]:
    """Findings for one order. Net = currentSubtotalPriceSet (after discounts + returns, ex-VAT);
    cost = sum of cheapest cost x currentQuantity over lines we have a cost for. Returns [] when we
    can't price any line (nothing to judge) or the order nets nothing (fully refunded)."""
    cfg = {**DEFAULTS, **(cfg or {})}
    costs = sh._cost_map() if costs is None else costs
    net = _money(o.get("currentSubtotalPriceSet"))
    if net is None or net <= 0:
        return []

    total_cost = 0.0
    priced_lines = 0
    loss_skus = []
    for li in ((o.get("lineItems") or {}).get("nodes") or []):
        qty = li.get("currentQuantity")
        qty = qty if isinstance(qty, int) else (li.get("quantity") or 0)
        if not qty:                                   # removed via order edit → not charged
            continue
        cost = _cost_for(li.get("sku"), costs)
        if cost is None:
            continue
        priced_lines += 1
        total_cost += cost * qty
        unit = _money(li.get("discountedUnitPriceSet"))
        if unit is None:
            unit = _money(li.get("originalUnitPriceSet"))
        if unit is not None and unit < cost:          # this line is a loss even before order discount
            loss_skus.append(f"{li.get('sku')} (£{unit:,.2f} vs cost £{cost:,.2f})")

    if priced_lines == 0 or total_cost <= 0:
        return []                                      # no cost data → nothing to judge

    margin = (net - total_cost) / net * 100.0
    disc = _money(o.get("totalDiscountsSet")) or 0.0
    disc_note = f" Discount applied: £{disc:,.2f}." if disc > 0 else ""
    skus_note = (" Loss lines: " + "; ".join(loss_skus[:4])) if loss_skus else ""

    def finding(ct, detail, fix):
        sev, fixable = META[ct]
        return {"check_type": ct, "severity": sev, "fixable": fixable,
                "title": _TITLES[ct], "detail": detail, "fix": fix}

    if net < total_cost:
        return [finding("order_below_cost",
                        f"Net £{net:,.2f} is BELOW cost £{total_cost:,.2f} (margin {margin:.1f}%)."
                        + disc_note + skus_note,
                        "Review — sold at a loss. Check the product price and any discount used.")]
    if margin < cfg["margin_min"]:
        return [finding("order_low_margin",
                        f"Margin {margin:.1f}% (net £{net:,.2f} vs cost £{total_cost:,.2f}) — below the "
                        f"{cfg['margin_min']:.0f}% target." + disc_note + skus_note,
                        "Review the product price / discount for this order.")]
    return []


def scan_orders(days: int | None = None, limit: int | None = None, cfg: dict | None = None):
    """Scan recent paid orders; yield {entity_id,title,url,findings} for each order with a finding.
    Caller turns findings into tasks (kind='order')."""
    cfg = {**DEFAULTS, **(cfg or {})}
    costs = sh._cost_map()
    for o in fetch_orders(days=cfg["order_days"], limit=limit):
        findings = check_order(o, cfg=cfg, costs=costs)
        if findings:
            yield {
                "entity_id": str(o.get("legacyResourceId") or o.get("id")),
                "entity_title": o.get("name") or o.get("legacyResourceId"),
                "entity_url": _order_admin_url(o),
                "findings": findings,
            }
