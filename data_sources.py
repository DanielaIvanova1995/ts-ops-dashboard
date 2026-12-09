"""
Live data — pulls current KPI numbers from the Monday.com "Daily KPI Tracker"
board (id 18416416116) and overlays them onto the policy in kpis.json.

How it works
------------
kpis.json holds each KPI's *policy* (display category, thresholds, mood flag,
owners, action text) plus a `monday_item_id`. This module fetches the live
`Count` and `Oldest age (days)` columns for those items and returns the merged
list. If no Monday token is configured, the caller falls back to the saved
numbers in kpis.json so the dashboard still works offline.

Setup (once)
------------
1. In Monday: avatar → Developers → My Access Tokens → copy your personal token.
2. On Streamlit Cloud: app → Settings → Secrets, add:
       MONDAY_API_TOKEN = "your_token_here"
   Locally you can instead set an environment variable of the same name, or
   create  .streamlit/secrets.toml  with that line (already in .gitignore).
"""

from __future__ import annotations

import os

import requests

MONDAY_API = "https://api.monday.com/v2"
KPI_BOARD_ID = 18416416116

# Column ids on the Daily KPI Tracker board (from get_board_info)
COL_COUNT = "numeric_mm40pm9s"      # Count
COL_AGE = "numeric_mm40r6d2"        # Oldest age (days)


def _secrets_file_exists() -> bool:
    """True if a Streamlit secrets.toml is present in a standard location.
    Checked first so we never trigger Streamlit's noisy 'No secrets found'
    error just by probing st.secrets when the app runs without one."""
    from pathlib import Path

    candidates = [
        Path.cwd() / ".streamlit" / "secrets.toml",
        Path(__file__).parent / ".streamlit" / "secrets.toml",
        Path.home() / ".streamlit" / "secrets.toml",
    ]
    return any(p.exists() for p in candidates)


def get_secret(name: str) -> str | None:
    """Read a secret from the environment first, then Streamlit secrets (only if
    a secrets file exists, so we never trigger the 'No secrets found' error).
    Returns None if unset."""
    def _clean(v):
        # Tolerate a value pasted with surrounding quotes or a stray space/newline (a common slip
        # when copying from a TOML secrets file into a host's env-var box) — else it 401s.
        if v is None:
            return None
        v = str(v).strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
            v = v[1:-1].strip()
        return v or None
    env = os.environ.get(name)
    if env:
        c = _clean(env)
        if c:
            return c
    if _secrets_file_exists():
        try:
            import streamlit as st  # lazy so this module is testable standalone

            return _clean(st.secrets.get(name))
        except Exception:  # noqa: BLE001
            return None
    return None


def get_token() -> str | None:
    """Monday API token (MONDAY_API_TOKEN). None if unset."""
    return get_secret("MONDAY_API_TOKEN")


def _to_number(raw: str | None):
    if raw in (None, ""):
        return None
    try:
        return float(raw) if "." in str(raw) else int(raw)
    except (TypeError, ValueError):
        return None


def fetch_live_counts(board_id: int = KPI_BOARD_ID, token: str | None = None) -> dict:
    """Return {monday_item_id: {'count': int, 'age': int|None}} for the board.

    Raises requests.HTTPError / RuntimeError on failure so the caller can fall
    back to the saved snapshot.
    """
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")

    query = """
    query ($board: [ID!]) {
      boards (ids: $board) {
        items_page (limit: 100) {
          items {
            id
            column_values (ids: ["%s", "%s"]) { id text }
          }
        }
      }
    }
    """ % (COL_COUNT, COL_AGE)

    resp = requests.post(
        MONDAY_API,
        json={"query": query, "variables": {"board": [str(board_id)]}},
        headers={"Authorization": token, "API-Version": "2024-10"},
        timeout=20,
    )
    resp.raise_for_status()
    payload = resp.json()
    if "errors" in payload:
        raise RuntimeError(f"Monday API error: {payload['errors']}")

    boards = payload.get("data", {}).get("boards", [])
    if not boards:
        raise RuntimeError("Board not found or token lacks access")

    out: dict[int, dict] = {}
    for item in boards[0]["items_page"]["items"]:
        cols = {c["id"]: c["text"] for c in item["column_values"]}
        out[int(item["id"])] = {
            "count": _to_number(cols.get(COL_COUNT)),
            "age": _to_number(cols.get(COL_AGE)),
        }
    return out


def merge_live(kpis: list[dict], live: dict) -> list[dict]:
    """Overlay live count / age onto the policy list (matched by monday_item_id)."""
    for k in kpis:
        row = live.get(k.get("monday_item_id"))
        if not row:
            continue
        if row.get("count") is not None:
            k["count"] = int(row["count"])
        if row.get("age") is not None:
            k["oldest_age_days"] = int(row["age"])
    return kpis


# ---------------------------------------------------------------------------
# Shopify — active chargebacks (Shopify Payments disputes), read directly.
# Needs a Shopify Admin API token with the `read_shopify_payments_accounts`
# scope in Secrets as SHOPIFY_ADMIN_TOKEN. Store domain defaults below but can
# be overridden with SHOPIFY_STORE_DOMAIN.
# ---------------------------------------------------------------------------
SHOPIFY_DOMAIN_DEFAULT = "trade-superstore.myshopify.com"
SHOPIFY_API_VERSION = "2024-10"
# A chargeback is "active" while it still needs us to act / is being reviewed.
ACTIVE_DISPUTE_STATUSES = {"NEEDS_RESPONSE", "UNDER_REVIEW"}


def _age_days(iso_ts: str | None) -> int | None:
    if not iso_ts:
        return None
    from datetime import datetime, timezone

    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - dt).days
    except Exception:  # noqa: BLE001
        return None


def fetch_shopify_chargebacks(token: str | None = None, domain: str | None = None) -> dict:
    """Return {'count': int, 'age': int} for active Shopify Payments disputes.
    Raises on missing token / no payments account / API error so the caller can
    fall back to the Monday-mirrored number."""
    # Prefer a static admin token if provided, else reuse the store's existing client-credentials
    # app token (SHOPIFY_CLIENT_ID/SECRET) — so live Shopify data works from the credentials already
    # configured, no separate admin token needed. (Needs the app to hold the payments/disputes read
    # scope; without it Shopify 401s and the caller falls back to the Monday-mirrored figure.)
    token = token or get_secret("SHOPIFY_ADMIN_TOKEN")
    if not token:
        try:
            token = shopify_products_token()
        except Exception as _e:  # noqa: BLE001
            raise RuntimeError("No Shopify token configured") from _e
    domain = (domain or get_secret("SHOPIFY_STORE_DOMAIN") or get_secret("SHOPIFY_STORE")
              or SHOPIFY_DOMAIN_DEFAULT)

    url = f"https://{domain}/admin/api/{SHOPIFY_API_VERSION}/graphql.json"
    query = """
    query {
      shopifyPaymentsAccount {
        disputes(first: 100) {
          edges { node { status initiatedAt } }
        }
      }
    }
    """
    resp = requests.post(
        url,
        json={"query": query},
        headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
        timeout=20,
    )
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("errors"):
        raise RuntimeError(f"Shopify API error: {payload['errors']}")

    account = (payload.get("data") or {}).get("shopifyPaymentsAccount")
    if not account:
        raise RuntimeError("Shopify Payments not enabled or disputes not accessible")

    nodes = [e["node"] for e in account["disputes"]["edges"]]
    active = [n for n in nodes if n.get("status") in ACTIVE_DISPUTE_STATUSES]
    ages = [a for a in (_age_days(n.get("initiatedAt")) for n in active) if a is not None]
    return {"count": len(active), "age": max(ages) if ages else 0}


# ---------------------------------------------------------------------------
# Shopify live product price (read_products) — used by the Pricing module's
# product search to show the *current* sell price per SKU. Auth via the pricing
# app's client-credentials grant: SHOPIFY_STORE / SHOPIFY_CLIENT_ID /
# SHOPIFY_CLIENT_SECRET in Secrets.
# ---------------------------------------------------------------------------
_SHOP_TOK = {"token": None, "exp": 0.0}


def shopify_configured() -> bool:
    store = get_secret("SHOPIFY_STORE")
    has_static = bool(get_secret("SHOPIFY_ADMIN_TOKEN"))
    has_oauth = bool(get_secret("SHOPIFY_CLIENT_ID") and get_secret("SHOPIFY_CLIENT_SECRET"))
    return bool(store and (has_static or has_oauth))


def shopify_products_token(force_refresh: bool = False) -> str:
    import time as _time
    # Serve the cached token only while it's still valid. The client-credentials token Shopify
    # issues EXPIRES (expires_in, ~24h); the old code cached it forever, so once the process had
    # been up longer than the token's life EVERY Shopify call 401'd (what broke order routing /
    # Shopify reads a few days after a deploy). Now we track expiry and re-fetch automatically.
    now = _time.time()
    if not force_refresh and _SHOP_TOK["token"] and now < _SHOP_TOK.get("exp", 0):
        return _SHOP_TOK["token"]
    # Prefer a static Admin API token (e.g. the app's automation token) if provided —
    # it carries the app's granted scopes directly, sidestepping client-credentials.
    static = get_secret("SHOPIFY_ADMIN_TOKEN")
    if static:
        _SHOP_TOK["token"] = static
        _SHOP_TOK["exp"] = now + 365 * 24 * 3600   # static token never expires (only revocation fails it)
        return static
    store = get_secret("SHOPIFY_STORE")
    cid = get_secret("SHOPIFY_CLIENT_ID")
    csec = get_secret("SHOPIFY_CLIENT_SECRET")
    if not (store and cid and csec):
        raise RuntimeError("Shopify products auth not configured")
    r = requests.post(
        f"https://{store}/admin/oauth/access_token",
        data={"grant_type": "client_credentials", "client_id": cid, "client_secret": csec},
        timeout=20,
    )
    r.raise_for_status()
    body = r.json()
    tok = body.get("access_token")
    if not tok:
        raise RuntimeError("Shopify client-credentials returned no access_token")
    try:
        ttl = float(body.get("expires_in") or 0)
    except (TypeError, ValueError):
        ttl = 0.0
    # Refresh ~2 min before the real expiry; fall back to a safe 1h if no expires_in was returned.
    _SHOP_TOK["token"] = tok
    _SHOP_TOK["exp"] = now + (ttl - 120 if ttl > 240 else 3600)
    return tok


def shopify_token_scopes() -> dict:
    """Which app the CURRENT token belongs to + the scopes it actually carries — the
    definitive check of what the live app can do. Raises on auth failure."""
    store = get_secret("SHOPIFY_STORE")
    token = shopify_products_token()
    q = "{ currentAppInstallation { app { title } accessScopes { handle } } }"
    r = requests.post(
        f"https://{store}/admin/api/2024-10/graphql.json",
        json={"query": q},
        headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"}, timeout=20)
    r.raise_for_status()
    payload = r.json()
    if payload.get("errors"):
        raise RuntimeError(str(payload["errors"]))
    inst = (payload.get("data") or {}).get("currentAppInstallation") or {}
    return {"app": (inst.get("app") or {}).get("title"),
            "scopes": [s["handle"] for s in (inst.get("accessScopes") or [])]}


def shopify_variant_price(sku: str) -> dict | None:
    """Live current Shopify price for a SKU (tries the bare SKU and a leading
    'TSO' prefix). Returns {price, vendor, url} if sold, or None if not on
    Shopify. Raises RuntimeError if Shopify isn't configured / errors."""
    store = get_secret("SHOPIFY_STORE")
    token = shopify_products_token()
    forms = [sku, f"TSO{sku}"]
    qstr = " OR ".join(f"sku:{s}" for s in forms)
    query = ("query ($q: String!) { productVariants(first: 10, query: $q) "
             "{ edges { node { sku price product { vendor onlineStoreUrl } } } } }")
    r = requests.post(
        f"https://{store}/admin/api/2024-10/graphql.json",
        json={"query": query, "variables": {"q": qstr}},
        headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
        timeout=15,
    )
    r.raise_for_status()
    payload = r.json()
    if payload.get("errors"):
        raise RuntimeError(f"Shopify error: {payload['errors']}")
    edges = payload.get("data", {}).get("productVariants", {}).get("edges", [])
    nodes = {(e["node"].get("sku") or ""): e["node"] for e in edges}
    for want in forms:                      # prefer exact, then TSO-prefixed
        n = nodes.get(want)
        if n and n.get("price") is not None:
            prod = n.get("product") or {}
            return {"price": float(n["price"]), "vendor": prod.get("vendor"),
                    "url": prod.get("onlineStoreUrl")}
    return None


def shopify_variant_cost(sku: str) -> float | None:
    """Live Shopify **cost per item** (the InventoryItem unitCost — what WE pay) for a SKU, or None.
    Used as the PO cost for suppliers we hold no pricelist for but whose Shopify cost is trusted as
    correct (e.g. Vista, Daniela 2026-09-06). Tries the bare SKU and a leading 'TSO' prefix.
    Returns None (never raises) if not on Shopify, no cost is set, or the token lacks `read_inventory`
    — so pricing falls through gracefully to a packing slip. Reading unitCost needs the
    `read_inventory` scope on the Shopify app."""
    if not sku:
        return None
    try:
        store = get_secret("SHOPIFY_STORE")
        token = shopify_products_token()
        forms = [sku, f"TSO{sku}"]
        qstr = " OR ".join(f"sku:{s}" for s in forms)
        query = ("query ($q: String!) { productVariants(first: 10, query: $q) { edges { node { "
                 "sku inventoryItem { unitCost { amount } } } } } }")
        r = requests.post(
            f"https://{store}/admin/api/2024-10/graphql.json",
            json={"query": query, "variables": {"q": qstr}},
            headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
            timeout=15,
        )
        r.raise_for_status()
        payload = r.json()
        if payload.get("errors"):          # e.g. missing read_inventory scope → fall through
            return None
        edges = payload.get("data", {}).get("productVariants", {}).get("edges", [])
        nodes = {(e["node"].get("sku") or ""): e["node"] for e in edges}
        for want in forms:                 # prefer exact, then TSO-prefixed
            n = nodes.get(want)
            amt = (((n or {}).get("inventoryItem") or {}).get("unitCost") or {}).get("amount")
            if amt is not None:
                c = float(amt)
                return c if c > 0 else None
    except Exception:  # noqa: BLE001 — cost is best-effort; never break PO pricing
        return None
    return None


def fetch_order_discounts(order_ids, token: str | None = None) -> dict:
    """{shopify_order_id(str): {amount, codes}} — customer discounts applied on each
    Shopify order. Batched. Raises if Shopify orders aren't readable (caller falls back)."""
    store = get_secret("SHOPIFY_STORE")
    token = token or shopify_products_token()
    gids = [f"gid://shopify/Order/{str(i).strip()}" for i in order_ids if i]
    out = {}
    query = ("query ($ids: [ID!]!) { nodes(ids: $ids) { ... on Order { id "
             "totalDiscountsSet { shopMoney { amount } } discountCodes } } }")
    for k in range(0, len(gids), 50):
        r = requests.post(
            f"https://{store}/admin/api/2024-10/graphql.json",
            json={"query": query, "variables": {"ids": gids[k:k + 50]}},
            headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
            timeout=25,
        )
        r.raise_for_status()
        payload = r.json()
        if payload.get("errors"):
            raise RuntimeError(f"Shopify error: {payload['errors']}")
        for n in payload.get("data", {}).get("nodes", []) or []:
            if not n or not n.get("id"):
                continue
            money = (n.get("totalDiscountsSet") or {}).get("shopMoney") or {}
            out[n["id"].split("/")[-1]] = {"amount": float(money.get("amount") or 0),
                                           "codes": n.get("discountCodes") or []}
    return out


def fetch_order_shipping(order_id, token: str | None = None) -> dict:
    """Shopify order's delivery postcode + country + shipping charged — for zone-based delivery
    checks (Carron) and for crediting shipping revenue into the order margin (no-pricelist
    suppliers like Travis Perkins, whose invoice bundles delivery). Returns
    {postcode, country, shipping} where shipping is the ex-VAT delivery the customer paid
    (0.0 if none). Raises if the order can't be read (caller falls back)."""
    store = get_secret("SHOPIFY_STORE")
    token = token or shopify_products_token()
    gid = f"gid://shopify/Order/{str(order_id).strip()}"
    query = ("query ($id: ID!) { order(id: $id) { shippingAddress { zip countryCodeV2 "
             "country } totalShippingPriceSet { shopMoney { amount } } "
             "shippingLines(first: 5) { nodes { title } } } }")
    r = requests.post(
        f"https://{store}/admin/api/2024-10/graphql.json",
        json={"query": query, "variables": {"id": gid}},
        headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
        timeout=25,
    )
    r.raise_for_status()
    payload = r.json()
    if payload.get("errors"):
        raise RuntimeError(f"Shopify error: {payload['errors']}")
    order = ((payload.get("data") or {}).get("order") or {})
    sa = (order.get("shippingAddress") or {})
    try:
        ship = float((((order.get("totalShippingPriceSet") or {}).get("shopMoney") or {})
                      .get("amount")) or 0.0)
    except (TypeError, ValueError):
        ship = 0.0
    # Shipping METHOD the customer chose (e.g. "Express", "Next Day") — lets the invoice checker
    # expect LPD/Deanta next-day carriage when express was picked (Daniela 2026-11-11).
    method = "; ".join(n.get("title", "").strip()
                       for n in ((order.get("shippingLines") or {}).get("nodes") or [])
                       if n.get("title"))
    return {"postcode": sa.get("zip"), "country": sa.get("countryCodeV2") or sa.get("country"),
            "shipping": ship, "shipping_method": method}


def fetch_order_shipping_full(order_id, token: str | None = None) -> dict:
    """The order's full SHIPPING address from Shopify — the authoritative DELIVERY address (never
    the billing/customer address). Returns {name, company, address1, address2, city, province,
    zip, country, phone, lines:[...]}. Raises if the order can't be read (caller falls back)."""
    store = get_secret("SHOPIFY_STORE")
    token = token or shopify_products_token()
    gid = f"gid://shopify/Order/{str(order_id).strip()}"
    query = ("query ($id: ID!) { order(id: $id) { shippingAddress { name company address1 "
             "address2 city province zip country phone } "
             "shippingLines(first: 5) { nodes { title } } } }")
    r = requests.post(
        f"https://{store}/admin/api/2024-10/graphql.json",
        json={"query": query, "variables": {"id": gid}},
        headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
        timeout=25,
    )
    r.raise_for_status()
    payload = r.json()
    if payload.get("errors"):
        raise RuntimeError(f"Shopify error: {payload['errors']}")
    order = ((payload.get("data") or {}).get("order") or {})
    sa = (order.get("shippingAddress") or {})
    lines = [sa.get("name"), sa.get("company"), sa.get("address1"), sa.get("address2"),
             " ".join(x for x in [sa.get("city"), sa.get("province")] if x),
             sa.get("zip"), sa.get("country")]
    sa = dict(sa)
    sa["lines"] = [str(x).strip() for x in lines if x and str(x).strip()]
    # The shipping METHOD the customer chose (e.g. "Express", "Next Day") — so a PO can flag when
    # express/next-day delivery must be requested from the supplier (Deanta / LPD).
    sa["shipping_method"] = "; ".join(
        n.get("title", "").strip() for n in ((order.get("shippingLines") or {}).get("nodes") or [])
        if n.get("title"))
    return sa


def fetch_order_line_items(order_id, token: str | None = None) -> list:
    """Live Shopify order line items: [{title, sku, qty}] — the source of truth for the
    invoice order-check when Monday's cached order list is incomplete/out of date. Raises
    if the order can't be read (caller falls back to Monday's copy)."""
    store = get_secret("SHOPIFY_STORE")
    token = token or shopify_products_token()
    gid = f"gid://shopify/Order/{str(order_id).strip()}"
    query = ("query ($id: ID!) { order(id: $id) { lineItems(first: 100) { edges { node { "
             "title variantTitle quantity currentQuantity sku customAttributes { key value } "
             "variant { product { tags vendor } inventoryItem { measurement { weight { value unit } } } } "
             "originalUnitPriceSet { shopMoney { amount } } } } } } }")
    r = requests.post(
        f"https://{store}/admin/api/2024-10/graphql.json",
        json={"query": query, "variables": {"id": gid}},
        headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
        timeout=25,
    )
    r.raise_for_status()
    payload = r.json()
    if payload.get("errors"):
        raise RuntimeError(f"Shopify error: {payload['errors']}")
    order = (payload.get("data") or {}).get("order") or {}
    out = []
    for e in (order.get("lineItems") or {}).get("edges") or []:
        n = e.get("node") or {}
        # Skip lines removed via an order edit (currentQuantity 0) — they are no longer on the order,
        # so they must not be checked against invoices or ordered on a PO.
        cq = n.get("currentQuantity")
        if cq is not None and cq <= 0:
            continue
        # Fold the variant (usually the colour) into the name so it's present on EVERY line —
        # that lets the matcher spot the colour as an order-wide 'common' token and ignore it.
        # ALSO return the base title + variant separately, so a PO can put the variant on its own
        # line instead of one long run-on.
        base_title = n.get("title") or ""
        variant = (n.get("variantTitle") or "").strip()
        if variant.lower() == "default title":
            variant = ""
        title = base_title
        if variant and variant.lower() not in base_title.lower():
            title = f"{base_title} {variant}"
        try:
            price = float((((n.get("originalUnitPriceSet") or {}).get("shopMoney") or {})
                           .get("amount")))
        except (TypeError, ValueError):
            price = None
        # Line-item PROPERTIES the customer set at checkout — for tinted paint this is the chosen
        # colour ("RAL Colour: RAL280 40 30"), which is NOT the Shopify variant and was previously
        # dropped when a PO was rebuilt here, so the supplier lost the colour. Keep customer-facing
        # ones; drop Shopify's hidden/internal props (keys starting with "_") and any blanks.
        props = []
        for a in (n.get("customAttributes") or []):
            k = (a.get("key") or "").strip()
            v = (a.get("value") or "").strip()
            if k and v and not k.startswith("_"):
                props.append({"key": k, "value": v})
        _pv = (n.get("variant") or {})
        _prod = (_pv.get("product") or {})
        _tags = _prod.get("tags") or []
        _vendor = (_prod.get("vendor") or "").strip()
        _meas = (((_pv.get("inventoryItem") or {}).get("measurement") or {}).get("weight") or {})
        _wkg = None
        if isinstance(_meas.get("value"), (int, float)):
            _wkg = float(_meas["value"]) * {"GRAMS": 0.001, "KILOGRAMS": 1.0, "OUNCES": 0.0283495,
                                            "POUNDS": 0.453592}.get((_meas.get("unit") or "").upper(), 1.0)
        out.append({"title": title, "base_title": base_title, "variant": variant,
                    "sku": (n.get("sku") or "").strip() or None,
                    "qty": (cq if cq is not None else n.get("quantity")),
                    "price": price, "properties": props, "tags": _tags, "weight": _wkg,
                    "vendor": _vendor})
    return out


def fetch_order_by_name_for_check(order_name, token: str | None = None) -> dict | None:
    """Shopify order by NAME (e.g. '33372') → {lines:[{sku,title,qty,sell_ex_vat}], shipping_ex_vat,
    total_inc_vat, postcode}, for validating a supplier order confirmation. Removed lines
    (currentQuantity 0) are dropped. None if not found. Raises on transport error (caller catches)."""
    store = get_secret("SHOPIFY_STORE")
    token = token or shopify_products_token()
    q = ("query($q:String!){orders(first:1,query:$q){edges{node{name "
         "totalShippingPriceSet{shopMoney{amount}} totalPriceSet{shopMoney{amount}} "
         "shippingAddress{zip} lineItems(first:50){edges{node{sku title quantity currentQuantity "
         "discountedTotalSet{shopMoney{amount}}}}}}}}}")
    r = requests.post(f"https://{store}/admin/api/2024-10/graphql.json",
                      json={"query": q, "variables": {"q": f"name:{str(order_name).strip()}"}},
                      headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
                      timeout=25)
    r.raise_for_status()
    edges = ((((r.json().get("data") or {}).get("orders") or {}).get("edges")) or [])
    if not edges:
        return None
    n = edges[0].get("node") or {}

    def _amt(key):
        try:
            return float(((n.get(key) or {}).get("shopMoney") or {}).get("amount"))
        except (TypeError, ValueError):
            return 0.0
    lines = []
    for e in ((n.get("lineItems") or {}).get("edges") or []):
        nd = e.get("node") or {}
        cq = nd.get("currentQuantity")
        if cq is not None and cq <= 0:
            continue
        try:
            sell = float(((nd.get("discountedTotalSet") or {}).get("shopMoney") or {}).get("amount"))
        except (TypeError, ValueError):
            sell = 0.0
        lines.append({"sku": (nd.get("sku") or "").strip(), "title": nd.get("title"),
                      "qty": cq if cq is not None else nd.get("quantity"), "sell_ex_vat": sell})
    return {"lines": lines, "shipping_ex_vat": _amt("totalShippingPriceSet"),
            "total_inc_vat": _amt("totalPriceSet"),
            "postcode": (n.get("shippingAddress") or {}).get("zip") or ""}


def fetch_order_totals(order_ids, token: str | None = None) -> dict:
    """Live Shopify order TOTAL (inc VAT + shipping = what the customer paid) per order, batched —
    {order_id(str): total(float)}. Used to sanity-check Monday's '£ to us' (numbers48, also the
    customer-paid figure) against Shopify. One call per 100 orders."""
    store = get_secret("SHOPIFY_STORE")
    token = token or shopify_products_token()
    ids = [str(o).strip() for o in (order_ids or []) if str(o).strip()]
    out = {}
    for i in range(0, len(ids), 100):
        gids = [f"gid://shopify/Order/{s}" for s in ids[i:i + 100]]
        q = ("query($ids:[ID!]!){ nodes(ids:$ids){ ... on Order { id "
             "totalPriceSet{shopMoney{amount}} } } }")
        try:
            r = requests.post(f"https://{store}/admin/api/2024-10/graphql.json",
                              json={"query": q, "variables": {"ids": gids}},
                              headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
                              timeout=30)
            r.raise_for_status()
            payload = r.json()
        except Exception:  # noqa: BLE001
            continue
        for n in ((payload.get("data") or {}).get("nodes") or []):
            if not n:
                continue
            sid = str(n.get("id") or "").rsplit("/", 1)[-1]
            try:
                amt = float((((n.get("totalPriceSet") or {}).get("shopMoney") or {}).get("amount")))
            except (TypeError, ValueError):
                amt = None
            if sid and amt is not None:
                out[sid] = amt
    return out


def fetch_order_lines_with_vendor(order_id, token: str | None = None) -> list:
    """Order line items WITH each product's Shopify vendor + product type — the inputs the routing
    engine needs to pick a supplier. Returns [{title, sku, qty, vendor, product_type}]. One call
    per order. Raises if the order can't be read (caller falls back)."""
    store = get_secret("SHOPIFY_STORE")
    token = token or shopify_products_token()
    gid = f"gid://shopify/Order/{str(order_id).strip()}"
    query = ("query ($id: ID!) { order(id: $id) { lineItems(first: 100) { edges { node { "
             "title variantTitle quantity currentQuantity sku "
             "variant { product { vendor productType tags } "
             "inventoryItem { measurement { weight { value unit } } } } "
             "product { vendor productType tags } "
             "discountedTotalSet { shopMoney { amount } } } } } } }")
    r = requests.post(
        f"https://{store}/admin/api/2024-10/graphql.json",
        json={"query": query, "variables": {"id": gid}},
        headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
        timeout=25,
    )
    r.raise_for_status()
    payload = r.json()
    if payload.get("errors"):
        raise RuntimeError(f"Shopify error: {payload['errors']}")
    order = (payload.get("data") or {}).get("order") or {}
    out = []
    for e in (order.get("lineItems") or {}).get("edges") or []:
        n = e.get("node") or {}
        # currentQuantity reflects order EDITS (removed/reduced lines); quantity is the original. A
        # line removed via an order edit has currentQuantity 0 — it is NOT part of the order, so it
        # must never reach a PO (this caused a removed item on #33352 to be ordered and paid for).
        cq = n.get("currentQuantity")
        if cq is not None and cq <= 0:
            continue
        prod = (n.get("variant") or {}).get("product") or n.get("product") or {}
        try:
            sub = float((((n.get("discountedTotalSet") or {}).get("shopMoney") or {})
                         .get("amount")))
        except (TypeError, ValueError):
            sub = None
        # Fold the customer's chosen VARIANT (colour/size) into the title so it lands on the PO and
        # the Monday order text — ordering the wrong variant causes real problems.
        title = n.get("title") or ""
        variant = (n.get("variantTitle") or "").strip()
        if variant and variant.lower() != "default title" and variant.lower() not in title.lower():
            title = f"{title} - {variant}"
        # Product weight in KG (for weight-priced delivery, e.g. LPD Home Furniture). None if not set.
        meas = ((((n.get("variant") or {}).get("inventoryItem") or {}).get("measurement") or {})
                .get("weight") or {})
        wkg = None
        if isinstance(meas.get("value"), (int, float)):
            wkg = float(meas["value"]) * {"GRAMS": 0.001, "KILOGRAMS": 1.0,
                                          "OUNCES": 0.0283495, "POUNDS": 0.453592}.get(
                (meas.get("unit") or "").upper(), 1.0)
        out.append({"title": title, "variant": variant,
                    "sku": (n.get("sku") or "").strip() or None,
                    "qty": (cq if cq is not None else n.get("quantity")),
                    "vendor": (prod.get("vendor") or "").strip(),
                    "product_type": (prod.get("productType") or "").strip(),
                    "tags": prod.get("tags") or [],
                    "weight": wkg,
                    "line_subtotal": sub})
    return out


def fetch_order_fulfillment_split(order_id, token: str | None = None) -> dict:
    """For orders split across suppliers (Shopify drop-ship), map each order line's SKU to the
    name of the fulfilment LOCATION it's assigned to: {sku: location_name}. Empty dict if the
    order isn't split, has no SKUs, or fulfilment orders can't be read (needs a Shopify token
    with fulfilment/locations read scope). Raises on transport error (caller catches)."""
    store = get_secret("SHOPIFY_STORE")
    token = token or shopify_products_token()
    gid = f"gid://shopify/Order/{str(order_id).strip()}"
    query = ("query ($id: ID!) { order(id: $id) { fulfillmentOrders(first: 25) { edges { node { "
             "assignedLocation { name } lineItems(first: 100) { edges { node { "
             "lineItem { sku } } } } } } } } }")
    r = requests.post(
        f"https://{store}/admin/api/2024-10/graphql.json",
        json={"query": query, "variables": {"id": gid}},
        headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
        timeout=25,
    )
    r.raise_for_status()
    payload = r.json()
    if payload.get("errors"):
        raise RuntimeError(f"Shopify error: {payload['errors']}")
    order = (payload.get("data") or {}).get("order") or {}
    out = {}
    for foe in ((order.get("fulfillmentOrders") or {}).get("edges") or []):
        node = foe.get("node") or {}
        loc = ((node.get("assignedLocation") or {}).get("name") or "").strip()
        if not loc:
            continue
        for le in ((node.get("lineItems") or {}).get("edges") or []):
            sku = (((le.get("node") or {}).get("lineItem") or {}).get("sku") or "").strip()
            if sku:
                out[sku] = loc
    return out


def order_fulfillment_status(order_id, token: str | None = None) -> str:
    """The Shopify order's displayFulfillmentStatus (FULFILLED / UNFULFILLED / PARTIALLY_FULFILLED /
    FULFILLMENT_NOT_REQUIRED / …), or "" if it can't be read. Used to tell whether a Stream order has
    already been fulfilled so we never fulfil (and re-email the customer) twice."""
    store = get_secret("SHOPIFY_STORE")
    token = token or shopify_products_token()
    gid = f"gid://shopify/Order/{str(order_id).strip()}"
    try:
        r = requests.post(
            f"https://{store}/admin/api/2024-10/graphql.json",
            json={"query": "query($id:ID!){order(id:$id){displayFulfillmentStatus}}",
                  "variables": {"id": gid}},
            headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"}, timeout=25)
        r.raise_for_status()
        return (((r.json().get("data") or {}).get("order") or {}).get("displayFulfillmentStatus") or "")
    except Exception:  # noqa: BLE001
        return ""


def fetch_order_fulfillment_count(order_id, token: str | None = None) -> int:
    """How many separate fulfilment orders a Shopify order has (2+ = split across
    fulfilments/suppliers). Counts the fulfilment-order nodes directly (a supplier split keeps them
    all at the same location, so counting locations would wrongly say 1). 0 if it can't be read."""
    store = get_secret("SHOPIFY_STORE")
    token = token or shopify_products_token()
    gid = f"gid://shopify/Order/{str(order_id).strip()}"
    q = ("query($id:ID!){order(id:$id){fulfillmentOrders(first:50){edges{node{id status}}}}}")
    r = requests.post(
        f"https://{store}/admin/api/2024-10/graphql.json",
        json={"query": q, "variables": {"id": gid}},
        headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"}, timeout=25)
    r.raise_for_status()
    payload = r.json()
    if payload.get("errors"):
        raise RuntimeError(f"Shopify error: {payload['errors']}")
    order = (payload.get("data") or {}).get("order") or {}
    edges = [e for e in ((order.get("fulfillmentOrders") or {}).get("edges") or [])
             if ((e.get("node") or {}).get("status") or "").upper() != "CANCELLED"]
    return len(edges)


def shopify_variant_barcode(sku: str) -> str | None:
    """The product's barcode/EAN on Shopify (tries bare SKU then 'TSO' prefix),
    used to match the exact product at competitors. None if not found."""
    store = get_secret("SHOPIFY_STORE")
    token = shopify_products_token()
    forms = [sku, f"TSO{sku}"]
    qstr = " OR ".join(f"sku:{s}" for s in forms)
    query = ("query ($q: String!) { productVariants(first: 10, query: $q) "
             "{ edges { node { sku barcode } } } }")
    r = requests.post(
        f"https://{store}/admin/api/2024-10/graphql.json",
        json={"query": query, "variables": {"q": qstr}},
        headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
        timeout=15,
    )
    r.raise_for_status()
    payload = r.json()
    if payload.get("errors"):
        raise RuntimeError(f"Shopify error: {payload['errors']}")
    edges = payload.get("data", {}).get("productVariants", {}).get("edges", [])
    nodes = {(e["node"].get("sku") or ""): e["node"] for e in edges}
    for want in forms:
        n = nodes.get(want)
        if n and n.get("barcode"):
            return n["barcode"].strip()
    for e in edges:                          # fallback: any barcode in the match set
        bc = e["node"].get("barcode")
        if bc:
            return bc.strip()
    return None


# ---------------------------------------------------------------------------
# Live counts straight from the real Orders board (id 1786542990), counting
# items per stage group. This is genuinely live (unlike the summary "Daily KPI
# Tracker" board, which only refreshes when its script runs).
# ---------------------------------------------------------------------------
ORDERS_BOARD_ID = 1786542990


def fetch_board_activity(board_id: int, from_iso: str, to_iso: str,
                         token: str | None = None, page_limit: int = 500,
                         max_pages: int = 20) -> list:
    """Raw Monday activity_logs for a board within [from_iso, to_iso]. Returns a
    list of {event, user_id, data} (data is a JSON string). Paginates until a
    short page. Raises on token/API failure (caller falls back)."""
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")
    headers = {"Authorization": token, "API-Version": "2024-10"}
    query = """
    query ($b: [ID!], $f: ISO8601DateTime, $t: ISO8601DateTime, $p: Int, $l: Int) {
      boards(ids: $b) {
        activity_logs(from: $f, to: $t, page: $p, limit: $l) { event user_id data created_at }
      }
    }
    """
    out: list = []
    for page in range(1, max_pages + 1):
        r = requests.post(
            MONDAY_API,
            json={"query": query, "variables": {"b": [str(board_id)], "f": from_iso,
                                                "t": to_iso, "p": page, "l": page_limit}},
            headers=headers, timeout=30,
        )
        r.raise_for_status()
        payload = r.json()
        if "errors" in payload:
            raise RuntimeError(f"Monday API error: {payload['errors']}")
        boards = payload.get("data", {}).get("boards", [])
        logs = boards[0].get("activity_logs", []) if boards else []
        out += logs
        if len(logs) < page_limit:
            break
    return out


def fetch_group_names(board_id: int, token: str | None = None) -> dict:
    """{group_id: title} for a board's groups. {} on failure."""
    token = token or get_token()
    if not token:
        return {}
    try:
        r = requests.post(
            MONDAY_API,
            json={"query": "query($b:[ID!]){boards(ids:$b){groups{id title}}}",
                  "variables": {"b": [str(board_id)]}},
            headers={"Authorization": token, "API-Version": "2024-10"}, timeout=20,
        )
        r.raise_for_status()
        boards = r.json().get("data", {}).get("boards", [])
        return {g["id"]: g["title"] for g in (boards[0]["groups"] if boards else [])}
    except Exception:  # noqa: BLE001
        return {}


def fetch_user_names(ids: list, token: str | None = None) -> dict:
    """{user_id(str): name} for the given Monday user ids. {} on failure."""
    ids = [str(i) for i in ids if str(i).isdigit()]
    if not ids:
        return {}
    token = token or get_token()
    if not token:
        return {}
    try:
        r = requests.post(
            MONDAY_API,
            json={"query": "query($ids:[ID!]){users(ids:$ids){id name}}",
                  "variables": {"ids": ids}},
            headers={"Authorization": token, "API-Version": "2024-10"}, timeout=20,
        )
        r.raise_for_status()
        users = r.json().get("data", {}).get("users", []) or []
        return {str(u["id"]): u["name"] for u in users}
    except Exception:  # noqa: BLE001
        return {}


def fetch_orders_group_counts(group_map: dict, token: str | None = None,
                              board_id: int = ORDERS_BOARD_ID) -> dict:
    """group_map = {kpi_id: orders_group_id}. Returns {kpi_id: {count, age}}
    where count is the live number of items in that stage group and age is the
    oldest item's age in days. Raises on token/API failure (caller falls back)."""
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")

    group_ids = sorted(set(group_map.values()))
    headers = {"Authorization": token, "API-Version": "2024-10"}
    query = """
    query ($board: [ID!], $groups: [String!]) {
      boards(ids: $board) {
        groups(ids: $groups) {
          id
          items_page(limit: 500) { cursor items { created_at } }
        }
      }
    }
    """
    resp = requests.post(
        MONDAY_API,
        json={"query": query, "variables": {"board": [str(board_id)], "groups": group_ids}},
        headers=headers, timeout=30,
    )
    resp.raise_for_status()
    payload = resp.json()
    if "errors" in payload:
        raise RuntimeError(f"Monday API error: {payload['errors']}")
    boards = payload.get("data", {}).get("boards", [])
    if not boards:
        raise RuntimeError("Orders board not found or not accessible")

    by_group: dict[str, dict] = {}
    for g in boards[0]["groups"]:
        items = list(g["items_page"]["items"])
        cursor = g["items_page"]["cursor"]
        while cursor:  # paginate groups larger than 500 (rare for action stages)
            nq = "query ($c: String!) { next_items_page(cursor: $c, limit: 500) { cursor items { created_at } } }"
            r2 = requests.post(MONDAY_API, json={"query": nq, "variables": {"c": cursor}},
                               headers=headers, timeout=30)
            r2.raise_for_status()
            page = r2.json()["data"]["next_items_page"]
            items += page["items"]
            cursor = page["cursor"]
        ages = [a for a in (_age_days(i.get("created_at")) for i in items) if a is not None]
        by_group[g["id"]] = {"count": len(items), "age": max(ages) if ages else 0}

    return {kpi_id: by_group[gid] for kpi_id, gid in group_map.items() if gid in by_group}


def _monday_headers(token: str | None):
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")
    return {"Authorization": token, "API-Version": "2024-10"}


def fetch_filtered_count(board_id: int, column_id: str, compare_values: list,
                         token: str | None = None) -> dict:
    """Count items on a board where a status column matches compare_values
    (any_of). Paginates. Returns {count, age}. Works for main-board items and
    subitem boards alike (e.g. invoices/discrepancies on the subitems board)."""
    headers = _monday_headers(token)
    cv = "[" + ",".join(str(int(v)) for v in compare_values) + "]"
    items: list = []
    cursor = None
    first = True
    while first or cursor:
        if cursor:
            q = "query ($c: String!) { next_items_page(cursor: $c, limit: 500) { cursor items { created_at } } }"
            body = {"query": q, "variables": {"c": cursor}}
        else:
            q = ('query { boards(ids: [%d]) { items_page(limit: 500, query_params: '
                 '{rules: [{column_id: "%s", compare_value: %s, operator: any_of}]}) '
                 '{ cursor items { created_at } } } }' % (int(board_id), column_id, cv))
            body = {"query": q, "variables": {}}
        resp = requests.post(MONDAY_API, json=body, headers=headers, timeout=30)
        resp.raise_for_status()
        d = resp.json()
        if "errors" in d:
            raise RuntimeError(f"Monday API error: {d['errors']}")
        page = d["data"]["next_items_page"] if cursor else d["data"]["boards"][0]["items_page"]
        items += page["items"]
        cursor = page["cursor"]
        first = False
    ages = [a for a in (_age_days(i.get("created_at")) for i in items) if a is not None]
    return {"count": len(items), "age": max(ages) if ages else 0}


def fetch_booked_split(board_id: int, group_id: str, date_col: str, today,
                       token: str | None = None) -> dict:
    """Split a booked group by a customer-ETA date column into overdue (ETA in
    the past) and future (today or later / no date). Returns
    {overdue: {count, age}, future: {count, age}}."""
    from datetime import date as _date

    headers = _monday_headers(token)
    items: list = []
    cursor = None
    first = True
    while first or cursor:
        if cursor:
            q = ('query ($c: String!) { next_items_page(cursor: $c, limit: 500) '
                 '{ cursor items { column_values(ids: ["%s"]) { text } } } }' % date_col)
            body = {"query": q, "variables": {"c": cursor}}
        else:
            q = ('query { boards(ids: [%d]) { groups(ids: ["%s"]) { items_page(limit: 500) '
                 '{ cursor items { column_values(ids: ["%s"]) { text } } } } } }'
                 % (int(board_id), group_id, date_col))
            body = {"query": q, "variables": {}}
        resp = requests.post(MONDAY_API, json=body, headers=headers, timeout=30)
        resp.raise_for_status()
        d = resp.json()
        if "errors" in d:
            raise RuntimeError(f"Monday API error: {d['errors']}")
        page = d["data"]["next_items_page"] if cursor else d["data"]["boards"][0]["groups"][0]["items_page"]
        items += page["items"]
        cursor = page["cursor"]
        first = False

    overdue = future = 0
    overdue_ages: list = []
    for it in items:
        cvs = it.get("column_values") or []
        txt = (cvs[0].get("text") if cvs else "") or ""
        try:
            eta = _date.fromisoformat(txt[:10]) if txt else None
        except ValueError:
            eta = None
        if eta and eta < today:
            overdue += 1
            overdue_ages.append((today - eta).days)
        else:
            future += 1  # today, future, or no ETA set
    return {"overdue": {"count": overdue, "age": max(overdue_ages) if overdue_ages else 0},
            "future": {"count": future, "age": 0}}


# ---------------------------------------------------------------------------
# Microsoft 365 / Outlook — count items in a mail folder (read + unread) via
# Microsoft Graph, app-only client credentials. Needs MS_TENANT_ID /
# MS_CLIENT_ID / MS_CLIENT_SECRET in Secrets, with Mail.Read (admin-consented).
# ---------------------------------------------------------------------------
GRAPH = "https://graph.microsoft.com/v1.0"


def ms_token() -> str:
    tenant = get_secret("MS_TENANT_ID")
    client = get_secret("MS_CLIENT_ID")
    secret = get_secret("MS_CLIENT_SECRET")
    if not (tenant and client and secret):
        raise RuntimeError("Microsoft 365 not configured (MS_TENANT_ID / MS_CLIENT_ID / MS_CLIENT_SECRET)")
    r = requests.post(
        f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
        data={"grant_type": "client_credentials", "client_id": client,
              "client_secret": secret, "scope": "https://graph.microsoft.com/.default"},
        timeout=20,
    )
    r.raise_for_status()
    return r.json()["access_token"]


def _graph_children(mailbox: str, folder_id: str | None, token: str) -> list:
    url = (f"{GRAPH}/users/{mailbox}/mailFolders/{folder_id}/childFolders" if folder_id
           else f"{GRAPH}/users/{mailbox}/mailFolders")
    params = {"$top": "100", "$select": "id,displayName,childFolderCount,totalItemCount,unreadItemCount"}
    out: list = []
    while url:
        r = requests.get(url, headers={"Authorization": f"Bearer {token}"}, params=params, timeout=20)
        r.raise_for_status()
        j = r.json()
        out += j.get("value", [])
        url = j.get("@odata.nextLink")
        params = None
    return out


def _norm(s: str) -> str:
    """Lowercase, keep only letters/digits — so 'Megan - After Sales' and
    'Aftersales' match regardless of spaces, dashes or punctuation."""
    return "".join(ch for ch in (s or "").lower() if ch.isalnum())


def fetch_all_folder_counts(mailbox: str, token: str | None = None) -> dict:
    """Walk the mailbox's folder tree ONCE and return {normalised_name: {count,
    unread, name}} for every folder. Use this instead of calling
    fetch_outlook_folder_count once per folder (one walk, not N)."""
    token = token or ms_token()
    out: dict = {}
    queue = _graph_children(mailbox, None, token)
    visited = 0
    while queue and visited < 1500:
        visited += 1
        f = queue.pop(0)
        nm = _norm(f.get("displayName"))
        if nm and nm not in out:
            out[nm] = {"count": f.get("totalItemCount", 0),
                       "unread": f.get("unreadItemCount", 0), "name": f.get("displayName")}
        if f.get("childFolderCount", 0) > 0:
            queue += _graph_children(mailbox, f["id"], token)
    return out


def match_folder(folder_map: dict, folder_name: str):
    """Resolve a folder by name from a fetch_all_folder_counts map (exact, else
    contains). Returns the folder dict or None."""
    t = _norm(folder_name)
    if t in folder_map:
        return folder_map[t]
    for nm, v in folder_map.items():
        if t and t in nm:
            return v
    return None


def fetch_outlook_folder_count(mailbox: str, folder_name: str, token: str | None = None) -> dict:
    """Recursively search a mailbox's folders for one whose (normalised) name
    matches folder_name (exact preferred, else contains) and return its total
    item count (read + unread) plus unread. Raises if not found / not configured."""
    token = token or ms_token()
    target = _norm(folder_name)
    queue = _graph_children(mailbox, None, token)
    contains_match = None
    visited = 0
    while queue and visited < 800:
        visited += 1
        f = queue.pop(0)
        nm = _norm(f.get("displayName"))
        if nm == target:
            return {"count": f.get("totalItemCount", 0), "unread": f.get("unreadItemCount", 0)}
        if contains_match is None and target and target in nm:
            contains_match = f
        if f.get("childFolderCount", 0) > 0:
            queue += _graph_children(mailbox, f["id"], token)
    if contains_match:
        return {"count": contains_match.get("totalItemCount", 0),
                "unread": contains_match.get("unreadItemCount", 0)}
    raise RuntimeError(f"Folder matching '{folder_name}' not found in {mailbox}")


# ---------------------------------------------------------------------------
# Customer mood from real email sentiment (Outlook content + Anthropic AI).
# Reads the subject + first line of outstanding emails in the customer folders
# and asks a fast model to judge the overall mood and the top themes.
# ---------------------------------------------------------------------------
def _find_folder(mailbox: str, folder_name: str, token: str):
    """Return the folder object (with id) matching folder_name, or None."""
    target = _norm(folder_name)
    queue = _graph_children(mailbox, None, token)
    contains = None
    visited = 0
    while queue and visited < 800:
        visited += 1
        f = queue.pop(0)
        nm = _norm(f.get("displayName"))
        if nm == target:
            return f
        if contains is None and target and target in nm:
            contains = f
        if f.get("childFolderCount", 0) > 0:
            queue += _graph_children(mailbox, f["id"], token)
    return contains


def fetch_folder_messages(mailbox: str, folder_name: str, limit: int = 12,
                          token: str | None = None) -> list:
    """Most-recent messages in a folder as [{subject, preview}]. [] if not found."""
    token = token or ms_token()
    f = _find_folder(mailbox, folder_name, token)
    if not f:
        return []
    r = requests.get(
        f"{GRAPH}/users/{mailbox}/mailFolders/{f['id']}/messages",
        headers={"Authorization": f"Bearer {token}"},
        params={"$top": str(limit), "$select": "subject,bodyPreview,receivedDateTime",
                "$orderby": "receivedDateTime desc"},
        timeout=25,
    )
    r.raise_for_status()
    out = []
    for m in r.json().get("value", []):
        out.append({"subject": (m.get("subject") or "").strip(),
                    "preview": (m.get("bodyPreview") or "").strip()[:280]})
    return out


ANTHROPIC_API = "https://api.anthropic.com/v1/messages"
SENTIMENT_MODEL = "claude-haiku-4-5"     # no date suffix — the API 400s on suffixed ids
COMPETITOR_MODEL = "claude-sonnet-4-6"  # stronger model for live web-search research

# USD per 1M tokens (input, output) for the models TradeHub calls — used to price each call for the
# running-cost display. Cache writes bill ~1.25x input, cache reads ~0.10x input.
LLM_PRICES = {
    "claude-haiku-4-5":  (1.0, 5.0),
    "claude-sonnet-4-6": (3.0, 15.0),
    "claude-opus-4-7":   (5.0, 25.0),
    "claude-opus-4-8":   (5.0, 25.0),
    "claude-opus-5":     (5.0, 25.0),
    "claude-sonnet-5":   (2.0, 10.0),
}


def _llm_cost_usd(model: str, usage: dict) -> float:
    """USD cost of one Claude call from its `usage` block (input/output + any cache tokens)."""
    pin, pout = LLM_PRICES.get(model, (3.0, 15.0))      # default to Sonnet rates if unknown
    it = usage.get("input_tokens") or 0
    ot = usage.get("output_tokens") or 0
    cw = usage.get("cache_creation_input_tokens") or 0
    cr = usage.get("cache_read_input_tokens") or 0
    return (it * pin + cw * pin * 1.25 + cr * pin * 0.10 + ot * pout) / 1_000_000


def _track_usage(model: str, feature: str, resp_json: dict) -> None:
    """Log one Claude call's tokens + cost to Supabase (best-effort) so TradeHub can show its own
    daily Claude spend. Never raises — a logging hiccup must not break the actual call."""
    try:
        import supabase_db                               # lazy: avoids a circular import
        u = (resp_json or {}).get("usage") or {}
        supabase_db.llm_usage_log(model, feature,
                                  int(u.get("input_tokens") or 0),
                                  int(u.get("output_tokens") or 0),
                                  _llm_cost_usd(model, u))
    except Exception:  # noqa: BLE001
        pass


def research_competitors(title: str, code: str | None, vendor: str | None,
                         your_price) -> dict:
    """Use Claude with live web search to find current UK competitor prices for a
    product. Returns {competitors:[{retailer,price,url,in_stock}], cheapest,
    summary, your_price}. Raises if ANTHROPIC_API_KEY isn't set or the call fails."""
    import json as _json
    import re

    key = get_secret("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("No ANTHROPIC_API_KEY configured")

    ident = f'"{title}"'
    if vendor:
        ident += f" by {vendor}"
    if code:
        ident += f" (product code / SKU {code})"
    prompt = (
        "You are a pricing analyst for a UK building-supplies retailer (Trade Superstore "
        f"Online). Find the current price of this exact product at COMPETING UK online "
        f"retailers (not Trade Superstore itself): {ident}.\n"
        "Search the web by the product code / SKU and product name, open real product listings, "
        "and read the actual price shown. Match the SAME product — prefer an exact match on the "
        "manufacturer product code / SKU.\n"
        "IMPORTANT — report every price EXCLUDING VAT (ex-VAT), in GBP. UK consumer/retail sites "
        "usually display prices INCLUDING 20% VAT: convert those to ex-VAT by dividing by 1.2. "
        "Trade/merchant sites often already show ex-VAT prices — use those as-is. Reply with "
        "ONLY a JSON object, no other text:\n"
        '{"competitors":[{"retailer":"shop name","price":<number, GBP EX-VAT>,'
        '"listed_inc_vat":true|false,"url":"listing url","in_stock":true|false}],'
        '"cheapest":{"retailer":"name","price":<number ex-VAT>},'
        '"summary":"one sentence on where this product sits in the market"}\n'
        "price MUST be the ex-VAT figure. listed_inc_vat = whether the site originally showed the "
        "price inc VAT (so you converted it). Include up to 6 genuine listings you actually found "
        "and read. If you cannot find the exact product, return an empty competitors list and "
        "explain in summary. Never invent prices or retailers."
    )
    body = {
        "model": COMPETITOR_MODEL,
        "max_tokens": 1800,
        "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 6}],
        "messages": [{"role": "user", "content": prompt}],
    }
    r = requests.post(
        ANTHROPIC_API,
        headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
        json=body, timeout=120,
    )
    r.raise_for_status()
    blocks = r.json().get("content", [])
    txt = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
    match = re.search(r"\{.*\}", txt, re.S)
    if not match:
        raise RuntimeError("No result returned from competitor search")
    data = _json.loads(match.group(0))
    data["your_price"] = your_price
    data["code"] = code
    return data


# ---------------------------------------------------------------------------
# Invoice check — pull supplier invoices sitting in "Needs Review" on the Monday
# subitems board, read the PDF with Claude, and match against the order + the
# supplier's pricelist.
# ---------------------------------------------------------------------------
SUBITEMS_BOARD_ID = 3547638043
NEEDS_REVIEW_LABEL_ID = 3            # status7__1 "Needs Review" (Monday label id)
MATCHED_STATUS_TEXT = "Matched (TradeHub)"   # status7__1 label text for a held/matched invoice
INVOICE_MODEL = "claude-sonnet-4-6"  # reads the PDF (documents need a capable model)


def _mk_marked_time(ts):
    """Format a Monday activity_logs created_at (microseconds-since-epoch string, or ISO)
    as 'DD Mon HH:MM' UK local time. '' if unparseable."""
    from datetime import datetime, timezone
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Europe/London")
    except Exception:  # noqa: BLE001
        tz = timezone.utc
    s = str(ts or "").strip()
    if not s:
        return ""
    try:
        if s.isdigit():
            n = int(s)
            if len(s) >= 16:      # microseconds
                n /= 1_000_000
            elif len(s) >= 13:    # milliseconds
                n /= 1_000
            return datetime.fromtimestamp(n, timezone.utc).astimezone(tz).strftime("%d %b %H:%M")
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(tz).strftime("%d %b %H:%M")
    except Exception:  # noqa: BLE001
        return s[:16].replace("T", " ")


def subitems_status_by_names(names, token=None):
    """Direct lookup on the invoices subitems board → {invoice name: Payment Status text} for the
    given invoice numbers (exact-name match, any status). Used by statement reconciliation so it
    checks Monday for EVERY statement invoice directly, instead of relying on the capped
    status-bucket fetches that can miss older approved invoices."""
    token = token or get_token()
    uniq = list(dict.fromkeys(str(n).strip() for n in (names or []) if str(n).strip()))
    out = {}
    headers = {"Authorization": token, "API-Version": "2024-10"}
    q = ("query($b:ID!,$vals:[String]!){items_page_by_column_values(board_id:$b,limit:500,"
         "columns:[{column_id:\"name\",column_values:$vals}]){items{name "
         "column_values(ids:[\"status7__1\"]){text}}}}")
    for i in range(0, len(uniq), 50):
        chunk = uniq[i:i + 50]
        try:
            r = requests.post(MONDAY_API, json={"query": q, "variables": {
                "b": str(SUBITEMS_BOARD_ID), "vals": chunk}}, headers=headers, timeout=30)
            r.raise_for_status()
            p = r.json()
        except Exception:  # noqa: BLE001
            continue
        if p.get("errors"):
            continue
        items = (((p.get("data") or {}).get("items_page_by_column_values") or {}).get("items") or [])
        for it in items:
            cv = it.get("column_values") or []
            out[str(it.get("name") or "").strip()] = (cv[0].get("text") if cv else "") or ""
    return out


def subitems_status_by_number_like(numbers, token=None):
    """Like subitems_status_by_names but matches a subitem whose name CONTAINS the number rather than
    equals it — so a statement number '1845950' finds an invoice stored on Monday with a branch
    prefix, e.g. LPD's '01/1845950'. Returns {invoice name: Payment Status text}. Best-effort."""
    token = token or get_token()
    uniq = list(dict.fromkeys(str(n).strip() for n in (numbers or []) if str(n).strip()))
    out = {}
    headers = {"Authorization": token, "API-Version": "2024-10"}
    q = ('query($b:ID!,$v:String!){boards(ids:[$b]){items_page(limit:25,query_params:{rules:['
         '{column_id:"name",compare_value:[$v],operator:contains_text}]}){items{name '
         'column_values(ids:["status7__1"]){text}}}}}')
    for num in uniq:
        try:
            r = requests.post(MONDAY_API, json={"query": q, "variables": {
                "b": str(SUBITEMS_BOARD_ID), "v": num}}, headers=headers, timeout=30)
            r.raise_for_status()
            p = r.json()
            if p.get("errors"):
                continue
            items = ((((p.get("data") or {}).get("boards") or [{}])[0]).get("items_page")
                     or {}).get("items") or []
            for it in items:
                cv = it.get("column_values") or []
                out[str(it.get("name") or "").strip()] = (cv[0].get("text") if cv else "") or ""
        except Exception:  # noqa: BLE001
            continue
    return out


def _fetch_subitem_details(sub_ids, token):
    """{sub_id(str): {invoice_no, current_status, total, order_no, supplier}} for the given
    subitem ids (their CURRENT state + parent order/supplier). Batched by 100."""
    import re as _re
    headers = {"Authorization": token, "API-Version": "2024-10"}
    q = ("query ($ids:[ID!]) { items(ids:$ids) { id name "
         'column_values(ids:["status7__1","numbers4"]) { id text } '
         "parent_item { name "
         'column_values(ids:["text_mkv6z0nt","dropdown_mkyqdeqd"]) { id text } } } }')

    def _num(v):
        if v in (None, ""):
            return None
        t = _re.sub(r"[^0-9.\-]", "", str(v))
        try:
            return float(t) if t not in ("", "-", ".", "-.") else None
        except ValueError:
            return None

    out = {}
    ids = [str(i) for i in sub_ids]
    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]
        r = requests.post(MONDAY_API, json={"query": q, "variables": {"ids": chunk}},
                          headers=headers, timeout=30)
        r.raise_for_status()
        for it in (r.json().get("data", {}).get("items") or []):
            cv = {c["id"]: c.get("text") for c in (it.get("column_values") or [])}
            p = it.get("parent_item") or {}
            pcv = {c["id"]: c.get("text") for c in (p.get("column_values") or [])}
            out[str(it["id"])] = {
                "invoice_no": it.get("name"),
                "current_status": cv.get("status7__1") or "",
                "total": _num(cv.get("numbers4")),
                "order_no": pcv.get("text_mkv6z0nt") or p.get("name"),
                "supplier": pcv.get("dropdown_mkyqdeqd"),
            }
    return out


def fetch_matched_marked(days: int = 7, token: str | None = None) -> list:
    """Invoices/CNs MARKED 'Matched (TradeHub)' on the Subitems board in the last `days`
    days — read from the activity log, so it still catches them after a colleague has since
    moved them on to 'Approved (To QB)'. Each row carries the marking (when/who) plus the
    item's CURRENT status, total and its order/supplier. Newest marking first.
    [{sub_id, invoice_no, marked_at, marked_by, order_no, supplier, total, current_status}]."""
    import json as _json
    from datetime import datetime, timedelta, timezone
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")
    to_dt = datetime.now(timezone.utc)
    from_dt = to_dt - timedelta(days=days)
    logs = fetch_board_activity(
        SUBITEMS_BOARD_ID,
        from_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        to_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), token=token)

    marked = {}   # sub_id -> latest marking event
    for lg in logs:
        if lg.get("event") != "update_column_value":
            continue
        try:
            d = _json.loads(lg.get("data") or "{}")
        except Exception:  # noqa: BLE001
            continue
        if d.get("column_id") != "status7__1":
            continue
        if (((d.get("value") or {}).get("label") or {}).get("text")) != MATCHED_STATUS_TEXT:
            continue
        sid = str(d.get("pulse_id"))
        at = str(lg.get("created_at") or "")
        cur = marked.get(sid)
        if not cur or at > cur["at"]:
            marked[sid] = {"at": at, "user_id": lg.get("user_id"),
                           "invoice_no": d.get("pulse_name")}
    if not marked:
        return []

    names = fetch_user_names([m["user_id"] for m in marked.values() if m.get("user_id")], token)
    details = _fetch_subitem_details(list(marked.keys()), token)

    rows = []
    for sid, m in marked.items():
        det = details.get(sid, {})
        rows.append({
            "sub_id": sid,
            "invoice_no": det.get("invoice_no") or m.get("invoice_no"),
            "marked_at": _mk_marked_time(m["at"]),
            "_at_raw": m["at"],
            "marked_by": names.get(str(m.get("user_id")), "—"),
            "order_no": det.get("order_no") or "",
            "supplier": det.get("supplier") or "",
            "total": det.get("total"),
            "current_status": det.get("current_status") or "",
        })
    rows.sort(key=lambda r: r.get("_at_raw") or "", reverse=True)
    return rows


def search_invoices(q: str, limit: int = 50, token: str | None = None) -> list:
    """Find invoices (Subitems board) whose invoice NUMBER contains q, across ALL Payment Statuses —
    so the search box can surface an invoice that's already Matched / Approved / Discrepancy, not just
    the ones in the open tab. Lightweight: no PDF download or live-margin recompute. Returns
    [{sub_id, invoice_no, supplier, order_no, total, status, has_pdf, order_item_id}]."""
    import json as _json
    import re as _re
    token = token or get_token()
    q = (q or "").strip()
    q_safe = _re.sub(r"[^A-Za-z0-9 ._/\-]", "", q)[:60]          # sanitize for safe inline use
    if len(q_safe) < 2:
        return []
    store = get_secret("SHOPIFY_STORE")
    fields = ('id name created_at column_values(ids:["numbers4","status7__1","file_mm38gx3j","date_mm3d1ear"]){id text value} '
              'parent_item{ id name column_values(ids:["text_mkv6z0nt","dropdown_mkyqdeqd","text_mm04tmac"]){id text} }')
    query = ('query($b:[ID!],$l:Int!){boards(ids:$b){items_page(limit:$l,query_params:{rules:['
             '{column_id:"name",compare_value:["%s"],operator:contains_text}]}){items{ %s }}}}'
             % (q_safe, fields))
    try:
        data = _monday_gql(query, {"b": [str(SUBITEMS_BOARD_ID)], "l": int(limit)}, token)
    except Exception:  # noqa: BLE001
        return []
    items = ((((data.get("boards") or [{}])[0]).get("items_page") or {}).get("items") or [])

    def _n(v):
        if not v:
            return None
        s = _re.sub(r"[^0-9.\-]", "", str(v))
        try:
            return float(s) if s not in ("", "-", ".") else None
        except ValueError:
            return None

    out = []
    for it in items:
        cv = {c["id"]: c for c in it.get("column_values", [])}
        p = it.get("parent_item") or {}
        pcv = {c["id"]: c for c in (p.get("column_values") or [])}
        has_pdf = False
        fv = cv.get("file_mm38gx3j", {}) or {}
        if fv.get("value"):
            try:
                has_pdf = bool(_json.loads(fv["value"]).get("files"))
            except Exception:  # noqa: BLE001
                has_pdf = False
        sid = (pcv.get("text_mm04tmac", {}) or {}).get("text") or ""
        out.append({
            "sub_id": str(it.get("id")), "invoice_no": it.get("name"),
            "total": _n((cv.get("numbers4", {}) or {}).get("text")),
            "status": (cv.get("status7__1", {}) or {}).get("text") or "",
            "supplier": (pcv.get("dropdown_mkyqdeqd", {}) or {}).get("text") or "",
            "order_no": (pcv.get("text_mkv6z0nt", {}) or {}).get("text") or "",
            "order_part": (p.get("name") or "").strip() or None,   # carries split suffix (-1/-2)
            "order_item_id": p.get("id"), "has_pdf": has_pdf,
            "invoice_date": (cv.get("date_mm3d1ear", {}) or {}).get("text") or None,
            "logged": (it.get("created_at") or "")[:10] or None,
            "order_url": f"https://{store}/admin/orders/{sid}" if (store and sid) else None,
        })
    return out


def fetch_invoices_by_status(label_ids, limit: int = 100, token: str | None = None) -> dict:
    """Subitems on the Subitems board whose Payment Status is any of label_ids.
    Returns {invoices:[{sub_id, invoice_no, total, asset_id, file_name, order_no,
    supplier, order_items, order_margin_live, status, date}], more: bool}.
    Raises on token/API failure."""
    import json as _json
    import re
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")
    store = get_secret("SHOPIFY_STORE")
    headers = {"Authorization": token, "API-Version": "2024-10"}
    vals = ", ".join(str(int(i)) for i in label_ids)
    item_fields = """
            id name created_at
            column_values(ids: ["file_mm38gx3j", "numbers4", "status7__1",
              "text_mm3gh2za", "text_mm3gjrap", "date_mm3d1ear", "long_text_mm8jcvz3"]) { id value text }
            parent_item { id name subitems { id }
              column_values(ids: ["text_mkv6z0nt", "dropdown_mkyqdeqd", "order_items0",
                "text1", "text_mm04tmac", "email", "numbers6", "numbers48", "formula_mkn9918j",
                "numeric_mm3dc5fs", "numeric_mm3dn836", "numeric_mm3d6jn5",
                "numeric_mm3d9t22", "numeric_mm3d31gp", "numeric_mm511b9c"]) {
                id text ... on FormulaValue { display_value } } }
    """
    first_q = ("query ($board: [ID!], $limit: Int!) { boards(ids: $board) { "
               'items_page(limit: $limit, query_params: {rules: [{column_id: "status7__1", '
               "compare_value: [%s], operator: any_of}]}) { cursor items { %s } } } }"
               % (vals, item_fields))
    next_q = ("query ($c: String!, $limit: Int!) { next_items_page(cursor: $c, limit: $limit) "
              "{ cursor items { %s } } }" % item_fields)

    def _num(v):
        """Parse a Monday value to float, tolerating '£', commas and spaces — so a total
        stored as text like '£469.74' or '1,234.56' still reads as a number, not blank."""
        if v in (None, ""):
            return None
        s = re.sub(r"[^0-9.\-]", "", str(v))
        try:
            return float(s) if s not in ("", "-", ".", "-.") else None
        except (TypeError, ValueError):
            return None

    def _parse(it):
        cv = {c["id"]: c for c in it.get("column_values", [])}
        asset_id = file_name = None
        fv = cv.get("file_mm38gx3j", {}) or {}
        if fv.get("value"):
            try:
                files = _json.loads(fv["value"]).get("files", [])
                if files:
                    asset_id, file_name = files[0].get("assetId"), files[0].get("name")
            except Exception:  # noqa: BLE001
                pass
        total = _num((cv.get("numbers4", {}) or {}).get("text"))
        date = actioned_at = None
        sv = cv.get("status7__1", {}) or {}
        if sv.get("value"):
            try:
                ca = _json.loads(sv["value"]).get("changed_at")
                if ca:
                    actioned_at = ca             # full ISO timestamp of the last status change
                    date = ca[:10]
            except Exception:  # noqa: BLE001
                pass
        parent = it.get("parent_item") or {}
        pcv, margin_live = {}, None
        for c in (parent.get("column_values") or []):
            if c.get("id") == "formula_mkn9918j":
                m = re.search(r"-?\d+(?:\.\d+)?", c.get("display_value") or "")
                margin_live = float(m.group()) if m else None
            else:
                pcv[c["id"]] = c.get("text")
        sid = (pcv.get("text_mm04tmac") or "").strip() or None
        agreed_cost = _num(pcv.get("numbers6"))
        to_us = _num(pcv.get("numbers48"))           # Monday '£ to us' (customer paid)
        # Whole-order invoiced total = sum of the order's per-invoice columns INV1..INV5
        # plus the extra numeric_mm511b9c, so the "Monday total" tile shows what has been
        # invoiced across ALL of the order's invoices, not just this single invoice.
        invoiced_parts = [
            _num(pcv.get(cid)) for cid in
            ("numeric_mm3dc5fs", "numeric_mm3dn836", "numeric_mm3d6jn5",
             "numeric_mm3d9t22", "numeric_mm3d31gp", "numeric_mm511b9c")
        ]
        inv_col_ids = ("numeric_mm3dc5fs", "numeric_mm3dn836", "numeric_mm3d6jn5",
                       "numeric_mm3d9t22", "numeric_mm3d31gp", "numeric_mm511b9c")
        inv_columns = {cid: _num(pcv.get(cid)) for cid in inv_col_ids}
        invoiced_parts = [inv_columns[c] for c in inv_col_ids if inv_columns[c] is not None]
        order_invoiced_total = round(sum(invoiced_parts), 2) if invoiced_parts else None
        return {
            "order_item_id": parent.get("id"),   # parent (Orders board) item id — for INV columns
            "inv_columns": inv_columns,           # {INV1..INV5,extra col id: value}
            "sub_id": it["id"], "invoice_no": it.get("name"), "total": total,
            "to_us": to_us, "order_invoiced_total": order_invoiced_total,
            "asset_id": asset_id, "file_name": file_name,
            "file_url": (cv.get("file_mm38gx3j", {}) or {}).get("text") or None,
            "order_no": pcv.get("text_mkv6z0nt") or parent.get("name"),
            # The Monday item NAME — carries the split-part suffix ("31824-2") that the base
            # order_no ("31824") drops. Used for DISPLAY so split parts are distinguishable; the
            # base order_no is still what dedup / sibling-matching / reconcile key on.
            "order_part": (parent.get("name") or "").strip() or None,
            "supplier": pcv.get("dropdown_mkyqdeqd"),
            "order_items": pcv.get("order_items0") or "",
            "branch": pcv.get("text1") or "",   # 'TO POST' → goods come in to our Derby office free
            "query_note": (cv.get("text_mm3gh2za", {}) or {}).get("text") or "",   # discrepancy reason
            "action_note": (cv.get("text_mm3gjrap", {}) or {}).get("text") or "",  # 'Queried…' = sent out
            "progress": (cv.get("long_text_mm8jcvz3", {}) or {}).get("text") or "",  # running progress notes
            "invoice_date": (cv.get("date_mm3d1ear", {}) or {}).get("text") or "",
            "order_margin_live": margin_live,
            "agreed_cost": agreed_cost,
            "shopify_order_id": sid,
            "order_url": f"https://{store}/admin/orders/{sid}" if (store and sid) else None,
            "supplier_email": (pcv.get("email") or "").strip() or None,
            "status": sv.get("text"), "date": date, "actioned_at": actioned_at,
            "n_invoices": len(parent.get("subitems") or []),   # invoices/CNs on this order
            "created": (it.get("created_at") or "")[:10],      # date the invoice was logged
        }

    out, page_size = [], min(limit, 500)
    r = requests.post(MONDAY_API, json={"query": first_q,
                      "variables": {"board": [str(SUBITEMS_BOARD_ID)], "limit": page_size}},
                      headers=headers, timeout=60)
    r.raise_for_status()
    payload = r.json()
    if "errors" in payload:
        raise RuntimeError(f"Monday API error: {payload['errors']}")
    boards = payload.get("data", {}).get("boards", [])
    page = boards[0]["items_page"] if boards else {"items": [], "cursor": None}
    out.extend(_parse(it) for it in page.get("items", []))
    cursor, pages = page.get("cursor"), 1
    while cursor and len(out) < limit and pages < 15:    # follow pagination → ALL of them
        r = requests.post(MONDAY_API, json={"query": next_q,
                          "variables": {"c": cursor, "limit": page_size}},
                          headers=headers, timeout=60)
        r.raise_for_status()
        payload = r.json()
        if "errors" in payload:
            break
        np = (payload.get("data") or {}).get("next_items_page") or {}
        out.extend(_parse(it) for it in np.get("items", []))
        cursor = np.get("cursor")
        pages += 1
    return {"invoices": out[:limit], "more": bool(cursor)}


def fetch_invoice_by_sub_id(sub_id, token: str | None = None) -> dict | None:
    """Fetch ONE invoice/credit-note subitem directly by its Monday item id, with the same enrichment
    fetch_invoices_by_status gives each row (supplier, Shopify order id, order margin, totals, PDF asset,
    etc.). Returns the parsed dict, or None if the id doesn't exist. Status-agnostic — unlike the list
    fetch it finds the subitem whatever its Payment Status and however large the queue, so the invoice
    checker can never 404 on an invoice the user can see. Raises on token/API failure."""
    import json as _json
    import re
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")
    sid_s = str(sub_id).strip()
    if not sid_s:
        return None
    store = get_secret("SHOPIFY_STORE")
    headers = {"Authorization": token, "API-Version": "2024-10"}
    item_fields = """
            id name created_at
            column_values(ids: ["file_mm38gx3j", "numbers4", "status7__1",
              "text_mm3gh2za", "text_mm3gjrap", "date_mm3d1ear", "long_text_mm8jcvz3"]) { id value text }
            parent_item { id name subitems { id }
              column_values(ids: ["text_mkv6z0nt", "dropdown_mkyqdeqd", "order_items0",
                "text1", "text_mm04tmac", "email", "numbers6", "numbers48", "formula_mkn9918j",
                "numeric_mm3dc5fs", "numeric_mm3dn836", "numeric_mm3d6jn5",
                "numeric_mm3d9t22", "numeric_mm3d31gp", "numeric_mm511b9c"]) {
                id text ... on FormulaValue { display_value } } }
    """
    q = "query ($ids: [ID!]) { items(ids: $ids) { %s } }" % item_fields

    def _num(v):
        if v in (None, ""):
            return None
        s = re.sub(r"[^0-9.\-]", "", str(v))
        try:
            return float(s) if s not in ("", "-", ".", "-.") else None
        except (TypeError, ValueError):
            return None

    r = requests.post(MONDAY_API, json={"query": q, "variables": {"ids": [sid_s]}},
                      headers=headers, timeout=60)
    r.raise_for_status()
    payload = r.json()
    if "errors" in payload:
        raise RuntimeError(f"Monday API error: {payload['errors']}")
    items = (payload.get("data") or {}).get("items") or []
    if not items:
        return None
    it = items[0]
    cv = {c["id"]: c for c in it.get("column_values", [])}
    asset_id = file_name = None
    fv = cv.get("file_mm38gx3j", {}) or {}
    if fv.get("value"):
        try:
            files = _json.loads(fv["value"]).get("files", [])
            if files:
                asset_id, file_name = files[0].get("assetId"), files[0].get("name")
        except Exception:  # noqa: BLE001
            pass
    total = _num((cv.get("numbers4", {}) or {}).get("text"))
    date = actioned_at = None
    sv = cv.get("status7__1", {}) or {}
    if sv.get("value"):
        try:
            ca = _json.loads(sv["value"]).get("changed_at")
            if ca:
                actioned_at = ca
                date = ca[:10]
        except Exception:  # noqa: BLE001
            pass
    parent = it.get("parent_item") or {}
    pcv, margin_live = {}, None
    for c in (parent.get("column_values") or []):
        if c.get("id") == "formula_mkn9918j":
            m = re.search(r"-?\d+(?:\.\d+)?", c.get("display_value") or "")
            margin_live = float(m.group()) if m else None
        else:
            pcv[c["id"]] = c.get("text")
    sid = (pcv.get("text_mm04tmac") or "").strip() or None
    agreed_cost = _num(pcv.get("numbers6"))
    to_us = _num(pcv.get("numbers48"))
    inv_col_ids = ("numeric_mm3dc5fs", "numeric_mm3dn836", "numeric_mm3d6jn5",
                   "numeric_mm3d9t22", "numeric_mm3d31gp", "numeric_mm511b9c")
    inv_columns = {cid: _num(pcv.get(cid)) for cid in inv_col_ids}
    invoiced_parts = [inv_columns[c] for c in inv_col_ids if inv_columns[c] is not None]
    order_invoiced_total = round(sum(invoiced_parts), 2) if invoiced_parts else None
    return {
        "order_item_id": parent.get("id"),
        "inv_columns": inv_columns,
        "sub_id": it["id"], "invoice_no": it.get("name"), "total": total,
        "to_us": to_us, "order_invoiced_total": order_invoiced_total,
        "asset_id": asset_id, "file_name": file_name,
        "file_url": (cv.get("file_mm38gx3j", {}) or {}).get("text") or None,
        "order_no": pcv.get("text_mkv6z0nt") or parent.get("name"),
        "order_part": (parent.get("name") or "").strip() or None,
        "supplier": pcv.get("dropdown_mkyqdeqd"),
        "order_items": pcv.get("order_items0") or "",
        "branch": pcv.get("text1") or "",   # 'TO POST' → goods come in to our Derby office free
        "query_note": (cv.get("text_mm3gh2za", {}) or {}).get("text") or "",
        "action_note": (cv.get("text_mm3gjrap", {}) or {}).get("text") or "",
        "progress": (cv.get("long_text_mm8jcvz3", {}) or {}).get("text") or "",
        "invoice_date": (cv.get("date_mm3d1ear", {}) or {}).get("text") or "",
        "order_margin_live": margin_live,
        "agreed_cost": agreed_cost,
        "shopify_order_id": sid,
        "order_url": f"https://{store}/admin/orders/{sid}" if (store and sid) else None,
        "supplier_email": (pcv.get("email") or "").strip() or None,
        "status": sv.get("text"), "date": date, "actioned_at": actioned_at,
        "n_invoices": len(parent.get("subitems") or []),
        "created": (it.get("created_at") or "")[:10],
    }


def fetch_finance_orders(token: str | None = None, group_keywords=("paid",),
                         page_size: int = 500, max_pages: int = 30) -> dict:
    """Every order in the Orders board's 'Paid & Delivered' group(s), for the Finance
    view. Returns {orders:[{id, order_no, supplier, margin, agreed_cost, order_items,
    shopify_order_id, created, month, has_invoice, group}], groups:[titles used],
    all_groups:{id:title}, more:bool}. margin is the live order margin % (or None).
    Groups are matched by title keyword so we don't hardcode a fragile group id."""
    import re
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")
    headers = {"Authorization": token, "API-Version": "2024-10"}
    all_groups = fetch_group_names(ORDERS_BOARD_ID, token)
    target_ids = [gid for gid, t in all_groups.items()
                  if any(k in (t or "").lower() for k in group_keywords)]
    if not target_ids:
        return {"orders": [], "groups": [], "all_groups": all_groups, "more": False}

    item_fields = """
        id name created_at group { title }
        subitems { id }
        column_values(ids: ["dropdown_mkyqdeqd", "order_items0", "numbers6",
            "formula_mkn9918j", "text_mkv6z0nt", "text_mm04tmac"]) {
            id text ... on FormulaValue { display_value } }
    """
    first_q = ("query ($board:[ID!], $grp:[String!], $limit:Int!) { boards(ids:$board) { "
               "groups(ids:$grp) { title items_page(limit:$limit) { cursor items { %s } } } } }"
               % item_fields)
    next_q = ("query ($c:String!, $limit:Int!) { next_items_page(cursor:$c, limit:$limit) "
              "{ cursor items { %s } } }" % item_fields)

    def _parse(it):
        pcv, margin = {}, None
        for c in (it.get("column_values") or []):
            if c.get("id") == "formula_mkn9918j":
                m = re.search(r"-?\d+(?:\.\d+)?", c.get("display_value") or "")
                margin = float(m.group()) if m else None
            else:
                pcv[c["id"]] = c.get("text")
        try:
            cost = float(pcv.get("numbers6"))
        except (TypeError, ValueError):
            cost = None
        created = (it.get("created_at") or "")[:10]
        return {
            "id": it["id"], "name": it.get("name"),
            "order_no": (pcv.get("text_mkv6z0nt") or it.get("name") or "").strip(),
            "supplier": (pcv.get("dropdown_mkyqdeqd") or "").strip() or None,
            "margin": margin, "agreed_cost": cost,
            "order_items": pcv.get("order_items0") or "",
            "shopify_order_id": (pcv.get("text_mm04tmac") or "").strip() or None,
            "created": created, "month": created[:7] if created else None,
            "has_invoice": bool(it.get("subitems")),
            "group": (it.get("group") or {}).get("title"),
        }

    orders, used_titles, cursors = [], [], []
    r = requests.post(MONDAY_API, json={"query": first_q, "variables": {
        "board": [str(ORDERS_BOARD_ID)], "grp": target_ids, "limit": page_size}},
        headers=headers, timeout=60)
    r.raise_for_status()
    payload = r.json()
    if "errors" in payload:
        raise RuntimeError(f"Monday API error: {payload['errors']}")
    boards = (payload.get("data") or {}).get("boards") or []
    for g in (boards[0].get("groups", []) if boards else []):
        used_titles.append(g.get("title"))
        ip = g.get("items_page") or {}
        orders.extend(_parse(it) for it in ip.get("items", []))
        if ip.get("cursor"):
            cursors.append(ip["cursor"])

    pages = 1
    while cursors and pages < max_pages:
        c = cursors.pop(0)
        r = requests.post(MONDAY_API, json={"query": next_q,
                          "variables": {"c": c, "limit": page_size}}, headers=headers, timeout=60)
        r.raise_for_status()
        payload = r.json()
        if "errors" in payload:
            break
        np = (payload.get("data") or {}).get("next_items_page") or {}
        orders.extend(_parse(it) for it in np.get("items", []))
        if np.get("cursor"):
            cursors.append(np["cursor"])
        pages += 1
    return {"orders": orders, "groups": used_titles, "all_groups": all_groups,
            "more": bool(cursors)}


def fetch_invoice_count(label_ids, cap: int = 2000, token: str | None = None) -> dict:
    """Fast id-only count of subitems at the given Payment-Status labels (no parent
    data). Returns {count, more}. Much lighter than fetch_invoices_by_status."""
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")
    headers = {"Authorization": token, "API-Version": "2024-10"}
    vals = ", ".join(str(int(i)) for i in label_ids)
    first_q = ("query ($board: [ID!], $limit: Int!) { boards(ids: $board) { "
               'items_page(limit: $limit, query_params: {rules: [{column_id: "status7__1", '
               "compare_value: [%s], operator: any_of}]}) { cursor items { id } } } }" % vals)
    next_q = ("query ($c: String!, $limit: Int!) { next_items_page(cursor: $c, limit: $limit) "
              "{ cursor items { id } } }")
    n, page_size = 0, 500
    r = requests.post(MONDAY_API, json={"query": first_q,
                      "variables": {"board": [str(SUBITEMS_BOARD_ID)], "limit": page_size}},
                      headers=headers, timeout=30)
    r.raise_for_status()
    payload = r.json()
    if "errors" in payload:
        raise RuntimeError(f"Monday API error: {payload['errors']}")
    boards = payload.get("data", {}).get("boards", [])
    page = boards[0]["items_page"] if boards else {"items": [], "cursor": None}
    n += len(page.get("items", []))
    cursor, pages = page.get("cursor"), 1
    while cursor and n < cap and pages < 8:
        r = requests.post(MONDAY_API, json={"query": next_q,
                          "variables": {"c": cursor, "limit": page_size}},
                          headers=headers, timeout=30)
        r.raise_for_status()
        payload = r.json()
        if "errors" in payload:
            break
        np = (payload.get("data") or {}).get("next_items_page") or {}
        n += len(np.get("items", []))
        cursor = np.get("cursor")
        pages += 1
    return {"count": n, "more": bool(cursor)}


def _to_recipients(to_email: str) -> list:
    """Split a 'a@x, b@y; c@z' recipient string into Graph toRecipients (dedup, order-kept)."""
    import re as _re
    seen, out = set(), []
    for addr in _re.split(r"[;,]", to_email or ""):
        addr = addr.strip()
        if addr and addr.lower() not in seen:
            seen.add(addr.lower())
            out.append({"emailAddress": {"address": addr}})
    return out


def send_supplier_email(mailbox: str, to_email: str, subject: str, body: str,
                        pdf_url: str | None = None, pdf_name: str = "invoice.pdf",
                        pdf_bytes: bytes | None = None, token: str | None = None) -> bool:
    """Send an email from `mailbox` to to_email (optionally attaching a PDF — either raw
    pdf_bytes or one fetched from pdf_url). Sends immediately and saves to Sent Items.
    Needs Mail.Send. Raises."""
    import base64
    token = token or ms_token()
    if not (to_email or "").strip():
        raise RuntimeError("No recipient email address.")
    msg = {"subject": subject, "body": {"contentType": "Text", "content": body},
           "toRecipients": _to_recipients(to_email)}
    if pdf_bytes:
        msg["attachments"] = [{
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": pdf_name, "contentType": "application/pdf",
            "contentBytes": base64.b64encode(pdf_bytes).decode()}]
    elif pdf_url:
        # Best-effort attachment: if the PDF can't be fetched (expired link, auth),
        # still send the email rather than failing the whole chase.
        try:
            pdf = requests.get(pdf_url, timeout=40)
            pdf.raise_for_status()
            msg["attachments"] = [{
                "@odata.type": "#microsoft.graph.fileAttachment",
                "name": pdf_name, "contentType": "application/pdf",
                "contentBytes": base64.b64encode(pdf.content).decode(),
            }]
        except Exception:  # noqa: BLE001
            pass
    r = requests.post(
        f"{GRAPH}/users/{mailbox}/sendMail",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json={"message": msg, "saveToSentItems": True}, timeout=45,
    )
    r.raise_for_status()
    return True


def send_html_email(mailbox: str, to_email: str, subject: str, html: str,
                    reply_to: str | None = None, token: str | None = None,
                    inline_images: list | None = None) -> bool:
    """Send an HTML email from `mailbox` (saved to Sent Items), with an optional reply-to. Used for
    customer review-request emails. Needs Mail.Send. Raises on failure.

    `inline_images`: list of {cid, name, contentType, content_b64} embedded INLINE (isInline) so they
    display on mobile without 'load remote images'. Reference them in the HTML as src="cid:<cid>"."""
    token = token or ms_token()
    if not (to_email or "").strip():
        raise RuntimeError("No recipient email address.")
    msg = {"subject": subject, "body": {"contentType": "HTML", "content": html},
           "toRecipients": _to_recipients(to_email)}
    if reply_to:
        msg["replyTo"] = _to_recipients(reply_to)
    if inline_images:
        msg["attachments"] = [{
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": im["name"], "contentType": im["contentType"],
            "contentBytes": im["content_b64"], "isInline": True, "contentId": im["cid"],
        } for im in inline_images]
    r = requests.post(
        f"{GRAPH}/users/{mailbox}/sendMail",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json={"message": msg, "saveToSentItems": True}, timeout=45,
    )
    r.raise_for_status()
    return True


def create_supplier_draft(mailbox: str, to_email: str, subject: str, body: str,
                          pdf_url: str | None = None, pdf_name: str = "invoice.pdf",
                          pdf_bytes: bytes | None = None, token: str | None = None) -> str | None:
    """Create a DRAFT email in `mailbox` (lands in Drafts, addressed to to_email, PDF
    attached — either raw pdf_bytes or fetched from pdf_url). The user reviews it in Outlook
    and presses send. Uses Mail.ReadWrite — which works where sendMail's Mail.Send is blocked —
    and keeps a human in the loop before anything reaches a supplier. Returns the draft's
    webLink. Raises on failure."""
    import base64
    token = token or ms_token()
    if not (to_email or "").strip():
        raise RuntimeError("No recipient email address.")
    msg = {"subject": subject, "body": {"contentType": "Text", "content": body},
           "toRecipients": _to_recipients(to_email)}
    if pdf_bytes:
        msg["attachments"] = [{
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": pdf_name, "contentType": "application/pdf",
            "contentBytes": base64.b64encode(pdf_bytes).decode()}]
    elif pdf_url:
        try:  # best-effort attach — don't lose the draft over a bad PDF link
            pdf = requests.get(pdf_url, timeout=40)
            pdf.raise_for_status()
            msg["attachments"] = [{
                "@odata.type": "#microsoft.graph.fileAttachment",
                "name": pdf_name, "contentType": "application/pdf",
                "contentBytes": base64.b64encode(pdf.content).decode(),
            }]
        except Exception:  # noqa: BLE001
            pass
    r = requests.post(
        f"{GRAPH}/users/{mailbox}/messages",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json=msg, timeout=45,
    )
    r.raise_for_status()
    return r.json().get("webLink")


# ---- TSO house-style supplier email (direct send, with Daniela's signature) -------------------
_TSO_ORANGE = "#ED6A1C"


def _tso_logo_b64():
    """The TSO logo as base64 (for an inline email-signature image), or None if the file isn't found."""
    import base64
    for rel in ("assets/tso-logo.png", "order_processing/tso-logo.png"):
        fp = os.path.join(os.path.dirname(os.path.abspath(__file__)), rel)
        try:
            if os.path.exists(fp):
                with open(fp, "rb") as f:
                    return base64.b64encode(f.read()).decode()
        except Exception:  # noqa: BLE001
            return None
    return None


def tso_signature_html():
    """(html, inline_images) — Daniela's TSO email signature. Graph sendMail does NOT apply the Outlook
    client signature, so supplier emails sent direct must carry it in the body. No internal tool names."""
    b64 = _tso_logo_b64()
    logo = (f'<img src="cid:tsologo" width="160" alt="Trade Superstore Online" '
            'style="display:block;border:0;margin:0 0 10px">' if b64 else
            f'<div style="font-weight:800;color:{_TSO_ORANGE};font-size:16px;letter-spacing:.5px;'
            'margin-bottom:6px">TRADE SUPERSTORE ONLINE</div>')
    html = (
        f'<div style="margin-top:24px;border-top:3px solid {_TSO_ORANGE};padding-top:12px;'
        'font-family:Arial,Helvetica,sans-serif;color:#2b2b2b;font-size:13px;line-height:1.5">'
        f'{logo}'
        '<div style="font-weight:700;font-size:15px;color:#141414">Daniela Ivanova</div>'
        f'<div style="color:{_TSO_ORANGE};font-weight:600;margin-bottom:6px">Operations Manager</div>'
        '<div>T: <a href="tel:+443330909217" style="color:#2b2b2b;text-decoration:none">0333 090 9217</a></div>'
        f'<div>E: <a href="mailto:hello@tradesuperstoreonline.co.uk" style="color:{_TSO_ORANGE};'
        'text-decoration:none">hello@tradesuperstoreonline.co.uk</a></div>'
        f'<div>W: <a href="https://www.tradesuperstoreonline.co.uk" style="color:{_TSO_ORANGE};'
        'text-decoration:none">www.tradesuperstoreonline.co.uk</a></div>'
        '<div style="margin-top:8px;color:#8a8a8a;font-size:11px">TSO UK Ltd &middot; Unit 8, Tomlinson '
        'Industrial Estate, Alfreton Rd, Derby, DE21 4ED<br>Registered in England No. 13733637</div>'
        '</div>')
    imgs = ([{"cid": "tsologo", "name": "tso-logo.png", "contentType": "image/png",
              "content_b64": b64}] if b64 else [])
    return html, imgs


def _email_wrap(inner_html: str) -> str:
    return ('<html><body style="margin:0;padding:0;background:#ffffff"><div style="max-width:620px;'
            'margin:0 auto;padding:6px 2px;font-family:Arial,Helvetica,sans-serif;color:#2b2b2b;'
            'font-size:14px;line-height:1.6">' + inner_html + '</div></body></html>')


def send_supplier_message(mailbox: str, to_email: str, subject: str, body_html: str,
                          pdf_bytes: bytes | None = None, pdf_url: str | None = None,
                          pdf_name: str = "document.pdf", draft: bool = False,
                          token: str | None = None):
    """Send (or DRAFT) a supplier email in TSO house style: `body_html` is the message body; Daniela's
    signature (with the logo inline) is appended automatically and NO internal tool name appears.
    Direct send saves to Sent; draft lands in Drafts. Returns True when sent, or the draft's webLink
    when draft=True. Raises on failure."""
    import base64
    token = token or ms_token()
    if not (to_email or "").strip():
        raise RuntimeError("No recipient email address.")
    sig_html, sig_imgs = tso_signature_html()
    html = _email_wrap(body_html + sig_html)
    pdf = pdf_bytes
    if pdf is None and pdf_url:
        try:
            rr = requests.get(pdf_url, timeout=40)
            rr.raise_for_status()
            pdf = rr.content
        except Exception:  # noqa: BLE001 — don't lose the email over a bad PDF link
            pdf = None
    atts = []
    if pdf:
        atts.append({"@odata.type": "#microsoft.graph.fileAttachment", "name": pdf_name,
                     "contentType": "application/pdf", "contentBytes": base64.b64encode(pdf).decode()})
    for im in sig_imgs:
        atts.append({"@odata.type": "#microsoft.graph.fileAttachment", "name": im["name"],
                     "contentType": im["contentType"], "contentBytes": im["content_b64"],
                     "isInline": True, "contentId": im["cid"]})
    msg = {"subject": subject, "body": {"contentType": "HTML", "content": html},
           "toRecipients": _to_recipients(to_email)}
    if atts:
        msg["attachments"] = atts
    if draft:
        r = requests.post(f"{GRAPH}/users/{mailbox}/messages",
                          headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                          json=msg, timeout=45)
        r.raise_for_status()
        return r.json().get("webLink")
    r = requests.post(f"{GRAPH}/users/{mailbox}/sendMail",
                      headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                      json={"message": msg, "saveToSentItems": True}, timeout=45)
    r.raise_for_status()
    return True


def fetch_quote_emails(mailbox: str, folder_name: str, limit: int = 200,
                       token: str | None = None, days: int = 14) -> list:
    """Full messages in a folder for quoting: [{id, subject, from, from_name,
    received, preview, body}]. body is plain text (HTML stripped).

    Fetches EVERY message received in the last `days` days (paginating through
    @odata.nextLink), newest first, capped at `limit` as a safety valve. This is
    a date WINDOW, not a bare top-N: a busy folder no longer buries older requests
    off the bottom of the list (that used to drop e.g. 3-day-old quotes once 25+
    newer emails arrived)."""
    import re as _re
    from datetime import datetime, timedelta, timezone
    token = token or ms_token()
    f = _find_folder(mailbox, folder_name, token)
    if not f:
        return []
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    url = f"{GRAPH}/users/{mailbox}/mailFolders/{f['id']}/messages"
    params = {"$top": "50", "$orderby": "receivedDateTime desc",
              "$filter": f"receivedDateTime ge {cutoff}",
              "$select": "subject,from,receivedDateTime,bodyPreview,body,categories,"
                         "isRead,hasAttachments"}
    messages, guard = [], 0
    while url and len(messages) < limit and guard < 40:
        guard += 1
        r = requests.get(url, headers={"Authorization": f"Bearer {token}"},
                         params=params if guard == 1 else None, timeout=30)
        r.raise_for_status()
        payload = r.json()
        messages.extend(payload.get("value", []))
        url = payload.get("@odata.nextLink")          # already carries the query params
    out = []
    for m in messages[:limit]:
        body = m.get("body") or {}
        content = body.get("content") or m.get("bodyPreview") or ""
        if body.get("contentType") == "html":
            content = _re.sub(r"<[^>]+>", " ", content)
        content = _re.sub(r"\s+", " ", content).strip()
        ea = ((m.get("from") or {}).get("emailAddress") or {})
        out.append({"id": m.get("id"), "subject": m.get("subject") or "(no subject)",
                    "from": ea.get("address"), "from_name": ea.get("name"),
                    "conversationId": m.get("conversationId"),
                    "received": (m.get("receivedDateTime") or "")[:10],
                    "categories": m.get("categories") or [],
                    "isRead": bool(m.get("isRead")),
                    "hasAttachments": bool(m.get("hasAttachments")),
                    "preview": (m.get("bodyPreview") or "").strip()[:200],
                    "body": content[:6000]})
    return out


def fetch_message_attachments(mailbox: str, message_id: str, token: str | None = None,
                              max_items: int = 6, max_bytes: int = 10_000_000) -> list:
    """Return a message's image/PDF attachments (inline or file) as blocks ready for the
    Anthropic vision API: [{media_type, data(base64), name}]. Used so the quoter can read a
    photo, a drawing, or a basket screenshot the customer attached, not just the email text.
    Skips anything that isn't an image or PDF and anything over max_bytes. Skips tiny INLINE
    images (email-signature logos), and puts the DRAWINGS first (PDFs, then largest) so the
    real content is never crowded out by leftover signature graphics."""
    token = token or ms_token()
    r = requests.get(
        f"{GRAPH}/users/{mailbox}/messages/{message_id}/attachments",
        headers={"Authorization": f"Bearer {token}"},
        params={"$select": "name,contentType,size,contentBytes,isInline,@odata.type"},
        timeout=45,
    )
    r.raise_for_status()
    ok = {"image/jpeg", "image/png", "image/gif", "image/webp", "application/pdf"}
    cands = []
    for a in r.json().get("value", []):
        ctype = (a.get("contentType") or "").split(";")[0].strip().lower()
        data = a.get("contentBytes")
        size = a.get("size") or 0
        if not data or ctype not in ok or size > max_bytes:
            continue
        # Email-signature logos ride along as small INLINE images — skip them so they don't
        # eat a slot (or add noise) ahead of the actual drawing/photo.
        if a.get("isInline") and ctype.startswith("image/") and size < 50_000:
            continue
        cands.append({"media_type": ctype, "data": data, "name": a.get("name") or "attachment",
                      "_pdf": ctype == "application/pdf", "_size": size})
    # Drawings first: PDFs before images, then largest first (a full drawing over a thumbnail).
    cands.sort(key=lambda c: (not c["_pdf"], -c["_size"]))
    return [{"media_type": c["media_type"], "data": c["data"], "name": c["name"]}
            for c in cands[:max_items]]


def tag_message(mailbox: str, message_id: str, add_categories=None, mark_read=None,
                token: str | None = None) -> list | None:
    """Stamp an Outlook message with categories (merged with existing) and/or mark it
    read — used to record quote progress durably in the mailbox. Needs Mail.ReadWrite.
    Returns the message's categories after the update."""
    token = token or ms_token()
    patch = {}
    if add_categories:
        g = requests.get(f"{GRAPH}/users/{mailbox}/messages/{message_id}",
                         headers={"Authorization": f"Bearer {token}"},
                         params={"$select": "categories"}, timeout=20)
        g.raise_for_status()
        cur = g.json().get("categories") or []
        patch["categories"] = list(dict.fromkeys([*cur, *add_categories]))
    if mark_read is not None:
        patch["isRead"] = bool(mark_read)
    if not patch:
        return None
    r = requests.patch(f"{GRAPH}/users/{mailbox}/messages/{message_id}",
                       headers={"Authorization": f"Bearer {token}",
                                "Content-Type": "application/json"},
                       json=patch, timeout=20)
    r.raise_for_status()
    return patch.get("categories")


def fetch_conversation(mailbox: str, conversation_id: str, token: str | None = None,
                       limit: int = 25) -> list:
    """All messages in a conversation thread (across folders), oldest first, as
    [{from, from_name, received, body}] with HTML stripped. For quote context."""
    import re as _re
    if not conversation_id:
        return []
    token = token or ms_token()
    cid = conversation_id.replace("'", "''")
    r = requests.get(
        f"{GRAPH}/users/{mailbox}/messages",
        headers={"Authorization": f"Bearer {token}"},
        params={"$filter": f"conversationId eq '{cid}'", "$top": str(limit),
                "$select": "subject,from,receivedDateTime,body,bodyPreview"},
        timeout=30,
    )
    r.raise_for_status()
    out = []
    for m in r.json().get("value", []):
        body = m.get("body") or {}
        content = body.get("content") or m.get("bodyPreview") or ""
        if body.get("contentType") == "html":
            content = _re.sub(r"<[^>]+>", " ", content)
        content = _re.sub(r"\s+", " ", content).strip()
        ea = ((m.get("from") or {}).get("emailAddress") or {})
        out.append({"from": ea.get("address"), "from_name": ea.get("name"),
                    "received": (m.get("receivedDateTime") or "")[:16].replace("T", " "),
                    "body": content[:3000]})
    out.sort(key=lambda x: x["received"])
    return out


def compose_customer_email(context: str, kind: str, data: dict) -> str:
    """AI writes a polished, customer-facing email body (plain text, ready to review
    and send). kind='quote' presents priced items; kind='clarify' asks for missing
    details. 'context' is the conversation thread so the email stays relevant.
    Raises if no ANTHROPIC_API_KEY (caller falls back to a template)."""
    key = get_secret("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("No ANTHROPIC_API_KEY configured")
    name = (data.get("customer_name") or "").strip()
    greet = f"the customer by first name ('{name}')" if name else "the customer with 'Hello'"
    # Standard note for every quote/clarify email: stock + delivery vary by postcode.
    delivery_note = (data.get("delivery_note") or
                     "Please note that delivery charges can vary depending on the delivery "
                     "postcode — let us know your postcode and we'll confirm the delivery cost.")
    if kind == "quote":
        facts = ("QUOTED ITEMS (use these EXACT prices and figures, never change a number):\n"
                 + "\n".join(f"- {l['qty']} x {l['title']} @ GBP {l['unit']:.2f} "
                             f"= GBP {l['line']:.2f}" for l in data["lines"])
                 + f"\nTotal (ex-VAT): GBP {data['total']:.2f}")
        if data.get("ref"):
            facts += f"\nQuote reference: {data['ref']}"
        cav = [c for c in (data.get("caveats") or []) if c and str(c).strip()]
        if cav:
            facts += ("\n\nASSUMPTIONS / THINGS FOR THE CUSTOMER TO CHECK (mention these clearly):\n"
                      + "\n".join(f"- {c}" for c in cav))
        facts += "\n\nINCLUDE THIS NOTE (reword naturally): " + delivery_note
        prov = bool(data.get("provisional"))
        task = (
            "Write a warm, professional email presenting this quote. Acknowledge their enquiry "
            "using the conversation for context. "
            "ALWAYS include a short, clearly-labelled explanation of WHAT THE QUOTE IS BASED ON — "
            "the products, the quantities, and any areas or assumptions used to work it out — so "
            "the customer can see how we got there. Present the items and prices as a clear "
            "bulleted list and state the total. Note prices exclude VAT. "
            "Do NOT include or mention any online payment/quote link. "
            "Include the stock/delivery-by-postcode note near the end. "
            "Then ALWAYS ask the customer to check the quote over and confirm everything is "
            "correct, and to let us know if anything needs amending or adding. If any assumptions "
            "or things-to-check are listed, spell them out kindly — and where trims or accessories "
            "were not specified, explicitly ask them to tell us if they need any so we can include "
            "them. "
            + ("Make clear this is based on the information provided so far, that some details may "
               "still need confirming, and that the final figure could change once we have "
               "everything. " if prov else "")
            + "Offer to help with anything else.")
    else:
        facts = ("DETAILS WE STILL NEED BEFORE WE CAN QUOTE:\n"
                 + "\n".join(f"- {q}" for q in (data.get("questions") or [])))
        sugg = [s for s in (data.get("suggestions") or []) if s and str(s).strip()]
        if sugg:
            facts += ("\n\nPRODUCTS FROM OUR RANGE THAT MAY MATCH WHAT THEY DESCRIBED (offer these "
                      "as suggestions to confirm):\n" + "\n".join(f"- {s}" for s in sugg))
        disc = (data.get("discount_note") or "").strip()
        if disc:
            facts += ("\n\nTRADE-DISCOUNT NOTE (the customer asked about a discount — open with "
                      "this, reworded naturally, and do NOT quote a specific discount %): " + disc)
        facts += "\n\nINCLUDE THIS NOTE (reword naturally): " + delivery_note
        att = ("\n\nATTACHMENTS: the customer sent one or more drawings/plans/photos or a spec. "
               "Open by acknowledging specifically that we've reviewed what they sent"
               + (f" for their {data.get('product_range')} enquiry" if data.get("product_range") else "")
               + ", and be HONEST: explain that to prepare an accurate quote/take-off we need the "
               "exact measurements the questions below ask for (the drawings don't give us enough to "
               "measure from reliably). Do NOT pretend we can price it without them, and do NOT ask "
               "for anything the drawings already make clear." if data.get("had_attachments") else "")
        facts += att
        task = ("Write a warm, professional email asking the customer for the missing details so "
                "we can prepare their quote. Acknowledge their enquiry / our previous messages "
                "using the conversation for context. "
                + ("If an ATTACHMENTS note is provided, open exactly as it instructs — thank them for "
                   "the drawings/details, confirm we've looked at them, and honestly explain we need "
                   "the measurements below to quote accurately. " if data.get("had_attachments") else "")
                + ("If a trade-discount note is provided, lead with it warmly (we may be able to "
                   "offer a discount depending on product, quantity and order size) WITHOUT "
                   "committing to a figure. " if disc else "")
                + "Ask the questions politely as a short "
                "bulleted list. If suggested products from our range are listed, mention them as "
                "options and ask the customer to confirm which they'd like. Do NOT restate "
                "measurements or information they already gave. Include the stock/delivery-by-"
                "postcode note. Do NOT include any online payment/quote link.")
    prompt = (
        "You write on behalf of Trade Superstore Online, a UK building-supplies retailer. "
        "British English, warm and professional, concise. Address " + greet + ". " + task + "\n"
        "Structure it as a proper email: a greeting line, a short opening sentence, the body "
        "(use '- ' for any bulleted list), a courteous closing line, then the sign-off exactly:\n"
        "Kind regards,\nTrade Superstore Online\n"
        "Write PLAIN TEXT only. Do NOT use any markdown formatting whatsoever: no ** or __ for "
        "bold, no * or _ for italics, no # headings, no backticks. If you want to emphasise a "
        "heading or label, just write it in plain words (e.g. 'What this quote is based on:'). "
        "NEVER offer, mention, hint at, or invite the customer to ask about clearance, surplus, "
        "roll-end, ex-display, seconds, off-cut or discontinued/discounted stock — we do not "
        "promote those and that stock is not reliably available. If you mention price flexibility "
        "at all, keep it general (we'll do our best on price) and never tie it to clearance stock. "
        "NEVER tell the customer we're unsure whether we stock an item, that we'll 'check/verify "
        "availability', or that stock 'depends on' anything — we confirm availability ourselves "
        "before sending, so write as if the items are available. STOCK AVAILABILITY DOES NOT "
        "depend on the postcode; only the DELIVERY CHARGE varies by postcode — never say stock "
        "varies by area. NEVER offer or mention installation/fitting services EXCEPT for external "
        "windows and doors bought from us — for anything else we are supply-only, so do not raise "
        "installation at all. "
        "NEVER describe our own company or its situation (do NOT write things like 'as a growing "
        "business', 'as a small business', 'as a family firm' etc.) — just help the customer. "
        "NEVER ask the customer to confirm a quantity, unit, size, colour or code they have already "
        "given, to confirm which product/colour they want when they've already named one, or to "
        "re-send a drawing/plan/photo they've already attached — treat stated details and attachments "
        "as final. NEVER mention, offer, or ask about supplying MSDS / "
        "safety data sheets / spec or data sheets / certificates / declarations of performance or any "
        "other documentation — those are sent as standard once an order is fulfilled, so they are not "
        "part of the quote and must not be raised. "
        "Return ONLY the email body text - no subject line, no notes, no preamble.\n\n"
        "CONVERSATION SO FAR (most recent last):\n" + (context or "(no prior messages)")[:5000]
        + "\n\n" + facts
    )
    r = requests.post(
        ANTHROPIC_API,
        headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
        json={"model": SENTIMENT_MODEL, "max_tokens": 900,
              "messages": [{"role": "user", "content": prompt}]},
        timeout=60,
    )
    r.raise_for_status()
    return strip_markdown(r.json()["content"][0]["text"].strip())


def strip_markdown(text: str) -> str:
    """Remove markdown formatting markers so a body composed by the AI reads as clean
    plain text in an Outlook draft (which shows literal ** / __ / # otherwise). Keeps
    '- ' bullets and the words themselves; only strips the emphasis/heading syntax."""
    import re
    if not text:
        return text
    t = text
    # Bold/italic: **x** __x__ *x* _x_  -> x  (run bold first, then single)
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", t, flags=re.S)
    t = re.sub(r"__(.+?)__", r"\1", t, flags=re.S)
    t = re.sub(r"(?<!\w)\*(?!\s)(.+?)(?<!\s)\*(?!\w)", r"\1", t, flags=re.S)
    t = re.sub(r"(?<!\w)_(?!\s)(.+?)(?<!\s)_(?!\w)", r"\1", t, flags=re.S)
    # Any stray leftover bold markers
    t = t.replace("**", "").replace("__", "")
    # Headings: leading #'s on a line
    t = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", t)
    # Inline code backticks
    t = t.replace("`", "")
    return t


def extract_quote_items(email_text: str, attachments: list | None = None) -> dict:
    """AI reads a quote-request email/thread and returns one object used for BOTH the
    overview table and the quote build: {customer_name, can_quote, items:[{description,
    qty, code}], questions, product_range, postcode, summary, urgency, trade_discount}.
    attachments: optional [{media_type, data(base64)}] image/PDF blocks the customer
    attached (a photo or basket screenshot) — read for products too. Raises if no
    key/failure."""
    import json as _json
    import re

    key = get_secret("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("No ANTHROPIC_API_KEY configured")
    prompt = (
        "Read this customer email/conversation to a UK building-supplies retailer (Trade "
        "Superstore). Work out what they want quoted. Reply with ONLY JSON:\n"
        '{"customer_name":"the person\'s name if you can tell, else null",'
        '"can_quote":true|false,'
        '"items":[{"description":"the product as they described it","qty":<int>,'
        '"code":"any product code/SKU they gave, else null"}],'
        '"questions":["short, polite, customer-facing question for each missing detail"],'
        '"caveats":["short customer-facing note on any assumption or missing detail to check"],'
        '"cladding":{"is_cladding":true|false,"system":"hardie|kerrafront|cedral|null",'
        '"product":"Hardie Plank|Hardie VL Plank|Kerrafront|Cedral Lap|Cedral Click|null",'
        '"gross_area_m2":<number or null>,"openings_m2":<number or null>,"colour":"... or null",'
        '"wall_height_m":<number or null>,"total_width_m":<number or null>,'
        '"external_corners":<int or null>,"internal_corners":<int or null>,'
        '"num_windows":<int or null>,"single_board":true|false,"wants_trims":true|false,'
        '"wants_epdm":true|false,"wants_screws":true|false,"wants_paint":true|false,'
        '"wants_battens":true|false},'
        '"product_range":"the product category in 1-3 words (e.g. Guttering, Fascia & soffit, '
        'Roofing, Cladding, Insulation, Drainage, Doors, Mixed) or Unclear",'
        '"postcode":"UK delivery postcode if mentioned anywhere, else null",'
        '"summary":"one short line on what they want quoted",'
        '"trade_discount":true|false,'
        '"urgency":"normal|urgent"}\n'
        "trade_discount is true if they ask about a trade/business/bulk discount, trade "
        "account or trade pricing.\n"
        "CLADDING TAKE-OFF (area-based, James Hardie OR Vox Kerrafront OR Cedral): set cladding.is_cladding=true "
        "when this is a James Hardie Plank / Hardie VL Plank OR a Vox Kerrafront OR a Cedral fibre-cement "
        "cladding enquiry AND "
        "the size is given as an AREA (m², or width×height dimensions to multiply). Set "
        "system='hardie', 'kerrafront' or 'cedral' accordingly (Kerrafront product codes look like FS-302, "
        "FS-222, FS-211, FS-251; Cedral is the fibre-cement weatherboard sold as 'Cedral Lap' — the "
        "overlapping weatherboard look — or 'Cedral Click' — the flush tongue-and-groove board — often with "
        "a C-number colour code like C10, C05, C50). For Cedral default product to 'Cedral Lap' unless they "
        "clearly say Click/flush. For Kerrafront set single_board=true ONLY if they name a single-board "
        "profile (default false = the double FS-302 board). Then fill product, gross_area_m2 = the area "
        "to clad INCLUDING windows/doors, openings_m2 = total window/door area to deduct, colour, and "
        "whether they asked for trims / EPDM tape / screws / paint / battens, and leave items EMPTY "
        "(the system converts area→boards and sizes the trim + fixings pack). ALSO capture any counts/sizes "
        "the customer gives so we can size trims: external_corners and internal_corners (if they say "
        "e.g. 'two external corners per dormer' with 'two dormers', that is 4 external corners), "
        "num_windows (windows/openings to trim), wall_height_m and total_width_m if stated or "
        "derivable from dimensions. Fill every one you can; leave null if truly not given. "
        "For ANY OTHER cladding — a different brand (e.g. Millboard, Cladco, "
        "Durasid, composite), OR when the customer gives a DISCRETE COUNT of boards/lengths/panels "
        "rather than an area — set cladding.is_cladding=false and put each product in items with the "
        "stated quantity. A stated number of lengths/boards/panels/units is ALWAYS the item qty "
        "(e.g. '39 lengths' → qty 39); never treat it as an area.\n"
        "CLADDING WITH DRAWINGS/PLANS BUT NO USABLE AREA: if this is a cladding enquiry (Hardie, "
        "Kerrafront, Cedral or any board cladding) and they've sent drawings/elevations/plans or "
        "described the job, but you CANNOT read off a reliable area to clad (no scale, or dimensions "
        "you can't turn into m² with confidence), set is_cladding=false and DO NOT invent an area. "
        "Instead write RELEVANT questions that (a) acknowledge specifically what they sent and which "
        "cladding product it is, and (b) honestly explain we need accurate measurements to prepare a "
        "proper take-off, then ask for exactly what's missing. When they HAVE attached drawings, say "
        "we've reviewed their drawings and ask them to CONFIRM the specific figures we can't read off "
        "reliably — the finished width of each elevation to be clad (in metres) and the size/number of "
        "windows and doors and corners — as a short numbered list. Ask ONLY for genuinely-missing "
        "figures; never ask about anything the drawings already show. CRITICAL: NEVER ask them to "
        "send, share, provide, resend or attach a drawing/plan/photo they have ALREADY attached — we "
        "have it; only ask for the numeric measurements themselves. NEVER ask them to confirm the "
        "product, brand, colour, finish or system they have already named or linked (e.g. 'Cedral Lap "
        "in Sky Blue', or a product link — that IS the product; do not ask them to confirm it, pick a "
        "system, or consider alternatives). Keep it to a short, friendly set of measurement asks only.\n"
        "ALWAYS populate items with EVERY product you can identify, even if the request is "
        "incomplete — we prefer to quote for what we can and flag the rest. If a quantity is "
        "missing, assume a sensible quantity and add a caveat saying it was assumed. Only leave "
        "items empty when you genuinely cannot identify any product to price.\n"
        "can_quote is true ONLY when specific product(s) AND quantities are clearly given (a firm "
        "quote). Otherwise can_quote=false, but STILL fill items with what you found.\n"
        "PRODUCT LINKS ARE DEFINITIVE: if the customer includes a link to a specific product on our "
        "website (tradesuperstoreonline.co.uk/products/...), that linked product IS the exact product "
        "they want — read the product name/colour/size straight from the URL/slug and use it. Do NOT "
        "ask them to confirm it, and do NOT try to reconcile it against looser wording elsewhere in "
        "their email (e.g. if they call it 'click-fit' in prose but link a 'cedral-lap' product, the "
        "LINK wins — quote the linked Cedral Lap and don't ask which system). Treat the linked product "
        "as chosen and final.\n"
        "STRUCTURED RFQ TABLES: many trade enquiries lay the request out as a table with columns "
        "like ITEM / DESCRIPTION / QTY / UNIT. When a quantity and unit are given in the table, they "
        "are DEFINITIVE — read them exactly and use them as the item qty (e.g. QTY 1, UNIT 'Box (of "
        "12)' means one box of 12; put qty=1 and note the unit in the description). NEVER ask the "
        "customer to confirm a quantity or unit they have already stated in the table or text, and "
        "never write a question like 'can you confirm you need 1 box, or a different quantity?' when "
        "the quantity is right there. Treat a clearly stated qty as final.\n"
        "RULES for caveats (customer-facing): list anything they should check or that we assumed — "
        "e.g. \"We've assumed 10 lengths - let us know the exact quantity\", \"Trims/accessories "
        "weren't specified - tell us if you need any\", \"Colour/finish not confirmed\", "
        "\"Measurements were unclear so this is approximate\". Keep each short and friendly.\n"
        "RULES for questions: write each as a short, friendly question you could send straight "
        "to the customer. Do NOT restate or analyse what they already told you, do NOT write in "
        "the third person. Do NOT ask to confirm any detail the customer has already stated "
        "(quantity, unit, product code, colour, size) — only ask for details that are genuinely "
        "missing. Do NOT ask them to confirm which product/brand/colour they want, or to consider "
        "'alternatives from our range', when they have already named a specific product — take it as "
        "chosen. Do NOT ask them to send a drawing, plan, photo or document they have already "
        "attached. urgency is 'urgent' only if they say they need it quickly or by a "
        "date. Never invent products.\n"
        "DOCUMENTATION (MSDS / safety data sheets / spec or data sheets / certificates / "
        "declarations of performance): NEVER ask about these and NEVER offer to send them or ask "
        "how/when the customer wants them — even if the customer asks for them or says they must be "
        "provided. Any associated documents are sent as standard once the order is fulfilled, so it "
        "is not a quoting question. Do not add a question or caveat about supplying documentation.\n"
        + ("The customer ATTACHED one or more images/PDFs (e.g. a photo, a spec sheet, or a "
           "screenshot of their basket) — these often hold the exact products and quantities. "
           "READ THE ATTACHMENTS and extract every product and quantity from them as well as "
           "from the email text.\n" if attachments else "")
        + "\nEMAIL:\n"
        + (email_text or "")[:6000]
    )
    content = [{"type": "text", "text": prompt}]
    for a in (attachments or []):
        if a.get("media_type") == "application/pdf":
            content.append({"type": "document", "source": {
                "type": "base64", "media_type": "application/pdf", "data": a["data"]}})
        else:
            content.append({"type": "image", "source": {
                "type": "base64", "media_type": a["media_type"], "data": a["data"]}})
    r = requests.post(
        ANTHROPIC_API,
        headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
        json={"model": SENTIMENT_MODEL, "max_tokens": 1200,
              "messages": [{"role": "user", "content": content}]},
        timeout=90,
    )
    r.raise_for_status()
    txt = r.json()["content"][0]["text"]
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        raise RuntimeError("AI returned no JSON")
    return _json.loads(m.group(0))


def shopify_search_variants(query: str, first: int = 5, token: str | None = None) -> list:
    """Search Shopify variants → [{variant_id, sku, price, title, vendor, available}]."""
    store = get_secret("SHOPIFY_STORE")
    token = token or shopify_products_token()
    q = ("query ($q: String!, $n: Int!) { productVariants(first: $n, query: $q) { edges { node "
         "{ id sku price availableForSale title product { title vendor } } } } }")
    r = requests.post(
        f"https://{store}/admin/api/2024-10/graphql.json",
        json={"query": q, "variables": {"q": query, "n": first}},
        headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"}, timeout=20)
    r.raise_for_status()
    payload = r.json()
    if payload.get("errors"):
        raise RuntimeError(f"Shopify error: {payload['errors']}")
    out = []
    for e in payload.get("data", {}).get("productVariants", {}).get("edges", []):
        n = e["node"]
        prod = n.get("product") or {}
        out.append({"variant_id": n["id"], "sku": n.get("sku"),
                    "price": float(n["price"]) if n.get("price") is not None else None,
                    "available": n.get("availableForSale"),
                    "vendor": prod.get("vendor"),
                    "title": prod.get("title") or n.get("title")})
    return out


# Product-category brand locks: if a requested line matches the keywords, ONLY quote
# products from the given brand/vendor (never anything else). Add rules here to extend.
QUOTE_BRAND_LOCKS = [
    {"brand": "Molan",
     "keywords": ["polycarbonate", "poly carbonate", "multiwall", "multi-wall", "multi wall",
                  "twinwall", "twin wall", "ezglaze", "ez glaze", "ez-glaze", "solid sheet",
                  "solid polycarbonate"]},
]


def _brand_lock_for(text: str):
    """Return the brand a requested line is locked to (e.g. polycarbonate → Molan), or None."""
    t = (text or "").lower()
    for rule in QUOTE_BRAND_LOCKS:
        if any(k in t for k in rule["keywords"]):
            return rule["brand"]
    return None


def _match_branded(code: str, desc: str, brand: str, token: str):
    """Find the best matching variant restricted to a single brand/vendor. Returns None
    if nothing from that brand matches (so we never quote a different brand)."""
    bl = brand.lower()

    def is_brand(c):
        return bl in ((c.get("vendor") or "") + " " + (c.get("title") or "")).lower()

    # Exact SKU within the brand wins (e.g. a specific EZ Glaze length variant).
    if code:
        try:
            cands = shopify_search_variants(f"sku:{code}", first=10, token=token)
        except Exception:  # noqa: BLE001
            cands = []
        nc = _norm_sku(code)
        exact = next((c for c in cands if _norm_sku(c.get("sku")) == nc and is_brand(c)), None)
        if exact:
            return exact

    seen = {}
    if code:
        try:
            for c in shopify_search_variants(f"sku:{code}", first=20, token=token):
                seen[c["variant_id"]] = c
        except Exception:  # noqa: BLE001
            pass
    for qy in (f"{brand} {desc}".strip(), (desc or code or brand).strip()):
        if not qy:
            continue
        for c in _variant_search_flex(qy, token, first=20):
            seen[c["variant_id"]] = c
    branded = [c for c in seen.values()
               if bl in ((c.get("vendor") or "") + " " + (c.get("title") or "")).lower()]
    return _best_title_match(branded, desc or code) if branded else None


def _norm_sku(s: str) -> str:
    import re as _re
    return _re.sub(r"[^a-z0-9]", "", (s or "").lower())


# Customer/take-off wording often differs word-for-word from our product titles for the
# same thing (e.g. "vent" vs "ventilation", "trim"/"profile", "panel"/"plank"). Canonicalise
# these so title-overlap scoring rewards a real match. Keys and values both get canonicalised.
_QUOTE_SYNS = {
    "vent": "ventilation", "vents": "ventilation", "ventilation": "ventilation",
    "ventilated": "ventilation",
    "profile": "profile", "profiles": "profile", "trim": "profile", "trims": "profile",
    "metaltrim": "profile",
    "corner": "corner", "corners": "corner",
    "strip": "strip", "strips": "strip",
    "plank": "plank", "planks": "plank",
    "screw": "screw", "screws": "screw", "fixing": "screw", "fixings": "screw",
    "batten": "batten", "battens": "batten",
    "board": "board", "boards": "board",
}

# Words that customers/we tack on but our titles usually DON'T carry, and which — because
# Shopify's variant search AND-matches every term — make an otherwise-good query return
# ZERO candidates. Stripped only in the fallback pass, never from the first exact attempt.
_QUOTE_NOISE = {"panel", "metaltrim", "metal", "profile", "profiles", "nt3", "pack",
                "the", "and", "for", "with", "james"}


def _canon_words(text: str) -> set:
    import re as _re
    return {_QUOTE_SYNS.get(w, w)
            for w in _re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) > 2}


def _best_title_match(cands: list, query: str):
    """Pick the candidate whose title best overlaps the query words (synonym-aware, so
    vent/ventilation and trim/profile count as matches); tie-break on price and stock."""
    qwords = _canon_words(query)

    def score(c):
        twords = _canon_words(c.get("title"))
        return (len(qwords & twords), c.get("price") is not None, bool(c.get("available")))

    return max(cands, key=score) if cands else None


def _variant_search_flex(query: str, token: str, first: int = 10) -> list:
    """Shopify's variant search AND-matches terms, so one word absent from every title
    returns nothing. Try the exact query first (preserves existing behaviour); only if
    that finds nothing, retry with noise words + bare dimension tokens removed, then by
    dropping trailing words, unioning what turns up so a noisily-worded line still matches."""
    import re as _re
    try:
        cands = shopify_search_variants(query, first=first, token=token)
    except Exception:  # noqa: BLE001
        cands = []
    if cands:
        return cands
    words = _re.findall(r"[A-Za-z0-9]+", query or "")
    seen = {}

    def run(qy):
        if not qy:
            return
        try:
            for c in shopify_search_variants(qy, first=first, token=token):
                seen.setdefault(c["variant_id"], c)
        except Exception:  # noqa: BLE001
            pass

    # 1) drop noise words and pure dimension tokens (e.g. 50mm, 3000mm, 3m, 1ltr)
    core = [w for w in words
            if w.lower() not in _QUOTE_NOISE
            and not _re.fullmatch(r"\d+(mm|cm|m|ltr|l|kg|g)?", w.lower())]
    run(" ".join(core))
    # 2) still nothing? progressively drop trailing words until something matches
    base = core or words
    for k in range(len(base) - 1, 1, -1):
        if seen:
            break
        run(" ".join(base[:k]))
    return list(seen.values())


def match_quote_variant(code: str | None, description: str | None,
                        token: str | None = None, brand: str | None = None):
    """Match a requested line to a Shopify variant. SKU first: try the given code as
    an exact SKU; if there's no code or no SKU hit, fall back to the best title match
    in the product range. Pass brand=... to force a brand/vendor (e.g. 'Molan').
    Returns a variant dict or None."""
    token = token or shopify_products_token()
    code = (code or "").strip()
    desc = (description or "").strip()

    # 0) Brand lock — explicit (brand=...) or detected (polycarbonate → Molan). When
    #    locked, only that brand/vendor can be quoted.
    brand = brand or _brand_lock_for(f"{code} {desc}")
    if brand:
        return _match_branded(code, desc, brand, token)

    # 1) SKU first — exact code wins.
    if code:
        try:
            cands = shopify_search_variants(f"sku:{code}", first=5, token=token)
        except Exception:  # noqa: BLE001
            cands = []
        nc = _norm_sku(code)
        exact = next((c for c in cands if _norm_sku(c.get("sku")) == nc), None)
        if exact:
            return exact
        if cands:  # close SKU hit (e.g. variant suffix)
            return cands[0]

    # 2) Best title match in the range (tolerant of noisy wording — see _variant_search_flex).
    query = desc or code
    if not query:
        return None
    cands = _variant_search_flex(query, token, first=10)
    return _best_title_match(cands, query)


def create_draft_order(line_items, email=None, note=None, token: str | None = None,
                       name=None, phone=None, postcode=None, country_code="GB") -> dict:
    """Create a Shopify draft order from line_items [{variantId, quantity}]. Shopify
    prices it. Returns {id, name, invoiceUrl, total}. Needs write_draft_orders.
    `email`/`name`/`phone` are the CUSTOMER's (from the form body, not the sender).
    Retries once with a freshly-minted token if the cached one lacks the scope (so a
    just-granted scope works without rebooting the app).

    VAT: the store is taxesIncluded=false (prices are ex-VAT), so Shopify must ADD 20% VAT.
    Every draft is given a UK tax region (country GB, + postcode when known) so VAT is ALWAYS
    applied — without an address Shopify skips the shop-region fallback once a customer is linked,
    which is why customer-linked quote drafts were coming out with £0 VAT."""
    store = get_secret("SHOPIFY_STORE")
    mutation = ("mutation ($input: DraftOrderInput!) { draftOrderCreate(input: $input) { "
                "draftOrder { id name invoiceUrl totalPriceSet { shopMoney { amount } } "
                "totalTaxSet { shopMoney { amount } } } userErrors { field message } } }")
    inp = {"lineItems": [{"variantId": li["variantId"], "quantity": int(li["quantity"])}
                         for li in line_items],
           "taxExempt": False}                       # never exempt — always charge VAT
    if email:
        inp["email"] = email
    if note:
        inp["note"] = note
    if phone:
        inp["phone"] = phone
    # A UK tax region on EVERY draft → Shopify always adds 20% VAT (postcode included when known so
    # the figure is exact for the delivery area).
    addr = {"countryCode": (country_code or "GB").upper()}
    if postcode and str(postcode).strip():
        addr["zip"] = str(postcode).strip()
    inp["shippingAddress"] = dict(addr)
    bill = dict(addr)
    if name:
        parts = name.strip().split(None, 1)
        bill["firstName"] = parts[0]
        bill["lastName"] = parts[1] if len(parts) > 1 else ""
    inp["billingAddress"] = bill

    def _attempt(tok):
        r = requests.post(
            f"https://{store}/admin/api/2024-10/graphql.json",
            json={"query": mutation, "variables": {"input": inp}},
            headers={"X-Shopify-Access-Token": tok, "Content-Type": "application/json"},
            timeout=25)
        r.raise_for_status()
        return r.json()

    tok = token or shopify_products_token()
    payload = _attempt(tok)
    errs = payload.get("errors")
    denied = errs and any("access denied" in str(e.get("message", "")).lower() for e in errs)
    if denied and not token:
        # Cached token may predate a scope change — mint a fresh one and try again.
        _SHOP_TOK["token"] = None
        payload = _attempt(shopify_products_token())
        errs = payload.get("errors")
    if errs:
        raise RuntimeError(f"Shopify error: {errs}")
    res = payload["data"]["draftOrderCreate"]
    if res["userErrors"]:
        raise RuntimeError(res["userErrors"][0]["message"])
    d = res["draftOrder"]
    d["total"] = float((d.get("totalPriceSet") or {}).get("shopMoney", {}).get("amount") or 0)
    d["tax"] = float((d.get("totalTaxSet") or {}).get("shopMoney", {}).get("amount") or 0)
    # Admin URL to the EDITABLE draft order (invoiceUrl is the customer checkout, which can't be
    # edited) — so we can open it in Shopify Admin to change items/qty/price before it's sent.
    _num = str(d.get("id") or "").split("/")[-1]
    d["admin_url"] = f"https://{store}/admin/draft_orders/{_num}" if _num else d.get("invoiceUrl")
    return d


def _plain_to_html(text: str) -> str:
    """Turn a plain-text email body into tidy HTML: paragraphs, bullet lists, and
    clickable links — so the Outlook draft reads like a real email, not a note."""
    import html as _html
    import re as _re

    def esc_link(s: str) -> str:
        parts = _re.split(r"(https?://[^\s]+)", s)
        return "".join(f'<a href="{p}">{p}</a>' if i % 2 else _html.escape(p)
                       for i, p in enumerate(parts))

    out, in_ul = [], False
    for ln in (text or "").split("\n"):
        s = ln.strip()
        if s.startswith("- ") or s.startswith("• "):
            if not in_ul:
                out.append("<ul style='margin:6px 0;padding-left:20px'>")
                in_ul = True
            out.append(f"<li>{esc_link(s[2:].strip())}</li>")
            continue
        if in_ul:
            out.append("</ul>")
            in_ul = False
        out.append("<br>" if s == "" else f"{esc_link(s)}<br>")
    if in_ul:
        out.append("</ul>")
    return ("<div style=\"font-family:Arial,Helvetica,sans-serif;font-size:14px;"
            "color:#21242B;line-height:1.5\">" + "".join(out) + "</div>")


def create_reply_draft(mailbox: str, message_id: str, body: str, subject: str | None = None,
                       token: str | None = None, as_html: bool = False,
                       to_email: str | None = None) -> str | None:
    """Create a *draft reply* to a message (lands in Drafts, threaded). Optionally
    override the subject, send as formatted HTML, and re-address it to `to_email` (the
    real customer — form-submission emails come FROM the form app, not the customer, so
    a plain reply would go back to the form). Returns the draft's webLink. Mail.ReadWrite."""
    token = token or ms_token()
    r = requests.post(f"{GRAPH}/users/{mailbox}/messages/{message_id}/createReply",
                      headers={"Authorization": f"Bearer {token}"}, timeout=25)
    r.raise_for_status()
    draft = r.json()
    did = draft.get("id")
    if as_html:
        patch = {"body": {"contentType": "HTML", "content": _plain_to_html(body)}}
    else:
        patch = {"body": {"contentType": "Text", "content": body}}
    if subject:
        patch["subject"] = subject
    if to_email:
        patch["toRecipients"] = [{"emailAddress": {"address": to_email}}]
    r2 = requests.patch(f"{GRAPH}/users/{mailbox}/messages/{did}",
                        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                        json=patch, timeout=25)
    r2.raise_for_status()
    return draft.get("webLink")


def create_new_draft(mailbox: str, to_email: str, subject: str, body: str,
                     as_html: bool = True, token: str | None = None) -> str | None:
    """Create a brand-new draft email to `to_email` (lands in Drafts) — used when there is no
    incoming message to reply to (e.g. a sample follow-up call). Returns the draft's webLink.
    Mail.ReadWrite."""
    token = token or ms_token()
    content = _plain_to_html(body) if as_html else body
    payload = {
        "subject": subject or "Your quote from Trade Superstore Online",
        "body": {"contentType": "HTML" if as_html else "Text", "content": content},
        "toRecipients": [{"emailAddress": {"address": to_email}}] if to_email else [],
    }
    r = requests.post(f"{GRAPH}/users/{mailbox}/messages",
                      headers={"Authorization": f"Bearer {token}",
                               "Content-Type": "application/json"},
                      json=payload, timeout=25)
    r.raise_for_status()
    return r.json().get("webLink")


# --- Sample Follow-Up Calls board (18432108740) — Megan's warm-lead calling queue -------------
SAMPLE_BOARD_ID = 18432108740
SAMPLE_SUBITEMS_BOARD_ID = 18432109165
SAMPLE_COLS = {
    "order": "text_mm7d5ceb", "order_date": "date_mm7d46yp", "samples": "long_text_mm7dgyf0",
    "email": "email_mm7d93rh", "phone": "phone_mm7d7ah5", "postcode": "text_mm7dr52f",
    "outcome": "color_mm7da0kb", "attempts": "numeric_mm7dffvg", "last_attempt": "date_mm7d4fws",
    "notes": "long_text_mm7dk7x7", "owner": "multiple_person_mm7d7qnq",
    "no_quote_reason": "dropdown_mm7d3tgf", "quotes_log_link": "board_relation_mm7dge5p",
    "shopify_link": "link_mm7pyb1h",
}
SAMPLE_GROUP_QUOTE_REQUIRED = "group_mm7dsdd"   # holding pen once quoted / linked to Quotes Log
SAMPLE_OUTCOME_QUOTE = "Spoke - Quote Required"


def fetch_sample_leads(token: str | None = None) -> list[dict]:
    """Sample-call cards ready to quote: Call Outcome = 'Spoke - Quote Required' AND not yet
    linked to a Quotes Log item. Returns [{item_id, customer, email, phone, postcode, order,
    samples, notes}]. Read-only."""
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")
    ids = list(SAMPLE_COLS.values())
    q = ("query($b:[ID!],$ids:[String!]){boards(ids:$b){items_page(limit:200){cursor "
         "items{id name column_values(ids:$ids){id text}}}}}")
    out: list[dict] = []
    r = requests.post(MONDAY_API, json={"query": q, "variables": {
        "b": [str(SAMPLE_BOARD_ID)], "ids": ids}},
        headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
    r.raise_for_status()
    p = r.json()
    if p.get("errors"):
        raise RuntimeError(f"Monday API error: {str(p['errors'])[:200]}")
    boards = (p.get("data") or {}).get("boards") or []
    items = (boards[0].get("items_page", {}).get("items") if boards else []) or []
    inv = {v: k for k, v in SAMPLE_COLS.items()}
    for it in items:
        cv = {inv.get(c["id"], c["id"]): (c.get("text") or "") for c in it.get("column_values", [])}
        if (cv.get("outcome") or "").strip() != SAMPLE_OUTCOME_QUOTE:
            continue
        if (cv.get("quotes_log_link") or "").strip():   # already pushed to Quotes Log
            continue
        out.append({"item_id": it["id"], "customer": it.get("name") or "Customer",
                    "email": cv.get("email") or "", "phone": cv.get("phone") or "",
                    "postcode": cv.get("postcode") or "", "order": cv.get("order") or "",
                    "samples": cv.get("samples") or "", "notes": cv.get("notes") or ""})
    return out


def mark_sample_quoted(item_id, quotes_log_item_id=None, token: str | None = None) -> bool:
    """After a sample lead is quoted: link the card to its Quotes Log item and move it to the
    'Quote Required' group so it drops out of Megan's to-quote queue. Returns True or raises."""
    import json as _json
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")
    parts = ['mv: move_item_to_group(item_id:$item, group_id:"%s"){id}' % SAMPLE_GROUP_QUOTE_REQUIRED]
    variables = {"item": str(item_id)}
    if quotes_log_item_id:
        parts.append('rel: change_column_value(board_id:$b, item_id:$item, column_id:"%s", '
                     'value:$rel){id}' % SAMPLE_COLS["quotes_log_link"])
        variables["b"] = str(SAMPLE_BOARD_ID)
        variables["rel"] = _json.dumps({"item_ids": [str(quotes_log_item_id)]})
    hdr = "mutation($item:ID!" + (",$b:ID!,$rel:JSON!" if quotes_log_item_id else "") + "){"
    r = requests.post(MONDAY_API, json={"query": hdr + " ".join(parts) + "}", "variables": variables},
                      headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
    r.raise_for_status()
    p = r.json()
    if p.get("errors"):
        raise RuntimeError(f"Monday rejected the sample-quoted update: {str(p['errors'])[:200]}")
    return True


SAMPLE_OWNER_ID = 25324062   # Megan Steer — default owner of new sample-call cards


def fetch_sample_orders(since_days: int = 2) -> list[dict]:
    """Recent Shopify orders that look like SAMPLE orders (free-text 'sample'), collapsed to one
    entry per order with the sampled products. Returns [{order, date, customer, email, phone,
    postcode, samples_text, total, high}]. Read-only."""
    import datetime as _dt
    store = get_secret("SHOPIFY_STORE")
    tok = shopify_products_token()
    since = (_dt.date.today() - _dt.timedelta(days=int(since_days))).isoformat()
    # NB: no customer{...} field — that needs the read_customers scope, which our token doesn't have.
    # The order-level email + shippingAddress cover the name/email/phone we need.
    q = ("query($q:String!){orders(first:100, query:$q, sortKey:CREATED_AT, reverse:true){edges{node{"
         "id name createdAt totalPriceSet{shopMoney{amount}} email "
         "shippingAddress{name zip phone} lineItems(first:30){edges{node{title variantTitle quantity}}}}}}}")
    r = requests.post(f"https://{store}/admin/api/2024-10/graphql.json",
                      json={"query": q, "variables": {"q": f"created_at:>={since} sample"}},
                      headers={"X-Shopify-Access-Token": tok, "Content-Type": "application/json"},
                      timeout=30)
    r.raise_for_status()
    payload = r.json()
    if payload.get("errors"):
        raise RuntimeError(f"Shopify error: {str(payload['errors'])[:200]}")
    out: list[dict] = []
    for e in payload.get("data", {}).get("orders", {}).get("edges", []):
        n = e["node"]
        lines = [li["node"] for li in n.get("lineItems", {}).get("edges", [])]
        samp = [l for l in lines if "sample" in (l.get("title") or "").lower()]
        if not samp:
            continue
        ship = n.get("shippingAddress") or {}
        prod: dict = {}
        for l in samp:
            t = (l.get("title") or "").strip()
            v = (l.get("variantTitle") or "").strip()
            prod.setdefault(t, [])
            if v and v not in prod[t]:
                prod[t].append(v)
        samples_text = "\n".join(t + ((" — " + ", ".join(vs)) if vs else "") for t, vs in prod.items())
        amt = float((n.get("totalPriceSet") or {}).get("shopMoney", {}).get("amount") or 0)
        name = ship.get("name") or n.get("email") or "Customer"
        _oid = str(n.get("id") or "").split("/")[-1]
        out.append({"order": n["name"], "date": (n.get("createdAt") or "")[:10], "customer": name,
                    "email": n.get("email") or "",
                    "phone": ship.get("phone") or "",
                    "postcode": ship.get("zip") or "", "samples_text": samples_text,
                    "total": amt, "high": amt > 5,
                    "order_url": f"https://{store}/admin/orders/{_oid}" if _oid else ""})
    return out


def sample_board_index(token: str | None = None):
    """(seen_order_numbers set, do_not_contact_emails set) across the WHOLE Sample Follow-Up board,
    for de-dup (never re-add an order) + permanent Do-Not-Contact suppression."""
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")
    ids = [SAMPLE_COLS["order"], SAMPLE_COLS["email"], SAMPLE_COLS["outcome"]]
    seen: set = set()
    dnc: set = set()
    cursor = None
    for _ in range(25):
        q = ("query($b:[ID!],$ids:[String!],$c:String){boards(ids:$b){items_page(limit:200,cursor:$c)"
             "{cursor items{column_values(ids:$ids){id text}}}}}")
        r = requests.post(MONDAY_API, json={"query": q, "variables": {
            "b": [str(SAMPLE_BOARD_ID)], "ids": ids, "c": cursor}},
            headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
        r.raise_for_status()
        p = r.json()
        if p.get("errors"):
            raise RuntimeError(f"Monday API error: {str(p['errors'])[:200]}")
        boards = (p.get("data") or {}).get("boards") or [{}]
        page = boards[0].get("items_page", {}) if boards else {}
        for it in page.get("items", []):
            cv = {c["id"]: (c.get("text") or "") for c in it.get("column_values", [])}
            o = (cv.get(SAMPLE_COLS["order"]) or "").strip()
            if o:
                seen.add(o)
            if (cv.get(SAMPLE_COLS["outcome"]) or "").strip() == "Do Not Contact":
                em = (cv.get(SAMPLE_COLS["email"]) or "").strip().lower()
                if em:
                    dnc.add(em)
        cursor = page.get("cursor")
        if not cursor:
            break
    return seen, dnc


def _create_sample_call_item(order, token) -> str | None:
    import json as _json
    import re as _re
    cols: dict = {
        SAMPLE_COLS["order"]: order["order"],
        SAMPLE_COLS["samples"]: {"text": order.get("samples_text") or ""},
        SAMPLE_COLS["outcome"]: {"label": "Not Called"},
        SAMPLE_COLS["attempts"]: "0",
        SAMPLE_COLS["owner"]: {"personsAndTeams": [{"id": SAMPLE_OWNER_ID, "kind": "person"}]},
    }
    if order.get("date"):
        cols[SAMPLE_COLS["order_date"]] = {"date": str(order["date"])[:10]}
    if order.get("email"):
        cols[SAMPLE_COLS["email"]] = {"email": order["email"], "text": order["email"]}
    ph = _re.sub(r"[^0-9+]", "", str(order.get("phone") or ""))
    if ph:
        cols[SAMPLE_COLS["phone"]] = {"phone": ph, "countryShortName": "GB"}
    if order.get("postcode"):
        cols[SAMPLE_COLS["postcode"]] = str(order["postcode"])[:20]
    if order.get("order_url"):
        cols[SAMPLE_COLS["shopify_link"]] = {"url": order["order_url"], "text": order.get("order") or "Order"}
    if order.get("high"):
        cols[SAMPLE_COLS["notes"]] = {
            "text": "Larger sample order (£%.2f) — check the order before quoting." % order["total"]}
    q = ("mutation($b:ID!,$g:String!,$n:String!,$c:JSON!){create_item(board_id:$b,group_id:$g,"
         "item_name:$n,column_values:$c,create_labels_if_missing:true){id}}")
    r = requests.post(MONDAY_API, json={"query": q, "variables": {
        "b": str(SAMPLE_BOARD_ID), "g": "topics",
        "n": str(order.get("customer") or "Customer")[:255], "c": _json.dumps(cols)}},
        headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
    r.raise_for_status()
    p = r.json()
    if p.get("errors"):
        raise RuntimeError(str(p["errors"])[:200])
    return (((p.get("data") or {}).get("create_item") or {}).get("id"))


def run_sample_feed(since_days: int = 2, dry_run: bool = False, token: str | None = None) -> dict:
    """Daily feed: pull the last `since_days` of Shopify sample orders and add any NEW ones to the
    Sample Follow-Up board's 'To Call' group. De-dups on Order # and never re-adds a Do-Not-Contact
    customer. Returns a summary dict."""
    token = token or get_token()
    if not token:
        return {"ok": False, "error": "No MONDAY_API_TOKEN configured"}
    try:
        orders = fetch_sample_orders(since_days=since_days)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "Shopify: " + str(e)[:200]}
    try:
        seen, dnc = sample_board_index(token)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "Monday: " + str(e)[:200]}
    created: list = []
    would: list = []
    skipped_dupe = skipped_dnc = failed = 0
    for o in orders:
        if o["order"] in seen:
            skipped_dupe += 1
            continue
        if (o.get("email") or "").strip().lower() in dnc:
            skipped_dnc += 1
            continue
        if dry_run:
            would.append(o["order"])
            continue
        try:
            _create_sample_call_item(o, token)
            created.append(o["order"])
        except Exception:  # noqa: BLE001
            failed += 1
    return {"ok": True, "dry_run": dry_run, "found": len(orders),
            "created": len(created), "would_add": len(would),
            "skipped_dupe": skipped_dupe, "skipped_dnc": skipped_dnc, "failed": failed,
            "orders": (would if dry_run else created)}


# ---- Abandoned-checkout follow-up feed (mirrors the sample feed) ----------------------------
ABANDONED_BOARD_ID = 18422807553
ABANDONED_TO_CONTACT_GROUP = "group_mm5eqn93"        # "🔥 To Contact Today"
ABANDONED_COLS = {
    "value": "numeric_mm5emyzj", "date": "date_mm5efba7", "checkout_link": "link_mm5ejysq",
    "email": "email_mm5e5f69", "phone": "phone_mm5exfj3", "items": "long_text_mm5e6m04",
    "shopify_link": "link_mm5e50k",
}


def _ac_valkey(s) -> str:
    """A stable £-value key for dedup (handles '£468.71', '468.7', 468.71 → '468.71')."""
    import re as _re
    m = _re.search(r"\d+(?:\.\d+)?", str(s or ""))
    return f"{float(m.group(0)):.2f}" if m else ""


def _ac_token(url_or_id: str) -> str:
    import re as _re
    m = _re.search(r"/checkouts/(?:ac/)?([A-Za-z0-9]+)/recover", str(url_or_id or ""))
    return m.group(1) if m else str(url_or_id or "")


def fetch_abandoned_checkouts(since_days: int = 14) -> list[dict]:
    """Recent Shopify ABANDONED CHECKOUTS (started, not completed), one entry each. Read-only.
    Returns [{token, url, date, customer, email, phone, items_text, total}] — only those with an
    email and a value > 0 (a recovered checkout becomes an order and drops off this list)."""
    import datetime as _dt
    store = get_secret("SHOPIFY_STORE")
    tok = shopify_products_token()
    since = (_dt.date.today() - _dt.timedelta(days=int(since_days))).isoformat()
    # customer{email} needs the read_customers scope; try it, but fall back to the checkout's own
    # billing/shipping address (name + phone, no scope needed) so the feed still works without it.
    q_full = ("query($q:String!){abandonedCheckouts(first:100, query:$q, sortKey:CREATED_AT, reverse:true)"
              "{edges{node{id abandonedCheckoutUrl createdAt totalPriceSet{shopMoney{amount}} "
              "customer{firstName lastName email phone} billingAddress{name phone} "
              "shippingAddress{name phone} lineItems(first:30){edges{node{title quantity}}}}}}}")
    q_lite = ("query($q:String!){abandonedCheckouts(first:100, query:$q, sortKey:CREATED_AT, reverse:true)"
              "{edges{node{id abandonedCheckoutUrl createdAt totalPriceSet{shopMoney{amount}} "
              "billingAddress{name phone} shippingAddress{name phone} "
              "lineItems(first:30){edges{node{title quantity}}}}}}}")

    def _fetch(query):
        r = requests.post(f"https://{store}/admin/api/2024-10/graphql.json",
                          json={"query": query, "variables": {"q": f"created_at:>={since}"}},
                          headers={"X-Shopify-Access-Token": tok, "Content-Type": "application/json"},
                          timeout=30)
        r.raise_for_status()
        return r.json()

    payload = _fetch(q_full)
    if payload.get("errors") and "read_customers" in str(payload["errors"]):
        payload = _fetch(q_lite)          # token lacks read_customers → addresses-only (no email)
    if payload.get("errors"):
        raise RuntimeError(f"Shopify error: {str(payload['errors'])[:200]}")
    out: list[dict] = []
    for e in payload.get("data", {}).get("abandonedCheckouts", {}).get("edges", []):
        n = e["node"]
        cust = n.get("customer") or {}
        bill = n.get("billingAddress") or {}
        ship = n.get("shippingAddress") or {}
        email = (cust.get("email") or "").strip()
        amt = float((n.get("totalPriceSet") or {}).get("shopMoney", {}).get("amount") or 0)
        name = (((cust.get("firstName") or "") + " " + (cust.get("lastName") or "")).strip()
                or ship.get("name") or bill.get("name") or "").strip()
        phone = cust.get("phone") or ship.get("phone") or bill.get("phone") or ""
        if amt <= 0 or not (email or name):        # need a value and some way to identify them
            continue
        lines = [li["node"] for li in n.get("lineItems", {}).get("edges", [])]
        items_text = "\n".join(f"{int(l.get('quantity') or 1)} x {(l.get('title') or '').strip()}"
                               for l in lines if l.get("title"))
        name = name or email
        url = n.get("abandonedCheckoutUrl") or ""
        _cid = str(n.get("id") or "").split("/")[-1]
        out.append({"token": _ac_token(url) or str(n.get("id") or ""), "url": url,
                    "date": (n.get("createdAt") or "")[:10], "customer": name, "email": email,
                    "phone": phone or "", "items_text": items_text, "total": amt,
                    "admin_url": f"https://{store}/admin/checkouts/{_cid}" if _cid else ""})
    return out


def abandoned_board_index(token: str | None = None) -> set:
    """Dedup keys already on the Abandoned Checkouts board: each item's recovery-URL token AND an
    'e:email|value' key (so even the older manually-added items without a link aren't re-added)."""
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")
    ids = [ABANDONED_COLS["checkout_link"], ABANDONED_COLS["email"], ABANDONED_COLS["value"]]
    seen: set = set()
    cursor = None
    for _ in range(25):
        q = ("query($b:[ID!],$ids:[String!],$c:String){boards(ids:$b){items_page(limit:200,cursor:$c)"
             "{cursor items{column_values(ids:$ids){id text}}}}}")
        r = requests.post(MONDAY_API, json={"query": q, "variables": {
            "b": [str(ABANDONED_BOARD_ID)], "ids": ids, "c": cursor}},
            headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
        r.raise_for_status()
        p = r.json()
        if p.get("errors"):
            raise RuntimeError(f"Monday API error: {str(p['errors'])[:200]}")
        boards = (p.get("data") or {}).get("boards") or [{}]
        page = boards[0].get("items_page", {}) if boards else {}
        for it in page.get("items", []):
            cv = {c["id"]: (c.get("text") or "") for c in it.get("column_values", [])}
            tk = _ac_token(cv.get(ABANDONED_COLS["checkout_link"]) or "")
            if tk:
                seen.add("t:" + tk)
            em = (cv.get(ABANDONED_COLS["email"]) or "").strip().lower()
            vk = _ac_valkey(cv.get(ABANDONED_COLS["value"]))
            if em and vk:
                seen.add(f"e:{em}|{vk}")
        cursor = page.get("cursor")
        if not cursor:
            break
    return seen


def _create_abandoned_item(c, token) -> str | None:
    import json as _json
    import re as _re
    title = f"{c.get('customer') or 'Customer'} — £{c.get('total', 0):,.2f}"
    cols: dict = {ABANDONED_COLS["value"]: c.get("total") or 0}
    if c.get("date"):
        cols[ABANDONED_COLS["date"]] = {"date": str(c["date"])[:10]}
    if c.get("email"):
        cols[ABANDONED_COLS["email"]] = {"email": c["email"], "text": c["email"]}
    ph = _re.sub(r"[^0-9+]", "", str(c.get("phone") or ""))
    if ph:
        cols[ABANDONED_COLS["phone"]] = {"phone": ph, "countryShortName": "GB"}
    if c.get("url"):
        cols[ABANDONED_COLS["checkout_link"]] = {"url": c["url"], "text": "Recover checkout"}
    if c.get("admin_url"):
        cols[ABANDONED_COLS["shopify_link"]] = {"url": c["admin_url"], "text": "View in Shopify"}
    if c.get("items_text"):
        cols[ABANDONED_COLS["items"]] = {"text": c["items_text"]}
    q = ("mutation($b:ID!,$g:String!,$n:String!,$c:JSON!){create_item(board_id:$b,group_id:$g,"
         "item_name:$n,column_values:$c,create_labels_if_missing:true){id}}")
    r = requests.post(MONDAY_API, json={"query": q, "variables": {
        "b": str(ABANDONED_BOARD_ID), "g": ABANDONED_TO_CONTACT_GROUP,
        "n": title[:255], "c": _json.dumps(cols)}},
        headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
    r.raise_for_status()
    p = r.json()
    if p.get("errors"):
        raise RuntimeError(str(p["errors"])[:200])
    return (((p.get("data") or {}).get("create_item") or {}).get("id"))


def run_abandoned_feed(since_days: int = 14, dry_run: bool = False, token: str | None = None) -> dict:
    """Feed: pull recent Shopify abandoned checkouts and add any NEW ones to the Abandoned Checkouts
    board's 'To Contact Today' group. De-dups on the recovery-URL token AND email|value. Summary dict."""
    token = token or get_token()
    if not token:
        return {"ok": False, "error": "No MONDAY_API_TOKEN configured"}
    try:
        checkouts = fetch_abandoned_checkouts(since_days=since_days)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "Shopify: " + str(e)[:200]}
    try:
        seen = abandoned_board_index(token)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "Monday: " + str(e)[:200]}
    created, would = [], []
    skipped_dupe = failed = 0
    for c in checkouts:
        key_t = "t:" + str(c.get("token") or "")
        key_e = f"e:{(c.get('email') or '').strip().lower()}|{_ac_valkey(c.get('total'))}"
        if key_t in seen or key_e in seen:
            skipped_dupe += 1
            continue
        seen.add(key_t)
        seen.add(key_e)                              # guard against dups within this run
        if dry_run:
            would.append(c["customer"])
            continue
        try:
            _create_abandoned_item(c, token)
            created.append(c["customer"])
        except Exception:  # noqa: BLE001
            failed += 1
    return {"ok": True, "dry_run": dry_run, "found": len(checkouts),
            "created": len(created), "would_add": len(would),
            "skipped_dupe": skipped_dupe, "failed": failed,
            "orders": (would if dry_run else created)}


# ---- Shopify DRAFT ORDERS → Quotes Tracker feed --------------------------------------------------
# Relay every Shopify draft order (incl. ones staff create by hand in Shopify) onto the Quotes Log,
# so the tracker is complete. TradeHub's own quotes already log there; dedup on the draft # stops
# anything being logged twice.
def fetch_shopify_drafts(since_days: int = 14) -> list[dict]:
    """OPEN Shopify draft orders in the window. Read-only, no read_customers scope (uses the draft's
    own email + billing/shipping address). Returns [{draft_no, id, url, admin_url, date, customer,
    email, phone, postcode, items_text, value_ex_vat}]."""
    import datetime as _dt
    store = get_secret("SHOPIFY_STORE")
    tok = shopify_products_token()
    since = (_dt.date.today() - _dt.timedelta(days=int(since_days))).isoformat()
    # draftOrders has no CREATED_AT sort key — filter by created_at in the query, don't sort.
    q = ("query($q:String!){draftOrders(first:100, query:$q){edges"
         "{node{id name createdAt email invoiceUrl totalPriceSet{shopMoney{amount}} "
         "subtotalPriceSet{shopMoney{amount}} billingAddress{name phone zip} "
         "shippingAddress{name phone zip} lineItems(first:30){edges{node{title quantity}}}}}}}")
    r = requests.post(f"https://{store}/admin/api/2024-10/graphql.json",
                      json={"query": q, "variables": {"q": f"status:open created_at:>={since}"}},
                      headers={"X-Shopify-Access-Token": tok, "Content-Type": "application/json"},
                      timeout=30)
    r.raise_for_status()
    payload = r.json()
    if payload.get("errors"):
        raise RuntimeError(f"Shopify error: {str(payload['errors'])[:200]}")
    out: list[dict] = []
    for e in payload.get("data", {}).get("draftOrders", {}).get("edges", []):
        n = e["node"]
        bill = n.get("billingAddress") or {}
        ship = n.get("shippingAddress") or {}
        email = (n.get("email") or "").strip()
        name = (ship.get("name") or bill.get("name") or email or "Customer").strip()
        val = float((n.get("subtotalPriceSet") or {}).get("shopMoney", {}).get("amount")
                    or (n.get("totalPriceSet") or {}).get("shopMoney", {}).get("amount") or 0)
        if val <= 0:                              # skip £0 / empty drafts (not a real quote)
            continue
        lines = [li["node"] for li in n.get("lineItems", {}).get("edges", [])]
        items_text = "\n".join(f"{int(l.get('quantity') or 1)} x {(l.get('title') or '').strip()}"
                               for l in lines if l.get("title"))
        _num = str(n.get("id") or "").split("/")[-1]
        out.append({"draft_no": n.get("name"), "id": n.get("id"), "url": n.get("invoiceUrl") or "",
                    "admin_url": f"https://{store}/admin/draft_orders/{_num}" if _num else "",
                    "date": (n.get("createdAt") or "")[:10], "customer": name, "email": email,
                    "phone": ship.get("phone") or bill.get("phone") or "",
                    "postcode": ship.get("zip") or bill.get("zip") or "",
                    "items_text": items_text, "value_ex_vat": round(val, 2)})
    return out


def quotes_log_draft_numbers(token: str | None = None) -> set:
    """Draft #s already on the Quotes Log (digits only, from text_mm5efxax) — for dedup."""
    import re as _re
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")
    seen: set = set()
    cursor = None
    for _ in range(25):
        q = ("query($b:[ID!],$c:String){boards(ids:$b){items_page(limit:200,cursor:$c){cursor items{"
             "column_values(ids:[\"text_mm5efxax\"]){text}}}}}")
        r = requests.post(MONDAY_API, json={"query": q, "variables": {
            "b": [str(QUOTES_LOG_BOARD_ID)], "c": cursor}},
            headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
        r.raise_for_status()
        p = r.json()
        if p.get("errors"):
            raise RuntimeError(f"Monday API error: {str(p['errors'])[:200]}")
        page = (((p.get("data") or {}).get("boards") or [{}])[0]).get("items_page", {})
        for it in page.get("items", []):
            for cv in it.get("column_values", []):
                d = _re.sub(r"\D", "", (cv.get("text") or ""))
                if d:
                    seen.add(d)
        cursor = page.get("cursor")
        if not cursor:
            break
    return seen


def run_quote_log_feed(since_days: int = 14, dry_run: bool = False, token: str | None = None) -> dict:
    """Relay OPEN Shopify draft orders onto the Quotes Log — any whose draft # isn't already there.
    De-dups on the draft number (digits). Logged as a 'Shopify draft' lead. Summary dict."""
    import re as _re
    token = token or get_token()
    if not token:
        return {"ok": False, "error": "No MONDAY_API_TOKEN configured"}
    try:
        drafts = fetch_shopify_drafts(since_days=since_days)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "Shopify: " + str(e)[:200]}
    try:
        seen = quotes_log_draft_numbers(token)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "Monday: " + str(e)[:200]}
    created, would = [], []
    skipped_dupe = failed = 0
    for d in drafts:
        key = _re.sub(r"\D", "", str(d.get("draft_no") or ""))
        if key and key in seen:
            skipped_dupe += 1
            continue
        if key:
            seen.add(key)
        if dry_run:
            would.append(d["draft_no"])
            continue
        try:
            create_quote_log_item(d["customer"], email=d.get("email"), phone=d.get("phone"),
                                  postcode=d.get("postcode"), value_ex_vat=d.get("value_ex_vat"),
                                  draft_no=d.get("draft_no"), stage="Quoted", lead="Shopify draft",
                                  enquiry_date=d.get("date"), token=token)
            created.append(d["draft_no"])
        except Exception:  # noqa: BLE001
            failed += 1
    return {"ok": True, "dry_run": dry_run, "found": len(drafts),
            "created": len(created), "would_add": len(would),
            "skipped_dupe": skipped_dupe, "failed": failed,
            "orders": (would if dry_run else created)}


def monday_asset_url(asset_id, token: str | None = None) -> str | None:
    """Temporary signed download URL for a Monday file asset."""
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")
    r = requests.post(MONDAY_API,
                      json={"query": "query($ids:[ID!]!){assets(ids:$ids){id public_url}}",
                            "variables": {"ids": [str(asset_id)]}},
                      headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
    r.raise_for_status()
    payload = r.json()
    if "errors" in payload:
        raise RuntimeError(f"Monday API error: {payload['errors']}")
    assets = payload.get("data", {}).get("assets", []) or []
    return assets[0]["public_url"] if assets else None


# Bump when the read_invoice_pdf PROMPT changes, so the durable parse cache re-reads once (then
# never re-pays). History: v3 = qty-column (not Units), Customer Ref / Customer purchase order;
# v4 = unit_price must be PER-UNIT (line total ÷ qty), not the whole-line amount (Molan).
INVOICE_PARSE_VERSION = 4


def read_invoice_pdf_bytes(pdf_bytes: bytes) -> dict:
    """Same as read_invoice_pdf but from raw PDF bytes (e.g. an email attachment) instead of a URL —
    used to validate a supplier ORDER CONFIRMATION attached to an email."""
    import base64
    return _read_invoice_b64(base64.standard_b64encode(pdf_bytes).decode())


def read_invoice_pdf(pdf_url: str) -> dict:
    """Read a supplier invoice PDF with Claude and return structured line items:
    {supplier, invoice_no, invoice_date, lines:[{sku, description, qty,
    unit_price, line_total}], subtotal_ex_vat, vat, total}. Prices ex-VAT, GBP."""
    import base64
    pdf = requests.get(pdf_url, timeout=60)
    pdf.raise_for_status()
    return _read_invoice_b64(base64.standard_b64encode(pdf.content).decode())


def _read_invoice_b64(b64: str) -> dict:
    """Parse a base64 PDF (invoice or order confirmation) with Claude into {lines, carriage, totals…}."""
    import json as _json
    import re

    key = get_secret("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("No ANTHROPIC_API_KEY configured")
    prompt = (
        "Read this supplier invoice carefully and extract the line items and totals. "
        "Reply with ONLY a JSON object, no other text:\n"
        '{"supplier":"...","invoice_no":"...","invoice_date":"YYYY-MM-DD",'
        '"customer_ref":"OUR order reference printed on the document — the customer order number, '
        'often a 4-6 digit number labelled Your Order / Customer Ref / Customer Order No / Your Ref '
        '(NOT the supplier\'s own sales-order/invoice number). null if none shown.",'
        '"branch_email":"any contact/branch/depot email address printed on the invoice, or null",'
        '"stock_warning":"quote VERBATIM any wording on the document that signals a stock problem or a '
        'delay — out of stock, back order/backordered, to follow, awaiting stock, on order, '
        'discontinued, no longer available, unavailable, lead time, or a line shown with 0 supplied / '
        'balance to follow. null if the whole order is in stock and nothing suggests a delay.",'
        '"lines":[{"sku":"the product/SKU code printed on the line","description":"...",'
        '"qty":<number>,"unit_price":<ex-VAT cost per unit>,"line_total":<ex-VAT line total>}],'
        '"carriage":<ex-VAT delivery/carriage/shipping/postage charge, or null>,'
        '"subtotal_ex_vat":<number>,"vat":<number>,"total":<number>}\n'
        "All prices are GBP. unit_price and line_total MUST be EX-VAT (the cost before VAT is "
        "added). CRITICAL: unit_price is the price of ONE single unit. Many invoices (e.g. Molan) "
        "show a line TOTAL for the whole quantity in the amount/net column, NOT a per-unit price — "
        "in that case set line_total to that amount and set unit_price = line_total ÷ qty. So for a "
        "line 'qty 3 ... £32.87' the £32.87 is the LINE TOTAL: line_total=32.87 and unit_price=10.96. "
        "NEVER put the whole-line total in unit_price. line_total should equal unit_price × qty. "
        "Use the product/SKU code exactly as printed on each line. Put any delivery, "
        "carriage, shipping or postage charge in 'carriage' — INCLUDING when it appears "
        "in the totals/summary section (e.g. 'Carriage Net') rather than the line-item table. "
        "CARRIAGE MUST BE THE NET (EX-VAT) AMOUNT — the figure in the goods/net column of the "
        "carriage line (e.g. a 'Carriage Net £23.74'). NEVER use the VAT amount, the VAT-inclusive / "
        "gross carriage, or a combined 'carriage + VAT' or total figure. If the invoice shows both a "
        "net and a gross carriage, take the NET one. If a "
        "value is genuinely absent use null. Do not invent or merge lines. "
        "qty is the LINE QUANTITY — how many of that line were ordered/supplied (the 'Qty' column). "
        "Some invoices (e.g. C Tie) ALSO show a 'Units' / pack-size / 'Units per pack' column, e.g. "
        "a 'Box of 100' line with Units 1000 but Qty 1 — in that case qty is 1 (the Qty column), "
        "NEVER the Units/pack count. If only one quantity column exists, use it. "
        "Some invoices (e.g. Nuie / Ultra Finishing) list a priced PARENT product followed by the "
        "components included in it on indented lines whose code is prefixed with '..' (for example "
        "'..WRSB700G', '..WRSF018') and which have NO price — for those component lines KEEP the "
        "'..' prefix in the sku and set unit_price and line_total to null (the price belongs to the "
        "parent product above)."
    )
    body = {
        "model": INVOICE_MODEL, "max_tokens": 2500,
        "messages": [{"role": "user", "content": [
            {"type": "document",
             "source": {"type": "base64", "media_type": "application/pdf", "data": b64}},
            {"type": "text", "text": prompt}]}],
    }
    r = requests.post(ANTHROPIC_API,
                      headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                               "content-type": "application/json"},
                      json=body, timeout=150)
    if r.status_code >= 400:                    # surface the real Anthropic error (size, pages, etc.)
        raise RuntimeError(f"Anthropic {r.status_code}: {r.text[:250]}")
    resp = r.json()
    _track_usage(INVOICE_MODEL, "invoice_read", resp)
    blocks = resp.get("content", [])
    txt = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        raise RuntimeError("Could not read the invoice PDF")
    return _json.loads(m.group(0))


# ---------------------------------------------------------------------------
# Native invoice IMPORT (replaces the ~24 Make "Process Invoices - <supplier>"
# scenarios). All supplier invoices arrive in ONE mailbox — accounts@ — each in
# its own subfolder. The importer scans those folders, reads each new PDF with
# Claude (same schema Make used), matches the order by number, and creates the
# invoice subitem (total / due date / Needs Review / PDF). See invoice_import.py
# for the orchestration + de-dup; these are the building blocks.
# ---------------------------------------------------------------------------
INVOICE_IMPORT_MAILBOX = "accounts@tradesuperstoreonline.co.uk"
INVOICE_IMPORT_MODEL = INVOICE_MODEL     # capable model — it reads a PDF

# The exact extraction contract the Make scenarios used, so the native parse is a
# like-for-like replacement (invoice + credit note, negatives for credit notes,
# po_number stripped to the bare reference).
_INVOICE_HEADER_SYSTEM = (
    "You are an invoice and credit note data extractor. You will receive a PDF document. "
    "Return ONLY a valid JSON object matching this schema. No preamble, no markdown, no code "
    "fences. Use null for missing fields. NEVER use placeholder strings like \"N/A\", \"Not "
    "provided\", \"Unknown\", \"see attached\", \"TBC\", or similar - if a field is not present or "
    "not legible, return null. Dates as YYYY-MM-DD. Currency as ISO 4217. Numbers as plain numerics "
    "without symbols or commas. Set document_type to one of: \"invoice\" (standard charge for "
    "goods/services), \"credit_note\" (a credit note, credit memo, refund, or adjustment - "
    "recognise these by explicit text such as \"Credit Note\", \"Credit Memo\", \"Refund\", or by "
    "all-negative line items reducing a previous invoice; IMPORTANT - suppliers often reuse their "
    "invoice template for credit notes so the header may still say \"INVOICE\" - always check the "
    "body of the document for the true type), \"statement\" (a statement of account), or \"other\" "
    "for anything else. For credit notes, total, subtotal, and vat_amount MUST be returned as "
    "negative numbers. If the document already shows negative amounts, return them as negative (do "
    "not double-negate). If the document shows positive amounts but is labelled as a credit, convert "
    "them to negative. The po_number field is OUR purchase-order / order reference printed on the "
    "document — it is normally a 4-to-6 digit number (e.g. 30807, 28573). It may be labelled in many "
    "ways: \"PO\", \"P/O\", \"PO#\", \"PO Number\", \"Order\", \"Order No\", \"Your Order\", \"Your "
    "Ref\", \"Customer Ref\", \"Cust Ref\", \"Customer Order\", \"Customer Purchase Order\", "
    "\"Customer purchase order N°\", \"Customer PO\", \"Customer Reference\", \"Reference\", "
    "\"Ref\", or \"#\". Return ONLY the reference value itself, stripped of the label/prefix — e.g. "
    "\"Customer purchase order N°: 30666\" becomes \"30666\", \"Customer Ref 30807\" becomes "
    "\"30807\", \"PO26222\" becomes \"26222\", \"P/O 26226-1\" becomes "
    "\"26226-1\". Do NOT return the supplier's own invoice number, account code, or VAT number as the "
    "po_number. If there is genuinely no such order/customer reference, set po_number to null. "
    "These are drop-ship invoices, so the invoice usually shows a DELIVERY / 'Deliver to' / 'Ship "
    "to' / 'Consignee' / 'Delivery Address' block that is OUR CUSTOMER (not Trade Superstore Online, "
    "and not the supplier). Return that delivery recipient's name as customer_name and their postcode "
    "as customer_postcode. IMPORTANT: the recipient name may be a PERSON, a COMPANY, a builder/trade "
    "name, or a SITE/PROJECT name (e.g. 'Plot 4 Oakfield', 'c/o Smith Builders') — capture whatever "
    "name is printed on the top line of that delivery block; do NOT return null just because it isn't "
    "a person's name. Always return customer_postcode if a postcode appears anywhere in that delivery "
    "block, even when you cannot make out the name. Only set a field to null if the delivery block is "
    "genuinely absent or shows ONLY Trade Superstore Online's or the supplier's own address. "
    "Schema: {\"document_type\": string, \"supplier_name\": "
    "string|null, \"invoice_number\": string|null, \"invoice_date\": string|null, \"due_date\": "
    "string|null, \"po_number\": string|null, \"customer_name\": string|null, "
    "\"customer_postcode\": string|null, \"currency\": string|null, \"subtotal\": number|null, "
    "\"vat_amount\": number|null, \"total\": number|null}"
)


def parse_invoice_header(pdf_b64: str) -> dict:
    """Read a supplier invoice/credit-note PDF (base64) with Claude and return the HEADER fields
    the importer needs: {document_type, supplier_name, invoice_number, invoice_date, due_date,
    po_number, currency, subtotal, vat_amount, total}. Same contract the Make scenarios used.
    Raises if ANTHROPIC_API_KEY is missing or the model returns no JSON."""
    import json as _json
    import re
    key = get_secret("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("No ANTHROPIC_API_KEY configured")
    body = {
        "model": INVOICE_IMPORT_MODEL, "max_tokens": 1500,  # tracked as feature "invoice_import"
        "system": _INVOICE_HEADER_SYSTEM,
        "messages": [{"role": "user", "content": [
            {"type": "document",
             "source": {"type": "base64", "media_type": "application/pdf", "data": pdf_b64}},
            {"type": "text", "text": "Extract the fields and return the JSON object."}]}],
    }
    r = requests.post(ANTHROPIC_API,
                      headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                               "content-type": "application/json"},
                      json=body, timeout=150)
    if r.status_code >= 400:                    # surface the real Anthropic error (size, pages, etc.)
        raise RuntimeError(f"Anthropic {r.status_code}: {r.text[:250]}")
    resp = r.json()
    _track_usage(INVOICE_IMPORT_MODEL, "invoice_import", resp)
    blocks = resp.get("content", [])
    txt = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        raise RuntimeError("Could not read the invoice PDF")
    return _json.loads(m.group(0))


def list_mail_folders_tree(mailbox: str, token: str | None = None, max_folders: int = 2000) -> list:
    """Every mail folder in a mailbox as [{id, name, path, count, unread, has_children}] — used to
    discover which accounts@ subfolders hold supplier invoices (so the importer can scan them by
    name). Walks the whole tree once."""
    token = token or ms_token()
    out: list = []
    queue = [(f, "") for f in _graph_children(mailbox, None, token)]
    visited = 0
    while queue and visited < max_folders:
        visited += 1
        f, parent_path = queue.pop(0)
        name = f.get("displayName") or ""
        path = f"{parent_path}/{name}" if parent_path else name
        out.append({"id": f["id"], "name": name, "path": path,
                    "count": f.get("totalItemCount", 0), "unread": f.get("unreadItemCount", 0),
                    "has_children": bool(f.get("childFolderCount", 0))})
        if f.get("childFolderCount", 0) > 0:
            queue += [(c, path) for c in _graph_children(mailbox, f["id"], token)]
    return out


def list_child_folders(mailbox: str, parent_name: str, token: str | None = None) -> list:
    """The subfolders under the folder called `parent_name` (e.g. Inbox's 'Suppliers') as
    [{id, name, path, count}] — the per-supplier invoice folders to scan. [] if the parent isn't
    found. Matches parent by name anywhere in the tree (case/space-insensitive)."""
    token = token or ms_token()
    target = _norm(parent_name)
    parent = None
    for f in list_mail_folders_tree(mailbox, token=token):
        if _norm(f["name"]) == target:
            parent = f
            break
    if not parent:
        return []
    return [{"id": c["id"], "name": c.get("displayName") or "",
             "path": f"{parent['path']}/{c.get('displayName')}",
             "count": c.get("totalItemCount", 0)}
            for c in _graph_children(mailbox, parent["id"], token)]


def list_folder_invoice_messages(mailbox: str, folder_id: str, limit: int = 50,
                                 token: str | None = None, since_days: int | None = None) -> list:
    """Recent messages in a folder (by id) that HAVE attachments → [{id, internet_id, subject,
    from, received, has_attachments}]. Newest first. `since_days` limits to emails received within
    the last N days (we only ever want recent invoices — old ones were done by Make). Used by the
    importer to find invoice emails."""
    from datetime import datetime as _dtm, timedelta as _td, timezone as _tz
    token = token or ms_token()
    cutoff = (_dtm.now(_tz.utc) - _td(days=since_days)) if since_days else None
    # NOTE: Graph rejects ($filter hasAttachments) + ($orderby) together with a 400 ("too complex"),
    # so we sort newest-first and filter (attachments + date) in code instead.
    r = requests.get(
        f"{GRAPH}/users/{mailbox}/mailFolders/{folder_id}/messages",
        headers={"Authorization": f"Bearer {token}"},
        params={"$top": str(limit), "$orderby": "receivedDateTime desc",
                "$select": "id,internetMessageId,subject,from,receivedDateTime,hasAttachments"},
        timeout=30,
    )
    r.raise_for_status()
    out = []
    for m in r.json().get("value", []):
        rec = m.get("receivedDateTime") or ""
        if cutoff and rec:
            try:
                if _dtm.fromisoformat(rec.replace("Z", "+00:00")) < cutoff:
                    break            # ordered newest-first → everything after is older too
            except ValueError:
                pass
        if not m.get("hasAttachments"):
            continue
        frm = (((m.get("from") or {}).get("emailAddress") or {}).get("address") or "").lower()
        out.append({"id": m.get("id"), "internet_id": m.get("internetMessageId") or m.get("id"),
                    "subject": (m.get("subject") or "").strip(), "from": frm,
                    "received": rec, "has_attachments": True})
    return out


def fetch_message_pdf_attachments(mailbox: str, message_id: str, token: str | None = None,
                                  max_bytes: int = 8_000_000, max_items: int = 6,
                                  exts: tuple = (".pdf",)) -> list:
    """A message's attachments as [{name, bytes}], filtered to `exts` (default PDF only — the invoice
    importer's behaviour is unchanged). Statement auto-reconcile passes a wider set (pdf/xlsx/csv),
    since Travis Perkins & others send statements as Excel. Two-step (list without contentBytes, then
    download each) — selecting contentBytes on the attachments collection 400s (it lives on the
    fileAttachment subtype)."""
    import base64 as _b64
    token = token or ms_token()
    exts = tuple(e.lower() for e in exts)
    r = requests.get(f"{GRAPH}/users/{mailbox}/messages/{message_id}/attachments",
                     headers={"Authorization": f"Bearer {token}"},
                     params={"$select": "id,name,contentType,size"}, timeout=30)
    r.raise_for_status()
    out = []
    for a in r.json().get("value", []):
        ctype = (a.get("contentType") or "").split(";")[0].strip().lower()
        nm = a.get("name") or ""
        is_pdf = ctype == "application/pdf" or nm.lower().endswith(".pdf")
        if not (nm.lower().endswith(exts) or (".pdf" in exts and is_pdf)):
            continue
        if (a.get("size") or 0) > max_bytes:
            continue
        dr = requests.get(
            f"{GRAPH}/users/{mailbox}/messages/{message_id}/attachments/{a['id']}",
            headers={"Authorization": f"Bearer {token}"}, timeout=60)
        dr.raise_for_status()
        data = dr.json().get("contentBytes")
        if data:
            raw = _b64.b64decode(data)
        else:                                   # not a file attachment → pull raw bytes
            rv = requests.get(
                f"{GRAPH}/users/{mailbox}/messages/{message_id}/attachments/{a['id']}/$value",
                headers={"Authorization": f"Bearer {token}"}, timeout=60)
            rv.raise_for_status()
            raw = rv.content
        out.append({"name": nm or "invoice.pdf", "bytes": raw})
        if len(out) >= max_items:
            break
    return out


def suggest_orders_by_amount(total, supplier: str | None = None, token: str | None = None,
                             tol: float = 0.02) -> list:
    """Suggest live orders a (failed-import) invoice might belong to, by matching its amount against
    the order's cost (£ to supplier, numbers6) or value (£ to us, numbers48). Read-only; returns
    [{order_no, name, group, supplier, cost, value, matched_on, supplier_match}] best-first. Used as
    a CONFIRM-FIRST hint — nothing is attached automatically."""
    try:
        amt = round(float(total), 2)
    except (TypeError, ValueError):
        return []
    if amt <= 0:
        return []
    token = token or get_token()
    # Try a few string forms of the amount (Monday stores numbers as plain strings).
    vals = list({f"{amt:.2f}", f"{amt:g}", str(amt), str(int(amt)) if amt == int(amt) else f"{amt:.2f}"})
    q = ('query($b:ID!,$vals:[String]!,$col:String!){items_page_by_column_values(board_id:$b,'
         'limit:25,columns:[{column_id:$col,column_values:$vals}]){items{id name group{title} '
         'column_values(ids:["text_mkv6z0nt","dropdown_mkyqdeqd","numbers6","numbers48"]){id text}}}}')
    sup_norm = re.sub(r"[^a-z0-9]", "", (supplier or "").lower())
    seen, out = set(), []
    for col, matched_on in (("numbers6", "cost"), ("numbers48", "value")):
        try:
            data = _monday_gql(q, {"b": str(ORDERS_BOARD_ID), "vals": vals, "col": col}, token)
        except Exception:  # noqa: BLE001
            continue
        for it in (((data.get("items_page_by_column_values") or {}).get("items")) or []):
            if it["id"] in seen:
                continue
            cv = {c["id"]: (c.get("text") or "") for c in (it.get("column_values") or [])}
            def _num(x):
                try:
                    return round(float(re.sub(r"[^0-9.\-]", "", x)), 2)
                except (TypeError, ValueError):
                    return None
            cost, value = _num(cv.get("numbers6")), _num(cv.get("numbers48"))
            if not ((cost is not None and abs(cost - amt) <= tol)
                    or (value is not None and abs(value - amt) <= tol)):
                continue
            seen.add(it["id"])
            osup = cv.get("dropdown_mkyqdeqd") or ""
            out.append({"order_no": cv.get("text_mkv6z0nt") or it.get("name"), "name": it.get("name"),
                        "group": (it.get("group") or {}).get("title"), "supplier": osup, "cost": cost,
                        "value": value, "matched_on": matched_on,
                        "supplier_match": bool(sup_norm) and sup_norm in re.sub(r"[^a-z0-9]", "", osup.lower())})
    out.sort(key=lambda r: (not r["supplier_match"], r["matched_on"] != "cost"))
    return out[:8]


def search_mail_messages(mailbox: str, query: str, top: int = 25,
                         token: str | None = None) -> list:
    """Search a mailbox for messages matching `query` (Graph $search over subject/body/from/
    attachment names). Returns [{id, subject, from, received, has_attachments}] newest-first-ish.
    Used to locate an invoice email when its PDF is missing from Monday."""
    token = token or ms_token()
    q = (query or "").strip()
    if not q:
        return []
    r = requests.get(
        f"{GRAPH}/users/{mailbox}/messages",
        headers={"Authorization": f"Bearer {token}", "ConsistencyLevel": "eventual"},
        params={"$search": f'"{q}"', "$top": str(int(top)),
                "$select": "id,subject,from,receivedDateTime,hasAttachments"},
        timeout=30)
    r.raise_for_status()
    out = []
    for m in r.json().get("value", []):
        out.append({"id": m.get("id"), "subject": m.get("subject") or "",
                    "from": (((m.get("from") or {}).get("emailAddress") or {}).get("address") or ""),
                    "received": m.get("receivedDateTime"),
                    "has_attachments": bool(m.get("hasAttachments"))})
    return out


def find_invoice_pdf_in_mail(invoice_no: str, supplier: str | None = None,
                             mailbox: str = INVOICE_IMPORT_MAILBOX,
                             token: str | None = None) -> dict | None:
    """Hunt the accounts@ mailbox for an invoice's PDF when it's missing from Monday. Searches on the
    invoice number (then the supplier as a fallback), and returns the best-matching PDF as
    {name, bytes, subject, from} — preferring a PDF whose filename contains the invoice number.
    None if nothing suitable is found. Read-only."""
    token = token or ms_token()
    inv_norm = re.sub(r"[^a-z0-9]", "", (invoice_no or "").lower())
    queries = [q for q in (invoice_no, supplier) if q and str(q).strip()]
    seen_msgs = set()
    fallback = None
    for query in queries:
        try:
            msgs = search_mail_messages(mailbox, str(query), top=25, token=token)
        except Exception:  # noqa: BLE001
            continue
        for m in msgs:
            if not m.get("has_attachments") or m["id"] in seen_msgs:
                continue
            seen_msgs.add(m["id"])
            try:
                pdfs = fetch_message_pdf_attachments(mailbox, m["id"], token=token, max_items=6)
            except Exception:  # noqa: BLE001
                continue
            for p in pdfs:
                name_norm = re.sub(r"[^a-z0-9]", "", (p.get("name") or "").lower())
                hit = {"name": p["name"], "bytes": p["bytes"], "subject": m["subject"],
                       "from": m["from"]}
                if inv_norm and inv_norm in name_norm:      # filename carries the invoice no → best
                    return hit
                if fallback is None:                        # keep the first PDF as a weaker fallback
                    fallback = hit
    return fallback


def find_order_item_by_number(order_no: str, token: str | None = None) -> dict | None:
    """Find an order on the Orders board by its order number (column text_mkv6z0nt).
    Returns {id, name} of the first match, or None. Used to attach an imported invoice as a
    subitem of the right order."""
    order_no = (order_no or "").strip()
    if not order_no:
        return None
    q = ("query($b:ID!,$col:String!,$val:String!){items_page_by_column_values(board_id:$b,"
         "limit:5,columns:[{column_id:$col,column_values:[$val]}]){items{id name}}}")
    data = _monday_gql(q, {"b": str(ORDERS_BOARD_ID), "col": "text_mkv6z0nt", "val": order_no}, token)
    items = ((data.get("items_page_by_column_values") or {}).get("items") or [])
    return {"id": items[0]["id"], "name": items[0].get("name")} if items else None


def find_order_items_by_number(order_no: str, token: str | None = None) -> list:
    """All order items that share this order's BASE number — the number itself and its split
    siblings (e.g. '31146', '31146-1', '31146-2') — each with its supplier. Lets an imported invoice
    be attached to the split line whose SUPPLIER matches the invoice, so a Decor8 invoice never lands
    on the Nuie line and vice versa. Returns [{id, name, order_no, supplier}]."""
    import re as _re
    num = (order_no or "").strip()
    if not num:
        return []
    base = _re.sub(r"-\d+$", "", num)             # 31146-1 → 31146 (base for the whole split)
    q = ('query($b:ID!,$v:String!){boards(ids:[$b]){items_page(limit:25,query_params:{rules:['
         '{column_id:"text_mkv6z0nt",compare_value:[$v],operator:contains_text}]}){items{id name '
         'column_values(ids:["text_mkv6z0nt","dropdown_mkyqdeqd"]){id text}}}}}')
    try:
        data = _monday_gql(q, {"b": str(ORDERS_BOARD_ID), "v": base}, token)
    except Exception:  # noqa: BLE001
        return []
    items = ((((data.get("boards") or [{}])[0]).get("items_page") or {}).get("items") or [])
    out = []
    for it in items:
        cv = {c["id"]: (c.get("text") or "") for c in (it.get("column_values") or [])}
        ono = (cv.get("text_mkv6z0nt") or "").strip()
        # contains-match can over-reach (e.g. base '3114' catching '31140'); keep only the exact
        # base or a real 'base-<n>' split sibling.
        if ono == base or _re.fullmatch(_re.escape(base) + r"-\d+", ono):
            out.append({"id": it["id"], "name": it.get("name"), "order_no": ono,
                        "supplier": (cv.get("dropdown_mkyqdeqd") or "").strip()})
    return out


def find_orders_by_customer(name, postcode=None, token: str | None = None, limit: int = 25) -> list:
    """Orders matching a customer NAME (and, if given, POSTCODE) — to attach an invoice that has NO
    PO number. Loose name match on the Customer Name column; when a postcode is given it must appear
    in the order's address. Returns [{id, name, order_no, supplier, customer, total, postcode_match}]."""
    import re as _re
    nm = (name or "").strip()
    if not nm:
        return []
    token = token or get_token()
    pc = _re.sub(r"[^a-z0-9]", "", (postcode or "").lower())
    q = ('query($b:ID!,$v:String!){boards(ids:[$b]){items_page(limit:%d,query_params:{rules:['
         '{column_id:"text2",compare_value:[$v],operator:contains_text}]}){items{id name '
         'column_values(ids:["text_mkv6z0nt","dropdown_mkyqdeqd","text2","customer_address8",'
         '"numbers48"]){id text}}}}}' % int(limit))
    try:
        data = _monday_gql(q, {"b": str(ORDERS_BOARD_ID), "v": nm}, token)
    except Exception:  # noqa: BLE001
        return []
    items = ((((data.get("boards") or [{}])[0]).get("items_page") or {}).get("items") or [])
    out = []
    for it in items:
        cv = {c["id"]: (c.get("text") or "") for c in (it.get("column_values") or [])}
        addr = _re.sub(r"[^a-z0-9]", "", (cv.get("customer_address8") or "").lower())
        pcm = bool(pc) and pc in addr
        if pc and not pcm:                 # a postcode was given → require it to match
            continue
        try:
            tot = float(_re.sub(r"[^0-9.\-]", "", cv.get("numbers48") or ""))
        except (TypeError, ValueError):
            tot = None
        out.append({"id": it["id"], "name": it.get("name"),
                    "order_no": (cv.get("text_mkv6z0nt") or "").strip(),
                    "supplier": (cv.get("dropdown_mkyqdeqd") or "").strip(),
                    "customer": (cv.get("text2") or "").strip(), "total": tot, "postcode_match": pcm})
    return out


def find_order_by_subitem_invoice_no(invoice_no, token: str | None = None) -> dict | None:
    """Find the ORDER a given invoice number is logged under: search the Subitems board for a
    subitem whose name contains that number and return its parent order {id, name, order_no}, or
    None. Used to attach a CREDIT NOTE to the same order as the invoice it credits — credit notes
    reference the ORIGINAL invoice number, not our PO. Exact invoice-number match wins over a loose
    contains-match."""
    import re as _re
    num = str(invoice_no or "").strip()
    if not num:
        return None

    def _n(s):
        return _re.sub(r"[^a-z0-9]", "", (s or "").lower())

    q = ('query($b:ID!,$v:String!){boards(ids:[$b]){items_page(limit:15,query_params:{rules:['
         '{column_id:"name",compare_value:[$v],operator:contains_text}]}){items{id name '
         'parent_item{id name column_values(ids:["text_mkv6z0nt"]){id text}}}}}}')
    try:
        data = _monday_gql(q, {"b": str(SUBITEMS_BOARD_ID), "v": num}, token)
    except Exception:  # noqa: BLE001
        return None
    items = ((((data.get("boards") or [{}])[0]).get("items_page") or {}).get("items") or [])
    best = None
    for it in items:
        par = it.get("parent_item") or {}
        if not par.get("id"):
            continue
        ono = next((cv.get("text") for cv in (par.get("column_values") or [])
                    if cv.get("id") == "text_mkv6z0nt"), "") or ""
        cand = {"id": par["id"], "name": par.get("name") or "", "order_no": ono}
        if _n(it.get("name")) == _n(num):        # exact invoice-number match wins
            return cand
        best = best or cand                       # else keep the first contains-match
    return best


def order_subitem_invoice_numbers(order_item_id, token: str | None = None) -> list:
    """The invoice numbers (subitem names) already logged under an order → [name, …]. Used to skip
    an invoice whose number is ALREADY on the order (a re-sent email, or one Make already created),
    so the importer never creates a duplicate subitem for the same invoice."""
    data = _monday_gql("query($i:[ID!]){items(ids:$i){subitems{name}}}",
                       {"i": [str(order_item_id)]}, token)
    subs = (((data.get("items") or [{}])[0]).get("subitems") or [])
    return [(s.get("name") or "").strip() for s in subs if s.get("name")]


def order_subitem_ids(order_item_id, token: str | None = None) -> list:
    """The subitem ids (invoices/credit notes) logged under an order → [id, …]. Used when a split
    part is created by DUPLICATING another part: Monday's duplicate_item copies the original's
    subitems across, so the new part would otherwise inherit the first supplier's invoice — this
    lists them so they can be stripped before the part gets its own invoice."""
    data = _monday_gql("query($i:[ID!]){items(ids:$i){subitems{id}}}",
                       {"i": [str(order_item_id)]}, token)
    subs = (((data.get("items") or [{}])[0]).get("subitems") or [])
    return [str(s.get("id")) for s in subs if s.get("id")]


def create_invoice_subitem(parent_item_id, invoice_no: str, total, due_date: str | None = None,
                           invoice_date: str | None = None, status_label: str = "Needs Review",
                           token: str | None = None) -> dict:
    """Create the invoice subitem under an order — the native replacement for the Make
    createSubitem step. Sets total (numbers4), Payment Status (status7__1), the invoice date
    (date_mm3d1ear) and, if given, the due date (date0). Returns {id, board_id}. The PDF is
    attached separately via add_pdf_to_subitem_file. Raises on Monday error.

    Invoice date is ALWAYS set — if none was read from the PDF, it defaults to today (Daniela
    2026-09-29: there must always be an invoice date)."""
    import datetime as _dt
    import json as _json
    inv_date = str(invoice_date)[:10] if invoice_date else _dt.date.today().isoformat()
    cv: dict = {"status7__1": {"label": status_label},
                "date_mm3d1ear": {"date": inv_date}}
    if isinstance(total, (int, float)):
        cv["numbers4"] = total
    if due_date:
        cv["date0"] = {"date": str(due_date)[:10]}
    q = ("mutation($p:ID!,$n:String!,$cv:JSON!){create_subitem(parent_item_id:$p,item_name:$n,"
         "column_values:$cv,create_labels_if_missing:false){id board{id}}}")
    data = _monday_gql(q, {"p": str(parent_item_id), "n": (invoice_no or "invoice")[:255],
                           "cv": _json.dumps(cv)}, token)
    sub = data.get("create_subitem") or {}
    return {"id": sub.get("id"), "board_id": (sub.get("board") or {}).get("id")}


def add_pdf_to_subitem_file(subitem_id, pdf_bytes: bytes, filename: str,
                            column_id: str = "file_mm38gx3j", token: str | None = None) -> bool:
    """Attach the invoice PDF to the subitem's file column (file_mm38gx3j), then VERIFY the byte
    size read back (never trust the upload response). Returns True on verified success."""
    token = token or get_token()
    want = len(pdf_bytes)
    q = ('mutation ($file: File!){add_file_to_column(item_id:%s,column_id:"%s",file:$file){id}}'
         % (int(subitem_id), column_id))
    r = requests.post("https://api.monday.com/v2/file", headers={"Authorization": token},
                      data={"query": q, "map": '{"file":"variables.file"}'},
                      files={"file": (filename, pdf_bytes, "application/pdf")}, timeout=180)
    r.raise_for_status()
    if "errors" in r.json():
        raise RuntimeError(f"Monday rejected invoice PDF upload: {r.json()['errors']}")
    d = _monday_gql("query($i:[ID!]){items(ids:$i){assets{name file_size}}}",
                    {"i": [str(subitem_id)]}, token)
    for a in (((d.get("items") or [{}])[0]).get("assets") or []):
        try:
            sz = int(a.get("file_size") or 0)
        except (TypeError, ValueError):
            sz = 0
        if a.get("name") == filename and abs(sz - want) <= 2:
            return True
    return False


def find_or_create_mail_folder(mailbox: str, name: str, token: str | None = None,
                               create: bool = True) -> str | None:
    """Return the id of the mailbox folder called `name` (searched anywhere in the tree), creating
    it at the mailbox root if it doesn't exist. Used for the fixed 'Fully Processed - Claude'
    archive folder so processed invoice emails always land in one place, and for the per-person
    supplier-reply folders (MS/MC/RJ). `create=False` only looks it up (no side effects — used by
    dry-runs). None on failure / not found."""
    token = token or ms_token()
    target = _norm(name)
    try:
        for f in list_mail_folders_tree(mailbox, token=token):
            if _norm(f["name"]) == target:
                return f["id"]
    except Exception:  # noqa: BLE001
        pass
    if not create:
        return None
    try:
        r = requests.post(f"{GRAPH}/users/{mailbox}/mailFolders",
                          headers={"Authorization": f"Bearer {token}",
                                   "Content-Type": "application/json"},
                          json={"displayName": name}, timeout=20)
        r.raise_for_status()
        return r.json().get("id")
    except Exception:  # noqa: BLE001
        return None


def move_message_to_folder(mailbox: str, message_id: str, dest_folder_id: str,
                           token: str | None = None) -> bool:
    """Move a processed invoice email to a 'done' folder (optional — the importer's real de-dup is
    in the database). Needs Mail.ReadWrite. Returns True on success."""
    token = token or ms_token()
    r = requests.post(f"{GRAPH}/users/{mailbox}/messages/{message_id}/move",
                      headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                      json={"destinationId": dest_folder_id}, timeout=30)
    r.raise_for_status()
    return True


# ---------------------------------------------------------------------------
# Native email TRIAGE (replaces the Make "Outlook Triage NEW" scenario). Watch
# one inbox folder, ask Claude to classify each email into a fixed set of
# categories (+ which team member owns a supplier reply), and move it to the
# matching Outlook folder. See email_triage.py for the orchestration; these are
# the building blocks. Cost is a few Claude tokens per email (no Make operations).
# ---------------------------------------------------------------------------
TRIAGE_MAILBOX = "hello@tradesuperstoreonline.co.uk"     # the shared inbox that gets triaged
TRIAGE_INBOX_FOLDER = "Inbox"                            # folder watched for new mail
TRIAGE_MODEL = "claude-haiku-4-5"                        # cheap + fast — classification is text-only
                                                        # (NO date suffix — the API 400s on those)


def list_folder_messages_full(mailbox: str, folder_id: str, limit: int = 60,
                              token: str | None = None, since_days: int | None = None) -> list:
    """Recent messages in a folder (by id) as [{id, internet_id, subject, from, received, body}],
    newest first, WITH the plain-text body (for triage classification). Unlike
    list_folder_invoice_messages this returns ALL messages, not only ones with attachments. The
    `Prefer: outlook.body-content-type="text"` header makes Graph return the body as plain text
    (far cheaper on tokens than HTML). `since_days` limits to the last N days."""
    from datetime import datetime as _dtm, timedelta as _td, timezone as _tz
    token = token or ms_token()
    cutoff = (_dtm.now(_tz.utc) - _td(days=since_days)) if since_days else None
    r = requests.get(
        f"{GRAPH}/users/{mailbox}/mailFolders/{folder_id}/messages",
        headers={"Authorization": f"Bearer {token}",
                 "Prefer": 'outlook.body-content-type="text"'},
        params={"$top": str(limit), "$orderby": "receivedDateTime desc",
                "$select": "id,internetMessageId,subject,from,receivedDateTime,body,flag"},
        timeout=45,
    )
    r.raise_for_status()
    out = []
    for m in r.json().get("value", []):
        rec = m.get("receivedDateTime") or ""
        if cutoff and rec:
            try:
                if _dtm.fromisoformat(rec.replace("Z", "+00:00")) < cutoff:
                    break            # ordered newest-first → everything after is older too
            except ValueError:
                pass
        frm = (((m.get("from") or {}).get("emailAddress") or {}).get("address") or "").lower()
        body = ((m.get("body") or {}).get("content") or "")
        flagged = ((m.get("flag") or {}).get("flagStatus") or "").lower() == "flagged"
        out.append({"id": m.get("id"), "internet_id": m.get("internetMessageId") or m.get("id"),
                    "subject": (m.get("subject") or "").strip(), "from": frm,
                    "received": rec, "body": body, "flagged": flagged})
    return out


def set_message_flag(mailbox: str, message_id: str, token: str | None = None) -> bool:
    """Set the Outlook follow-up flag on a message (so a human sees it needs attention)."""
    token = token or ms_token()
    r = requests.patch(f"{GRAPH}/users/{mailbox}/messages/{message_id}",
                       headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                       json={"flag": {"flagStatus": "flagged"}}, timeout=30)
    r.raise_for_status()
    return True


# The exact triage contract the Make "Outlook Triage NEW" scenario used, so the native classifier is
# a like-for-like replacement (same categories, same thread-ownership logic).
_TRIAGE_SYSTEM = (
    "You are an email triage assistant for a small order management team. Your only job is to "
    "classify incoming emails and return a JSON object with three fields: category, "
    "is_reply_to_our_thread, and thread_owner. Do not reply to the email. Do not summarise it. Only "
    "classify.\n\n"
    "CATEGORIES:\n"
    "- supplier_with_eta: Email from a supplier containing a clear delivery date or ETA for an order "
    "— INCLUDING an auto-generated supplier despatch/delivery notification that names a specific "
    "order number AND a delivery date (e.g. Molan's \"Your order 1748566 will be delivered on "
    "21/09/2026\", or \"Your order N is out for delivery / arriving on <date>\"). These are "
    "supplier_with_eta, NEVER automated_system — the delivery date is important information we need\n"
    "- supplier_no_eta: Email from a supplier with no clear delivery date — acknowledgements, "
    "queries, delays without dates, delivery notes, despatch confirmations without a delivery date, "
    "credit notes, invoices, supplier replies asking for more info, supplier-to-supplier rep "
    "enquiries, AND an inbound QUOTE/PRICE FROM ONE OF OUR SUPPLIERS (a supplier we buy from — e.g. "
    "GAP, Markovitz, Squaredeal, Molan, UPB, National Plastics — giving US a price for goods we asked "
    "them to price or source). A supplier quoting US is a SUPPLIER email, NOT a customer quote\n"
    "- customer_after_sales: Customer reporting a problem with a delivered order — damaged goods, "
    "missing items, wrong item, quality issue, confusion about a replacement or collection, partially "
    "delivered orders OR a customer thanking/confirming a delivery has been received\n"
    "- customer_new_order_or_quote: A CUSTOMER (a buyer of ours, NOT one of our suppliers) enquiring "
    "about an UNPLACED order — asking US for a quote/price, product availability, product specs, "
    "discount codes, sample requests, pre-purchase queries, confirming intent to proceed with a new "
    "order, OR declining to place an order. A quote is only this category when a CUSTOMER is asking "
    "US for a price — if one of OUR SUPPLIERS is quoting US, that is supplier_no_eta, never this\n"
    "- customer_pre_delivery_question: Customer has ALREADY placed an order that has not yet been "
    "delivered, and is asking a question about it — amendments, changes, additions, queries about an "
    "in-flight order that is not specifically chasing the delivery date. Any partially delivered "
    "orders where customers are chasing outstanding/missing items should not land here, they should "
    "be put into customer_after_sales\n"
    "- customer_delivery_chase: Customer asking where their order is or when it will arrive, OR "
    "threatening to cancel IF they don't get an ETA\n"
    "- customer_returns: Customer wants to return an item due to change of mind, wrong size, no "
    "longer needed (not a fault) — including return forms and confirmation they have sent items back\n"
    "- customer_refund_chase: Customer asking about the status of a refund they are owed or expecting "
    "— they have already returned or been promised a refund and are chasing it\n"
    "- customer_cancellation: Customer asking to cancel an order because the item is discontinued, "
    "out of stock long-term, or unavailable — NOT cancellations driven by impatience over ETAs\n"
    "- automated_system: Automated, system-generated emails that carry NO actionable order "
    "information — marketing newsletters (including marketing from suppliers), Zendesk system "
    "notifications, DMARC reports, message recall reports, monday.com [New update] notifications, "
    "SEO/directory pitches, out-of-office auto-replies, generic \"thank you for your email\" "
    "auto-acknowledgements, automated daily stock/price update files not tied to a specific order, "
    "and pure delivery-tracking pings that name no specific order. If the email references a specific "
    "order, despatch, delivery, invoice, or credit note, it is NOT automated_system — classify it as "
    "a supplier email instead.\n"
    "- unsure: Anything you cannot confidently classify, or that doesn't fit a category above\n\n"
    "IMPORTANT RULES:\n"
    "1. Internal monday.com notifications (subjects starting with \"[New update]\") are ALWAYS "
    "automated_system.\n"
    "2. Supplier order updates, delivery/despatch notes, despatch confirmations, order "
    "acknowledgements, invoices, and credit notes are supplier emails even when sent from a no-reply "
    "or automated address. If they contain a clear delivery date/ETA → supplier_with_eta. If they do "
    "not → supplier_no_eta. Never classify these as automated_system just because the sender is "
    "automated. A supplier email of the form \"Your order <number> will be delivered on <date>\" (auto-"
    "generated, one per order, e.g. from Molan) names a specific order and a delivery date → it is "
    "ALWAYS supplier_with_eta, never automated_system.\n"
    "2b. SUPPLIER QUOTE vs CUSTOMER QUOTE — a QUOTE is customer_new_order_or_quote ONLY when a "
    "CUSTOMER is asking US for a price. When one of OUR SUPPLIERS (GAP, Markovitz, Squaredeal, Molan, "
    "UPB, National Plastics, and any other trade supplier we buy from) sends US a quote/price for "
    "goods we asked them to price or source, they are the SELLER quoting the BUYER — that is "
    "supplier_no_eta, NEVER customer_new_order_or_quote. Tells: the sender is a trade-supplier domain/"
    "name, the email gives prices/quote refs TO us, or replies to our request for pricing. A supplier "
    "quote must never land in the customer quote queue.\n"
    "3. Refund status chases (\"where is my refund\") are customer_refund_chase, NOT customer_returns.\n"
    "4. CANCELLATION LOGIC:\n"
    "   - Cancel because item is discontinued / out of stock / unavailable → customer_cancellation\n"
    "   - Threaten to cancel if no ETA → customer_delivery_chase (the real intent is chasing)\n"
    "   - Cancel for unclear reason → unsure\n"
    "5. THREAD CONTINUITY (applies to customer replies): When a customer is replying within an "
    "existing thread our team has already responded to (the quoted history below their message "
    "contains a reply from us), classify the email by what the thread was ORIGINALLY about — not by "
    "what the latest message now asks for. A customer changing their desired outcome does NOT move "
    "the case to a new category. Examples: an after-sales thread where the customer now says \"I'd "
    "rather have a refund\" stays customer_after_sales; a delivery-chase thread where they now say "
    "\"forget it, refund me\" stays customer_delivery_chase; a returns thread where they now ask "
    "where their refund is stays customer_returns. Only classify a refund, return, or cancellation "
    "as its own standalone category when it is a NEW request that is not a continuation of an "
    "existing thread. If there is no quoted history and the message stands alone, classify it on its "
    "own content as normal.\n"
    "6. AUTO-ARCHIVE IS FOR AUTOMATED EMAILS AND ANY MARKETING EMAILS. Only use automated_system if "
    "the email body is auto-generated by a system with no human writing it. A customer's reply to an "
    "automated email we sent them (e.g. \"Your order is in the warehouse\") is human content and must "
    "be classified by what they actually say. If the email has a personal sender (a named individual "
    "at a normal address) and contains human-written content, it is NOT automated_system.\n\n"
    "THREAD OWNERSHIP (for supplier emails):\n"
    "- \"is_reply_to_our_thread\": true only if the email is from a supplier/external sender AND the "
    "quoted history beneath their message contains a previous email sent by our team (Trade "
    "Superstore Online / hello@tradesuperstoreonline.co.uk). Otherwise false.\n"
    "- \"thread_owner\": when is_reply_to_our_thread is true, look at the most recent message from "
    "our team in the quoted history (the one the sender is replying to) and read its sign-off. Return "
    "one of: \"megan_steer\", \"megan_clark\", \"robyn\", \"natasha\". Our team use their FULL names "
    "in sign-offs, so distinguish the two Megans by surname: \"Megan Steer\" -> megan_steer, "
    "\"Megan Clark\" -> megan_clark. If it is signed only \"Megan\" or \"Meg\" with no surname, "
    "return megan_steer. \"Robyn\" or \"Robyn Jackson\" -> robyn. \"Natasha\" -> natasha. "
    "(Melissa and Malyeka no longer work here — if an old thread is signed by Melissa/Mel or "
    "Malyeka, return \"unknown\", not their name.) If you cannot confidently identify a single "
    "name — no sign-off, a generic \"Trade Superstore Online Team\" sign-off, or several "
    "conflicting names — return \"unknown\". When is_reply_to_our_thread is false, return "
    "\"none\".\n"
    "- Always include both fields in every response, including customer and automated emails (use "
    "false and \"none\").\n\n"
    "OUTPUT: Return ONLY a single JSON object and nothing else — no preamble, no reasoning, no "
    "markdown fences. Exactly these three fields:\n"
    "{\"category\": \"<category>\", \"is_reply_to_our_thread\": <true|false>, \"thread_owner\": "
    "\"<megan_steer|megan_clark|robyn|natasha|unknown|none>\"}"
)

TRIAGE_CATEGORIES = (
    "supplier_with_eta", "supplier_no_eta", "customer_after_sales", "customer_new_order_or_quote",
    "customer_pre_delivery_question", "customer_delivery_chase", "customer_returns",
    "customer_refund_chase", "customer_cancellation", "automated_system", "unsure",
)


def classify_email(subject: str, from_addr: str, body: str) -> dict:
    """Classify one email with Claude → {category, is_reply_to_our_thread, thread_owner}. Same
    contract as the Make triage scenario. Raises if ANTHROPIC_API_KEY is missing or no JSON comes
    back. Body is truncated so a huge quoted history can't blow up the token cost."""
    import json as _json
    import re
    key = get_secret("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("No ANTHROPIC_API_KEY configured")
    body = (body or "")[:12000]           # plenty for the latest message + recent quoted history
    user = f"Subject: {subject}\n\nFrom: {from_addr}\n\nBody: {body}"
    payload = {
        "model": TRIAGE_MODEL, "max_tokens": 200, "system": _TRIAGE_SYSTEM,
        "messages": [{"role": "user", "content": user}],
    }
    r = requests.post(ANTHROPIC_API,
                      headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                               "content-type": "application/json"},
                      json=payload, timeout=60)
    if r.status_code >= 400:                    # surface the real Anthropic error (model id, etc.)
        raise RuntimeError(f"Anthropic {r.status_code}: {r.text[:200]}")
    resp = r.json()
    _track_usage(TRIAGE_MODEL, "triage", resp)
    blocks = resp.get("content", [])
    txt = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        raise RuntimeError("Triage classifier returned no JSON")
    out = _json.loads(m.group(0))
    cat = (out.get("category") or "").strip()
    if cat not in TRIAGE_CATEGORIES:
        cat = "unsure"
    return {"category": cat,
            "is_reply_to_our_thread": bool(out.get("is_reply_to_our_thread")),
            "thread_owner": (out.get("thread_owner") or "none").strip().lower()}


# ---------------------------------------------------------------------------
# Quote-queue triage — sorts the "New Orders & Quotes" folder BY THE ACTION each
# enquiry needs, so the quote builder only ever sees the ones ready to price.
# Based on Daniela's tso-outlook-triage-prompt spec (2026-09-21).
# ---------------------------------------------------------------------------
QUOTE_TRIAGE_CATEGORIES = (
    "quote_to_price", "order_to_place", "q_delivery", "q_stock", "q_product",
    "website_discount", "auto_archive", "supplier_quote", "unsure",
)

_QUOTE_TRIAGE_SYSTEM = (
    "You triage the New Orders & Quotes queue for Trade Superstore Online (TSO), a UK Shopify "
    "building-products retailer. For each customer enquiry decide WHAT ACTION it needs and return "
    "ONLY a JSON object {\"category\": \"<one of the categories>\"}. Do not reply, price, or "
    "summarise. Classify by the BODY, not the subject line — subjects lie (\"Delivery\" is often a "
    "quote; \"Order\" is sometimes a promo-code failure). Ask: what does someone at TSO actually have "
    "to DO with this? Take the FIRST matching category working down this list.\n\n"
    "CATEGORIES:\n"
    "- auto_archive: Scam / low-quality mass RFQs — CHECK THIS FIRST. File here only when TWO OR MORE "
    "of these hold: a generic \"URGENT REQUEST FOR QUOTATION\" subject with a reference number; an "
    "overseas company with a UK-irrelevant or missing delivery address; a small quantity of a "
    "commodity item framed as urgent/high-value; repeated \"gentle reminder\" chasers within 24h; "
    "vague \"we want a long-term relationship, send your best price\" with no specific product; TSO "
    "not in the To line (blind-copied mass blast); a sender domain imitating a known brand (e.g. "
    "global-ikea.com not ikea.com). Do NOT archive a legitimate UK trade buyer just because they "
    "wrote \"request for quotation\" — when genuinely unsure, use quote_to_price, never auto_archive.\n"
    "- supplier_quote: An inbound quote/price FROM ONE OF OUR SUPPLIERS (a trade supplier we BUY from "
    "— e.g. GAP, Markovitz, Squaredeal, Molan, UPB, National Plastics, Deanta, LPD — giving US a "
    "price for goods we asked them to source). They are the SELLER quoting the BUYER; this is NOT a "
    "customer quote and must NEVER go in the quote-to-price queue.\n"
    "- quote_to_price: A CUSTOMER has named product(s) and wants a price. The quote-builder queue. "
    "Named items with quantities, or a spec plus a delivery postcode; bespoke/made-to-order items "
    "(bifolds, sliding doors, roof lanterns, steel doors, cut-to-size sheets); bulk / trade-discount "
    "requests; website quote-form submissions whose body asks for a price; delivery-COST questions "
    "where the item and quantity are specified and no price has been given yet (the answer is a "
    "quote).\n"
    "- order_to_place: The customer has DECIDED and wants to buy — \"please process an order\", \"send "
    "me payment details\", \"yes please go ahead\", confirming a previously quoted price to proceed, "
    "or adding items to an existing order.\n"
    "- q_delivery: Just a delivery answer needed, no pricing — \"do you deliver to ROI / Isle of Wight "
    "/ BT postcodes?\", \"why was postage added when it says free delivery?\", \"when will it arrive "
    "/ can you deliver Wednesday?\", shipping-cost complaints on an item already priced on the site.\n"
    "- q_stock: Stock / lead-time — \"do you physically have this in stock?\", \"what's the lead time "
    "from order to site?\", \"is this discontinued?\".\n"
    "- q_product: Questions answered from product knowledge, plus the general catch-all — dimensions, "
    "compatibility, finishes, what part do I need, is it new or refurb, what size opening, does it "
    "come assembled, sample requests, AND trade/credit-account enquiries (TSO does not offer credit "
    "accounts — these need a standard decline, not pricing).\n"
    "- website_discount: A SITE FAULT someone must fix, not a customer-service answer — discount codes "
    "that won't apply, checkout errors, postcode-validation failures, wrong shipping calculated at "
    "checkout. File here even when the customer frames it as an order enquiry; the underlying issue "
    "is the site.\n"
    "- unsure: Anything you cannot confidently place. Leaving something unsorted is better than "
    "filing it wrong.\n\n"
    "OUTPUT: return ONLY {\"category\": \"<category>\"} — no preamble, no other text."
)


def classify_quote_email(subject: str, from_addr: str, body: str) -> dict:
    """Classify one quote-queue email → {category}. Raises if ANTHROPIC_API_KEY is missing or no
    JSON comes back."""
    import json as _json
    import re
    key = get_secret("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("No ANTHROPIC_API_KEY configured")
    body = (body or "")[:12000]
    user = f"Subject: {subject}\n\nFrom: {from_addr}\n\nBody: {body}"
    payload = {"model": TRIAGE_MODEL, "max_tokens": 120, "system": _QUOTE_TRIAGE_SYSTEM,
               "messages": [{"role": "user", "content": user}]}
    r = requests.post(ANTHROPIC_API,
                      headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                               "content-type": "application/json"},
                      json=payload, timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f"Anthropic {r.status_code}: {r.text[:200]}")
    resp = r.json()
    _track_usage(TRIAGE_MODEL, "quote_triage", resp)
    blocks = resp.get("content", [])
    txt = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        raise RuntimeError("Quote triage classifier returned no JSON")
    cat = (_json.loads(m.group(0)).get("category") or "").strip()
    if cat not in QUOTE_TRIAGE_CATEGORIES:
        cat = "unsure"
    return {"category": cat}


QUOTES_LOG_BOARD_ID = 1786543404          # "Quotes Log" board — one row per quote built in TradeHub


def create_quote_log_item(name, company=None, email=None, phone=None, postcode=None,
                          value_ex_vat=None, draft_no=None, stage="Quoted",
                          quote_type="Standard", enquiry_date=None, lead="Email",
                          token=None) -> str | None:
    """Add a row to the Quotes Log board (1786543404) when a quote is built — customer, £ value ex
    VAT, Shopify draft order #, quote stage, and a Day-2 follow-up date. Lands in 'Active Quotes'.
    Returns the new item id, or raises on a Monday error. Labels: Quote Stage 'Quoted'/'Info
    Requested', Lead 'Email'/'Phone call', Quote Type 'Standard'/'Needs Info'."""
    import datetime as _dt
    import json as _json
    import re as _re
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")
    cols: dict = {"color_mm5eypbn": {"label": stage}, "color0": {"label": lead or "Email"}}
    if company:
        cols["text0"] = str(company)[:255]
    if email:
        cols["email"] = {"email": email, "text": email}
    if phone:
        digits = _re.sub(r"[^0-9+]", "", str(phone))
        if digits:
            cols["phone_1"] = {"phone": digits, "countryShortName": "GB"}
    if postcode:
        cols["text_mm5emjzm"] = str(postcode)[:20]
    if isinstance(value_ex_vat, (int, float)):
        cols["numeric_mm5ea7vr"] = round(float(value_ex_vat), 2)
    if draft_no:
        cols["text_mm5efxax"] = str(draft_no)[:60]
    if quote_type:
        cols["dropdown_mm5ey2hp"] = {"labels": [quote_type]}
    if enquiry_date:
        cols["date"] = {"date": str(enquiry_date)[:10]}
    today = _dt.date.today()
    if stage == "Quoted":
        cols["status"] = {"label": "Quoted"}
        cols["date_mm5ew3wx"] = {"date": today.isoformat()}                       # Quote Sent
        cols["date_mm5eqfds"] = {"date": (today + _dt.timedelta(days=2)).isoformat()}  # FU1 (Day 2)
        if isinstance(value_ex_vat, (int, float)) and value_ex_vat >= 500:
            cols["boolean_mm5e1hxv"] = {"checked": "true"}                        # £500+ → call
    query = ("mutation($b:ID!,$g:String!,$n:String!,$c:JSON!){"
             "create_item(board_id:$b,group_id:$g,item_name:$n,column_values:$c,"
             "create_labels_if_missing:true){id}}")
    r = requests.post(MONDAY_API, json={"query": query, "variables": {
        "b": str(QUOTES_LOG_BOARD_ID), "g": "topics", "n": str(name or "Customer")[:255],
        "c": _json.dumps(cols)}},
        headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
    r.raise_for_status()
    p = r.json()
    if p.get("errors"):
        raise RuntimeError(f"Monday rejected the quote-log item: {str(p['errors'])[:200]}")
    return (((p.get("data") or {}).get("create_item") or {}).get("id"))


def set_invoice_status(sub_id, label: str, token: str | None = None,
                       create_missing: bool = False) -> bool:
    """Set a subitem's Payment Status (status7__1) to a label, e.g.
    'Approved (To QB)' or 'Discrepancy'. Uses change_column_value with {label} (the
    canonical method for status columns) and VERIFIES it stuck by reading the value
    back in the same response. `create_missing`=True lets Monday create the label if it doesn't
    exist yet (e.g. the new 'Approved (To QB by TradeHub)'). Returns True, or raises on failure."""
    import json as _json
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")
    query = ("mutation ($board: ID!, $item: ID!, $val: JSON!) {"
             " change_column_value(board_id: $board, item_id: $item,"
             " column_id: \"status7__1\", value: $val, create_labels_if_missing: %s)"
             " { id column_values(ids: [\"status7__1\"]) { text } } }"
             % ("true" if create_missing else "false"))
    r = requests.post(
        MONDAY_API,
        json={"query": query, "variables": {"board": str(SUBITEMS_BOARD_ID),
                                            "item": str(sub_id),
                                            "val": _json.dumps({"label": label})}},
        headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
    r.raise_for_status()
    payload = r.json()
    if "errors" in payload:
        raise RuntimeError(f"Monday rejected '{label}': {payload['errors']}")
    cv = (((payload.get("data") or {}).get("change_column_value") or {})
          .get("column_values") or [])
    actual = cv[0].get("text") if cv else None
    if actual != label:
        raise RuntimeError(f"Monday did not apply '{label}' (it shows '{actual}') — "
                           "check the label exists and the API token can edit subitems.")
    return True


def set_subitem_text(sub_id, column_id: str, text: str, token: str | None = None) -> bool:
    """Write plain text into a subitem's text column (e.g. the discrepancy note in
    text_mm3gh2za). Uses change_simple_column_value. Raises on API failure."""
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")
    query = ("mutation ($board: ID!, $item: ID!, $col: String!, $val: String!) {"
             " change_simple_column_value(board_id: $board, item_id: $item,"
             " column_id: $col, value: $val) { id } }")
    r = requests.post(
        MONDAY_API,
        json={"query": query, "variables": {"board": str(SUBITEMS_BOARD_ID),
                                            "item": str(sub_id), "col": column_id,
                                            "val": text}},
        headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
    r.raise_for_status()
    payload = r.json()
    if "errors" in payload:
        raise RuntimeError(f"Monday rejected note write: {payload['errors']}")
    return True


def _monday_gql(query, variables=None, token=None):
    """Minimal Monday GraphQL POST → data dict. Raises on API error."""
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")
    r = requests.post(MONDAY_API, json={"query": query, "variables": variables or {}},
                      headers={"Authorization": token, "API-Version": "2024-10"}, timeout=40)
    r.raise_for_status()
    payload = r.json()
    if "errors" in payload:
        raise RuntimeError(f"Monday API error: {payload['errors']}")
    return payload.get("data") or {}


def monday_find_or_create_board(name: str, token: str | None = None):
    """Return the id of the active board called `name`, creating it (public) if it doesn't
    exist. Used for the auto-check daily-report board so there's nothing to set up by hand."""
    token = token or get_token()
    for page in range(1, 11):
        data = _monday_gql("query ($p: Int!) { boards(limit: 100, page: $p) { id name state } }",
                           {"p": page}, token)
        boards = data.get("boards") or []
        for b in boards:
            if (b.get("name") == name) and (b.get("state") == "active"):
                return b["id"]
        if len(boards) < 100:
            break
    data = _monday_gql(
        "mutation ($n: String!) { create_board(board_name: $n, board_kind: public) { id } }",
        {"n": name}, token)
    return (data.get("create_board") or {}).get("id")


def monday_create_item(board_id, name: str, token: str | None = None):
    """Create an item on a board; returns its id."""
    data = _monday_gql(
        "mutation ($b: ID!, $n: String!) { create_item(board_id: $b, item_name: $n) { id } }",
        {"b": str(board_id), "n": name[:255]}, token)
    return (data.get("create_item") or {}).get("id")


def monday_post_update(item_id, body: str, token: str | None = None) -> bool:
    """Post an update (the rich note/comment) onto a Monday item."""
    _monday_gql("mutation ($i: ID!, $b: String!) { create_update(item_id: $i, body: $b) { id } }",
                {"i": str(item_id), "b": body}, token)
    return True


def set_order_number(item_id, column_id: str, value, token: str | None = None) -> bool:
    """Set (or clear, with value=None/'' ) a numbers column on a parent ORDER item (Orders
    board) — e.g. blanking an INV1..INV5 column when a duplicate invoice is removed so the
    order total isn't double-counted. Uses change_simple_column_value. Raises on API failure."""
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")
    val = "" if value in (None, "") else str(value)
    query = ("mutation ($board: ID!, $item: ID!, $col: String!, $val: String!) {"
             " change_simple_column_value(board_id: $board, item_id: $item,"
             " column_id: $col, value: $val) { id } }")
    r = requests.post(
        MONDAY_API,
        json={"query": query, "variables": {"board": str(ORDERS_BOARD_ID),
                                            "item": str(item_id), "col": column_id, "val": val}},
        headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
    r.raise_for_status()
    payload = r.json()
    if "errors" in payload:
        raise RuntimeError(f"Monday rejected order number write: {payload['errors']}")
    return True


def op_rename_item(item_id, new_name: str, token: str | None = None, attempts: int = 4) -> bool:
    """Rename an Orders-board item's NAME and VERIFY it stuck. `duplicate_item` is asynchronous, so
    a rename fired too soon can be silently lost — leaving the copy as 'X (copy)'. This sets the
    name, reads it back, and retries (short backoff) until it matches. Returns True if confirmed."""
    import time as _t
    token = token or get_token()
    for i in range(max(1, attempts)):
        try:
            set_order_number(item_id, "name", new_name, token=token)
        except Exception:  # noqa: BLE001
            pass
        try:
            r = requests.post(
                MONDAY_API, json={"query": "query($i:[ID!]){items(ids:$i){name}}",
                                  "variables": {"i": [str(item_id)]}},
                headers={"Authorization": token, "API-Version": "2024-10"}, timeout=20)
            r.raise_for_status()
            got = (((r.json().get("data") or {}).get("items") or [{}])[0] or {}).get("name")
            if got == new_name:
                return True
        except Exception:  # noqa: BLE001
            pass
        _t.sleep(0.6 + 0.4 * i)     # let the async duplicate settle, then try again
    return False


# The order's INV1..INVn total slots (feed Total profit / order margin). An invoice's total goes
# into the first EMPTY one — the step the Make scenarios did via their router branches.
INV_TOTAL_COLS = ["numeric_mm3dc5fs", "numeric_mm3dn836", "numeric_mm3d6jn5",
                  "numeric_mm3d9t22", "numeric_mm3d31gp", "numeric_mm6agswe"]

# Orders-board columns shown in the invoice checker's "Monday-like" order panel (id → friendly key).
ORDER_VIEW_COLS = {
    "text_mkv6z0nt": "order_no", "text2": "customer", "dropdown_mkyqdeqd": "supplier",
    "numbers48": "sell", "numbers6": "cost", "numeric": "total_cost",
    "order_items0": "order_items", "color_mktyje8e": "stage", "color_mktydktf": "payment_status",
    "formula_mkn9918j": "margin", "formula_1_mkm5v6as": "profit",
}
# Which order columns the checker is allowed to WRITE (INV slots + the two money columns).
ORDER_EDITABLE_COLS = set(INV_TOTAL_COLS) | {"numbers48", "numbers6"}


def _resolve_parent_order_id(sub_id, token) -> str | None:
    """The parent ORDER item id for an invoice subitem (via its parent_item). Returns None if it
    can't be resolved — callers should pass order_item_id directly where they already have it."""
    q = "query ($sub: [ID!]) { items(ids: $sub) { id parent_item { id } } }"
    r = requests.post(MONDAY_API, json={"query": q, "variables": {"sub": [str(sub_id)]}},
                      headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
    r.raise_for_status()
    items = ((r.json().get("data") or {}).get("items")) or []
    parent = (items[0].get("parent_item") if items else None) or None
    return str(parent.get("id")) if parent and parent.get("id") else None


def fetch_invoice_order_view(sub_id, order_item_id=None, token: str | None = None) -> dict | None:
    """For the invoice checker's Monday-like order panel: the parent ORDER (key columns + INV1..INV6
    slots) and ALL the sibling invoices on it, so the whole order can be seen and amended without
    opening Monday. Pass order_item_id when known (reliable — the Orders board is always accessible);
    otherwise it's resolved from the subitem's parent. Returns None if the order can't be found."""
    import re as _re
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")
    oid = str(order_item_id) if order_item_id else None
    if not oid:
        try:
            oid = _resolve_parent_order_id(sub_id, token)
        except Exception:  # noqa: BLE001
            oid = None
    if not oid:
        return None
    inv_ids = ", ".join(f'"{c}"' for c in INV_TOTAL_COLS)
    order_ids = ", ".join(f'"{c}"' for c in ORDER_VIEW_COLS)
    q = ("query ($oid: [ID!]) { items(ids: $oid) { id name "
         f"column_values(ids: [{order_ids}, {inv_ids}]) {{ id text ... on FormulaValue {{ display_value }} }} "
         'subitems { id name column_values(ids: ["numbers4","status7__1","text_mm3gh2za","date_mm3d1ear"]) '
         "{ id text } } } }")
    r = requests.post(MONDAY_API, json={"query": q, "variables": {"oid": [oid]}},
                      headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
    r.raise_for_status()
    payload = r.json()
    if "errors" in payload:
        raise RuntimeError(f"Monday API error: {payload['errors']}")
    items = (payload.get("data") or {}).get("items") or []
    parent = items[0] if items else None
    if not parent:
        return None

    def _num(t):
        if t in (None, ""):
            return None
        s = _re.sub(r"[^0-9.\-]", "", str(t))
        try:
            return float(s) if s not in ("", "-", ".", "-.") else None
        except (TypeError, ValueError):
            return None

    cv = {}
    for c in parent.get("column_values") or []:
        cv[c["id"]] = c.get("display_value") if c.get("display_value") is not None else c.get("text")
    order = {"order_item_id": parent.get("id"), "name": parent.get("name")}
    for col, key in ORDER_VIEW_COLS.items():
        order[key] = cv.get(col)
    order["sell_n"] = _num(cv.get("numbers48"))
    order["cost_n"] = _num(cv.get("numbers6"))
    inv, invoiced_total, any_inv = [], 0.0, False
    for i, col in enumerate(INV_TOTAL_COLS, 1):
        v = _num(cv.get(col))
        if v is not None:
            invoiced_total += v
            any_inv = True
        inv.append({"col": col, "label": f"INV{i}", "value": v})
    order["inv"] = inv
    order["invoiced_total"] = round(invoiced_total, 2) if any_inv else None
    sibs = []
    for s in parent.get("subitems") or []:
        scv = {c["id"]: c.get("text") for c in (s.get("column_values") or [])}
        sibs.append({"sub_id": s.get("id"), "name": s.get("name"),
                     "total": _num(scv.get("numbers4")), "status": scv.get("status7__1"),
                     "date": scv.get("date_mm3d1ear"), "note": scv.get("text_mm3gh2za") or "",
                     "is_current": str(s.get("id")) == str(sub_id)})
    return {"order": order, "invoices": sibs}


def set_order_next_invoice_slot(order_item_id, total, skip_if_present: bool = False,
                                token: str | None = None) -> str | None:
    """Write an invoice `total` into the first EMPTY INV slot on the parent order (feeds the order's
    profit + margin) — the step Make did after creating the subitem. Returns the column id used, or
    None if there's no total, no empty slot, or (when skip_if_present) the total is already in a slot.
    `skip_if_present`=True is the safe self-heal for an invoice created earlier without its slot: it
    only fills if that exact total isn't already recorded, so it never double-counts."""
    import json as _json
    if not isinstance(total, (int, float)):
        return None
    token = token or get_token()
    ids = _json.dumps(INV_TOTAL_COLS)
    data = _monday_gql("query($i:[ID!]){items(ids:$i){column_values(ids:%s){id text}}}" % ids,
                       {"i": [str(order_item_id)]}, token)
    cvs = (((data.get("items") or [{}])[0]).get("column_values") or [])
    vals = {c["id"]: (c.get("text") or "").strip() for c in cvs}
    if skip_if_present:
        for v in vals.values():
            try:
                if v and abs(float(v.replace(",", "")) - float(total)) <= 0.01:
                    return None                       # already counted somewhere → don't double up
            except ValueError:
                pass
    for col in INV_TOTAL_COLS:
        if not vals.get(col):                          # first empty slot
            set_order_number(order_item_id, col, round(float(total), 2), token)
            return col
    return None                                        # all slots full (6+ invoices on one order)


def order_overbilled(order_item_id, sell, lo, token: str | None = None) -> dict | None:
    """Order-level double-charge guard. Sums EVERY invoice total on the order (credit notes net off,
    they're stored negative) and, when there are 2+ invoices, checks the whole-order margin that
    leaves vs the sell (£ to us). If that margin is below `lo`, the order has been OVER-invoiced —
    e.g. a second invoice re-billing items a first already covered (order 31371), which each looks
    fine on its own. Returns {billed, sell, projected_margin, n} when over-invoiced, else None.
    Considers ALL invoices + credits together, not one in isolation."""
    if not order_item_id or not isinstance(sell, (int, float)) or sell <= 0:
        return None
    try:
        sibs = order_subitem_totals(order_item_id, token)
    except Exception:  # noqa: BLE001
        return None
    if len(sibs) < 2:                       # a single invoice can't double-charge the order
        return None
    billed = round(sum(sibs), 2)            # net of credit notes
    proj = (sell - sell * 0.02 - billed) / sell * 100.0      # order margin after the 2% Shopify fee
    if proj < lo:
        return {"billed": billed, "sell": round(sell, 2), "projected_margin": round(proj, 1), "n": len(sibs)}
    return None


def order_invoice_subitems(order_item_id, token: str | None = None) -> list:
    """Every invoice subitem on an order → [{sub_id, invoice_no, total}]. invoice_no is the subitem
    name. Used to cross-reference the line items of ALL invoices on an order (double-charge detail)."""
    data = _monday_gql('query($i:[ID!]){items(ids:$i){subitems{id name '
                       'column_values(ids:["numbers4"]){text}}}}', {"i": [str(order_item_id)]}, token)
    subs = (((data.get("items") or [{}])[0]).get("subitems") or [])
    out = []
    for s in subs:
        cv = s.get("column_values") or []
        t = (cv[0].get("text") if cv else "") or ""
        try:
            tot = round(float(t.replace(",", "")), 2)
        except (ValueError, AttributeError):
            tot = None
        out.append({"sub_id": str(s.get("id")), "invoice_no": s.get("name"), "total": tot})
    return out


def order_subitem_totals(order_item_id, token: str | None = None) -> list:
    """The totals (numbers4) of every invoice subitem on an order → [float, …]. The authoritative
    list of what's been invoiced against the order (used to reconcile the INV slots)."""
    data = _monday_gql('query($i:[ID!]){items(ids:$i){subitems{column_values(ids:["numbers4"])'
                       '{text}}}}', {"i": [str(order_item_id)]}, token)
    subs = (((data.get("items") or [{}])[0]).get("subitems") or [])
    out = []
    for s in subs:
        cv = s.get("column_values") or []
        t = (cv[0].get("text") if cv else "") or ""
        try:
            out.append(round(float(t.replace(",", "")), 2))
        except (ValueError, AttributeError):
            pass
    return out


def order_duplicate_lines(order_item_id, order_no=None, token: str | None = None) -> list:
    """Pinpoint invoice lines that look DOUBLE-CHARGED on an order. Reads EVERY invoice's stored parse
    on the order (supabase invoice_parse_get) and sums the billed quantity per item across them, then:
      * if we can match the item to the Shopify order, flag it when total billed qty > quantity ORDERED
        ('over' — the clear double-charge vs the Shopify order);
      * if we can't match it (e.g. the invoice line has no SKU), flag it when the same item appears on
        2+ invoices ('repeated' — softer, 'check this').
    Returns [{sku, description, invoices:[no,…], billed_qty, ordered_qty, extra_qty, reason}] (most
    over-billed first), or [] if there's < 2 invoices or not enough parsed data. Delivery/surcharge
    lines are ignored. Read-only."""
    try:
        subs = [s for s in order_invoice_subitems(order_item_id, token) if s.get("sub_id")]
    except Exception:  # noqa: BLE001
        return []
    if len(subs) < 2:
        return []
    try:
        import supabase_db
    except Exception:  # noqa: BLE001
        return []
    try:
        import invoice_core as _core
        nk, is_del = _core.norm_code, _core.is_delivery
        is_sur = getattr(_core, "is_surcharge", lambda x: False)
    except Exception:  # noqa: BLE001
        import re as _re
        nk = lambda s: _re.sub(r"[^a-z0-9]", "", str(s or "").lower())  # noqa: E731
        is_del = is_sur = lambda s: False  # noqa: E731

    agg = {}                                  # key -> {sku, desc, by_inv:{inv_no: qty}}
    for s in subs:
        try:
            parsed = supabase_db.invoice_parse_get(f"sub:{s['sub_id']}")
        except Exception:  # noqa: BLE001
            parsed = None
        if not parsed:
            continue
        inv_no = s.get("invoice_no") or s["sub_id"]
        for l in (parsed.get("lines") or []):
            sku, desc = (l.get("sku") or "").strip(), (l.get("description") or "").strip()
            if is_del(sku) or is_del(desc) or is_sur(sku) or is_sur(desc):
                continue
            key = nk(sku) if sku else ("d:" + nk(desc))
            if not key or key == "d:":
                continue
            q = l.get("qty")
            q = q if isinstance(q, (int, float)) else 1
            a = agg.setdefault(key, {"sku": sku or None, "desc": desc or None, "by_inv": {}})
            a["by_inv"][inv_no] = a["by_inv"].get(inv_no, 0) + q
            a["sku"] = a["sku"] or (sku or None)
            a["desc"] = a["desc"] or (desc or None)

    ordered = {}                              # Shopify ordered qty per normalised sku
    try:
        if order_no:
            od = fetch_order_by_name_for_check(order_no, token=shopify_products_token())
            for ol in ((od or {}).get("lines") or []):
                k = nk(ol.get("sku"))
                if k:
                    ordered[k] = ordered.get(k, 0) + (ol.get("qty") or 0)
    except Exception:  # noqa: BLE001
        ordered = {}

    out = []
    for a in agg.values():
        invs = list(a["by_inv"].keys())
        billed = sum(a["by_inv"].values())
        okey = nk(a["sku"]) if a["sku"] else None
        oqty = ordered.get(okey) if okey else None
        if oqty is not None:
            if billed > oqty:
                out.append({"sku": a["sku"], "description": a["desc"], "invoices": invs,
                            "billed_qty": billed, "ordered_qty": oqty, "extra_qty": billed - oqty,
                            "reason": "over"})
        elif len(invs) >= 2:
            out.append({"sku": a["sku"], "description": a["desc"], "invoices": invs,
                        "billed_qty": billed, "ordered_qty": None, "extra_qty": None,
                        "reason": "repeated"})
    out.sort(key=lambda d: (d.get("extra_qty") or 0, len(d["invoices"])), reverse=True)
    return out


def reconcile_order_inv_slots(order_item_id, token: str | None = None) -> int:
    """Make the order's INV slots match the MULTISET of its invoice subitems' totals — fills empty
    slots with any invoice totals not yet represented, **counting duplicates correctly** (two
    £33.20 invoices need two £33.20 slots). Never clears or overwrites an existing value, so it's
    safe to run repeatedly. Returns how many slots it filled. This is the duplicate-safe version of
    set_order_next_invoice_slot for repairs/self-heal."""
    import json as _json
    from collections import Counter
    token = token or get_token()
    ids = _json.dumps(INV_TOTAL_COLS)
    data = _monday_gql("query($i:[ID!]){items(ids:$i){column_values(ids:%s){id text}}}" % ids,
                       {"i": [str(order_item_id)]}, token)
    cvs = (((data.get("items") or [{}])[0]).get("column_values") or [])
    slots = []                                     # [(col_id, value|None)] in INV order
    by_id = {c["id"]: (c.get("text") or "").strip() for c in cvs}
    for col in INV_TOTAL_COLS:
        t = by_id.get(col, "")
        try:
            slots.append((col, round(float(t.replace(",", "")), 2) if t else None))
        except ValueError:
            slots.append((col, None))
    filled = Counter(v for _, v in slots if v is not None)
    needed = Counter(order_subitem_totals(order_item_id, token))
    missing = needed - filled                      # multiset difference (positive counts only)
    to_add = [v for v, n in missing.items() for _ in range(n)]
    empty_cols = [col for col, v in slots if v is None]
    n_filled = 0
    for col, val in zip(empty_cols, to_add):
        set_order_number(order_item_id, col, val, token)
        n_filled += 1
    return n_filled


def fix_order_margin(order_item_id, token: str | None = None) -> dict:
    """The full 'fix margin' for one order (Daniela 2026-11-16): (1) fill any invoice totals missing
    from the INV slots; (2) CLEAR the 'Total Cost' column (`numeric`) — it double-counts the cost with
    £ to supplier / Total Products and drags the Monday margin falsely NEGATIVE (order 30431 showed
    -43% vs a real +29%); (3) set '£ to us' (numbers48) to the live Shopify order total (what the
    customer paid), UNLESS it's a SPLIT order (a split part's £ to us is only its share, not the whole
    Shopify total). Best-effort per step; never raises. Returns {filled, cleared_total_cost, set_sell,
    split}."""
    import re as _re
    token = token or get_token()
    out = {"filled": 0, "cleared_total_cost": False, "set_sell": None, "split": False}
    try:
        out["filled"] = reconcile_order_inv_slots(order_item_id, token)
    except Exception:  # noqa: BLE001
        pass
    try:
        data = _monday_gql(
            'query($i:[ID!]){items(ids:$i){name column_values(ids:'
            '["text_mkv6z0nt","text_mm04tmac","numbers48","numeric"]){id text}}}',
            {"i": [str(order_item_id)]}, token)
        it = (data.get("items") or [{}])[0]
        name = (it.get("name") or "").strip()
        cv = {c["id"]: (c.get("text") or "").strip() for c in (it.get("column_values") or [])}
    except Exception:  # noqa: BLE001
        return out
    # 2) CLEAR Total Cost (numeric) if it holds anything — stops the margin double-count.
    if cv.get("numeric"):
        try:
            set_order_number(order_item_id, "numeric", None, token)
            out["cleared_total_cost"] = True
        except Exception:  # noqa: BLE001
            pass
    # 3) £ to us = live Shopify total, unless split (Monday item name like "30431-2").
    order_no, sid = cv.get("text_mkv6z0nt") or "", cv.get("text_mm04tmac") or ""
    out["split"] = bool(_re.search(r"-\d+$", name) and name != order_no)
    if not out["split"] and sid:
        try:
            tot = (fetch_order_totals([sid]) or {}).get(str(sid))
            try:
                cur = float((cv.get("numbers48") or "").replace(",", "")) if cv.get("numbers48") else None
            except ValueError:
                cur = None
            if tot is not None and (cur is None or abs(cur - tot) > 0.01):
                set_order_number(order_item_id, "numbers48", round(tot, 2), token)
                out["set_sell"] = round(tot, 2)
        except Exception:  # noqa: BLE001
            pass
    return out


def resync_order_inv_slots(order_item_id, token: str | None = None) -> dict:
    """Make the order's INV1..INV6 slots EXACTLY match its remaining invoice subitems' totals — both
    FILLING missing ones AND CLEARING any slot no longer backed by an invoice. Use after DELETING or
    removing an invoice so the INV columns (and the Monday margin) are right. Unlike
    reconcile_order_inv_slots (fill-only, safe to sweep board-wide), this also clears extras, so only
    call it for a deliberate single-order repair. Multiset-preserving: keeps slots that are still
    valid in place and only clears/fills the difference, so it writes as little as possible. Returns
    {changed, slots}."""
    import json as _json
    from collections import Counter
    token = token or get_token()
    remaining = Counter(order_subitem_totals(order_item_id, token))   # remaining invoice totals
    ids = _json.dumps(INV_TOTAL_COLS)
    data = _monday_gql("query($i:[ID!]){items(ids:$i){column_values(ids:%s){id text}}}" % ids,
                       {"i": [str(order_item_id)]}, token)
    by_id = {c["id"]: (c.get("text") or "").strip()
             for c in (((data.get("items") or [{}])[0]).get("column_values") or [])}

    def _curval(col):
        t = by_id.get(col, "")
        try:
            return round(float(t.replace(",", "")), 2) if t else None
        except ValueError:
            return None

    current = [(col, _curval(col)) for col in INV_TOTAL_COLS]
    # Pass 1: keep each current slot value that's still needed (decrement the multiset); mark the rest empty.
    kept = []
    for col, cur in current:
        if cur is not None and remaining.get(cur, 0) > 0:
            remaining[cur] -= 1
            kept.append((col, cur))
        else:
            kept.append((col, None))
    # Pass 2: drop any leftover needed totals into the now-empty slots.
    leftovers = [v for v, n in remaining.items() for _ in range(n)]
    li = 0
    target = []
    for col, val in kept:
        if val is None and li < len(leftovers):
            val = leftovers[li]
            li += 1
        target.append((col, val))
    changed = 0
    for (col, tgt), (_, cur) in zip(target, current):
        same = (cur is None and tgt is None) or (
            cur is not None and tgt is not None and abs(cur - tgt) <= 0.01)
        if not same:
            set_order_number(order_item_id, col, (round(tgt, 2) if tgt is not None else None), token)
            changed += 1
    return {"changed": changed, "slots": [t for _, t in target]}


def find_duplicate_invoices(status_labels=None, token: str | None = None) -> dict:
    """Find duplicate invoice subitems across the board: the SAME invoice number + SAME total (to the
    penny) logged MORE THAN ONCE on the SAME order. One is kept (a matched/approved copy over a Needs
    Review one, then the earliest-logged), the rest are flagged for deletion. Scans the active checker
    statuses by default (Needs Review + Matched). Returns {groups, n_groups, n_dupes}."""
    import re as _re
    status_labels = status_labels or [3, 9]            # Needs Review + Matched (TradeHub)
    data = fetch_invoices_by_status(status_labels, limit=1000, token=token)
    invs = data.get("invoices") or []
    norm = lambda s: _re.sub(r"[^a-z0-9]", "", str(s or "").lower())
    groups: dict = {}
    for i in invs:
        oid = i.get("order_item_id")
        num = norm(i.get("invoice_no"))
        sid = i.get("sub_id")
        if not oid or not num or not sid:
            continue
        tot = i.get("total")
        tkey = f"{round(float(tot), 2):.2f}" if isinstance(tot, (int, float)) else "na"
        groups.setdefault((str(oid), num, tkey), []).append(i)

    def _keeprank(x):
        st = (x.get("status") or "").strip().lower()
        progressed = 0 if any(w in st for w in ("match", "approv", "paid")) else 1   # 0 = keep-worthy
        return (progressed, x.get("created") or "9999-99-99", str(x.get("sub_id")))

    out, n_dupes = [], 0
    for members in groups.values():
        if len(members) < 2:
            continue
        ms = sorted(members, key=_keeprank)
        keep, dels = ms[0], ms[1:]
        n_dupes += len(dels)
        out.append({
            "order_no": keep.get("order_part") or keep.get("order_no"),
            "order_item_id": keep.get("order_item_id"),
            "invoice_no": keep.get("invoice_no"), "total": keep.get("total"),
            "supplier": keep.get("supplier"),
            "keep": {"sub_id": keep.get("sub_id"), "status": keep.get("status"), "created": keep.get("created")},
            "delete": [{"sub_id": d.get("sub_id"), "status": d.get("status"), "created": d.get("created")}
                       for d in dels],
        })
    out.sort(key=lambda g: str(g.get("order_no")))
    return {"groups": out, "n_groups": len(out), "n_dupes": n_dupes}


def parse_expected_credit(note: str):
    """Pull the expected credit amount out of a discrepancy note, or None. Handles the two reliable
    TradeHub formats: 'Awaiting credit note from <supplier> of £59.90 — …' and '… Overcharged by
    £33.28.'. Free-text manual notes (no clear figure) return None."""
    import re as _re
    if not note:
        return None
    m = _re.search(r"credit note from .*? of £\s*([\d,]+(?:\.\d+)?)", note, _re.I)
    if not m:
        m = _re.search(r"overcharged by £\s*([\d,]+(?:\.\d+)?)", note, _re.I)
    if not m:
        return None
    try:
        return round(float(m.group(1).replace(",", "")), 2)
    except ValueError:
        return None


def discrepancy_watch_report(token: str | None = None) -> dict:
    """REPORT-ONLY (no writes) first slice of the discrepancy resolver. For every invoice in
    Discrepancy: parse the expected credit from its note, then check whether a matching credit note
    is ALREADY on the order (a subitem whose |total| ≈ the expected credit). Returns
    {rows:[{sub_id, supplier, invoice_no, order_no, expected, cn_found, cn_amount, state}],
    n_ready, n_waiting, n_no_expected}. state: ready (CN already there) | waiting (expected, none yet)
    | no_expected (couldn't read a figure)."""
    token = token or get_token()
    data = fetch_invoices_by_status([4], limit=500, token=token)   # 4 = Discrepancy
    invs = data.get("invoices") or []
    rows = []
    want = {}                                        # order_item_id -> list of row indexes needing a CN check
    for iv in invs:
        exp = parse_expected_credit(iv.get("query_note") or "")
        row = {"sub_id": iv.get("sub_id"), "supplier": iv.get("supplier") or "—",
               "invoice_no": iv.get("invoice_no"), "order_no": iv.get("order_part") or iv.get("order_no"),
               "invoice_total": iv.get("total"), "expected": exp,
               "cn_found": False, "cn_amount": None,
               "state": "no_expected" if exp is None else "waiting"}
        rows.append(row)
        oid = iv.get("order_item_id")
        if exp is not None and oid:
            want.setdefault(str(oid), []).append(len(rows) - 1)
    # Batch-read the subitem totals of every order that has an expected credit.
    import json as _json
    oids = list(want.keys())
    sub_tot: dict = {}                               # oid -> [totals]
    for i in range(0, len(oids), 40):
        chunk = oids[i:i + 40]
        try:
            d = _monday_gql('query($ids:[ID!]){items(ids:$ids){id subitems{column_values(ids:["numbers4"]){text}}}}',
                            {"ids": chunk}, token)
        except Exception:  # noqa: BLE001
            continue
        for it in (d.get("items") or []):
            tots = []
            for s in (it.get("subitems") or []):
                cv = s.get("column_values") or []
                t = (cv[0].get("text") if cv else "") or ""
                try:
                    tots.append(round(float(t.replace(",", "")), 2))
                except (ValueError, AttributeError):
                    pass
            sub_tot[str(it.get("id"))] = tots
    for oid, idxs in want.items():
        tots = sub_tot.get(oid, [])
        for ix in idxs:
            exp = rows[ix]["expected"]
            tol = max(0.02, exp * 0.01)              # ±1p or ±1%
            hit = next((t for t in tots if abs(abs(t) - exp) <= tol), None)
            if hit is not None:
                rows[ix]["cn_found"] = True
                rows[ix]["cn_amount"] = hit
                rows[ix]["state"] = "ready"
    n_ready = sum(1 for r in rows if r["state"] == "ready")
    n_waiting = sum(1 for r in rows if r["state"] == "waiting")
    n_no_expected = sum(1 for r in rows if r["state"] == "no_expected")
    return {"rows": rows, "n_ready": n_ready, "n_waiting": n_waiting, "n_no_expected": n_no_expected}


def delete_duplicate_invoices(groups=None, status_labels=None, should_cancel=None,
                              token: str | None = None) -> dict:
    """Delete the duplicate invoice subitems (keeping one per group), then resync each affected
    order's INV slots so the columns + margin are right. Finds the duplicates first if `groups` isn't
    given. Cooperative-cancel via should_cancel() — stops between deletions, leaving nothing
    half-done. Returns {ok, deleted, orders_touched, cancelled, errors}."""
    token = token or get_token()
    if groups is None:
        groups = find_duplicate_invoices(status_labels, token=token).get("groups") or []
    deleted, errors, cancelled, affected = 0, [], False, {}
    for g in groups:
        if should_cancel and should_cancel():
            cancelled = True
            break
        oid = g.get("order_item_id")
        for d in (g.get("delete") or []):
            if should_cancel and should_cancel():
                cancelled = True
                break
            sid = d.get("sub_id")
            if not sid:
                continue
            try:
                delete_subitem(sid, token=token)
                deleted += 1
                if oid:
                    affected[str(oid)] = True
            except Exception as e:  # noqa: BLE001
                errors.append({"sub_id": sid, "error": str(e)[:120]})
        if cancelled:
            break
    orders_touched = 0
    for oid in affected:                               # fix the INV slots on every order we touched
        try:
            resync_order_inv_slots(oid, token=token)
            orders_touched += 1
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, "deleted": deleted, "orders_touched": orders_touched,
            "cancelled": cancelled, "errors": errors[:40]}


# Legacy 'Total Cost' column on the Orders board. It's still ADDED in the Total Profit / Margin
# formula ({numbers48} - (fees + {numeric} + INV1..INV5)), so if it holds a value AND the INV slots
# are filled, the cost is DOUBLE-counted and the margin reads too low. Cost now lives in the INV slots.
TOTAL_COST_COL = "numeric"


def clear_total_cost_if_inv(order_item_id, token: str | None = None) -> bool:
    """Clear the legacy 'Total Cost' (numeric) column when the order's cost is already in the INV
    slots — so it isn't double-counted with INV1-5 in the Monday Total Profit / Margin formula. Only
    clears when at least one INV slot has a value AND Total Cost currently holds a non-zero value (so
    an order with no invoices yet never has its cost wiped). Returns True if it cleared it."""
    import json as _json
    token = token or get_token()
    ids = _json.dumps(INV_TOTAL_COLS + [TOTAL_COST_COL])
    data = _monday_gql("query($i:[ID!]){items(ids:$i){column_values(ids:%s){id text}}}" % ids,
                       {"i": [str(order_item_id)]}, token)
    cvs = (((data.get("items") or [{}])[0]).get("column_values") or [])
    by_id = {c["id"]: (c.get("text") or "").strip() for c in cvs}
    has_inv = any(by_id.get(c, "") for c in INV_TOTAL_COLS)
    tc = by_id.get(TOTAL_COST_COL, "")
    try:
        tc_val = float(tc.replace(",", "")) if tc else 0.0
    except ValueError:
        tc_val = 0.0
    if has_inv and tc_val != 0.0:
        set_order_number(order_item_id, TOTAL_COST_COL, None, token)      # clear to empty
        return True
    return False


def fix_margins_sweep(status_labels=None, high_margin_only: bool = True, margin_floor: float = 90.0,
                      dry_run: bool = False, token: str | None = None, should_cancel=None) -> dict:
    """Board-wide repair of the ~98% margin bug: fill any invoice totals missing from the order's INV
    slots so the Monday margin formula is right. Scans invoices in the given Payment-Status labels
    (default Needs Review + Matched), dedupes by order, and runs reconcile_order_inv_slots on each.
    With high_margin_only (default), only touches orders whose live margin is unknown or >= margin_floor
    — i.e. the broken ones — so healthy orders are left alone. Duplicate-safe (never overwrites).
    Returns {ok, orders_checked, orders_fixed, filled, items}. dry_run reports without writing."""
    status_labels = status_labels or [3, 9]           # Needs Review + Matched (TradeHub)
    data = fetch_invoices_by_status(status_labels, limit=500, token=token)
    invs = data.get("invoices") or []
    seen, orders_fixed, filled, items, cleared_tc, tot_check = set(), 0, 0, [], 0, {}
    cancelled = False
    for i in invs:
        if should_cancel and should_cancel():          # cooperative stop from the hub
            cancelled = True
            break
        oid = i.get("order_item_id")
        ono = (i.get("order_no") or "").strip()
        okey = str(oid or ono)
        if not okey or okey in seen:
            continue
        seen.add(okey)
        # Collect NON-SPLIT orders for the Shopify-vs-Monday '£ to us' total check (batched after the
        # loop). A split part (order name like 31824-2) only holds part of the order, so its '£ to us'
        # won't equal the whole Shopify total — skip those (Daniela 2026-10-28).
        _op = (i.get("order_part") or ono or "").strip()
        if i.get("shopify_order_id") and isinstance(i.get("to_us"), (int, float)) and not re.search(r"-\d+$", _op):
            tot_check[str(i.get("shopify_order_id"))] = {"order": _op or ono, "to_us": float(i.get("to_us"))}
        m = i.get("order_margin_live")
        if high_margin_only and not (m is None or (isinstance(m, (int, float)) and m >= margin_floor)):
            continue
        if not oid and ono:
            try:
                o = find_order_item_by_number(ono, token=token)
                oid = o.get("id") if o else None
            except Exception:  # noqa: BLE001
                oid = None
        if not oid:
            continue
        if dry_run:
            items.append({"order": ono, "margin": m})
            orders_fixed += 1
            continue
        try:
            n = reconcile_order_inv_slots(oid, token=token)
        except Exception as e:  # noqa: BLE001
            items.append({"order": ono, "error": str(e)[:100]})
            continue
        # Also clear the legacy 'Total Cost' (numeric) so it isn't double-counted with the INV slots
        # in the Monday margin formula (Daniela 2026-10-28).
        cleared = False
        try:
            cleared = clear_total_cost_if_inv(oid, token=token)
        except Exception:  # noqa: BLE001
            cleared = False
        if cleared:
            cleared_tc += 1
        if n or cleared:
            orders_fixed += 1
            filled += n
            items.append({"order": ono, "margin_before": m, "filled": n, "cleared_total_cost": cleared})
    # Double-check Monday's '£ to us' (numbers48) against the live Shopify order total on NON-SPLIT
    # orders — a mismatch means the recorded sell (and so the margin) is wrong. FLAGGED only, never
    # auto-overwritten (revenue is sensitive; a part-refund or edited order could be a real difference).
    total_mismatches = []
    if tot_check and not dry_run and not cancelled:
        try:
            shop = fetch_order_totals(list(tot_check.keys()))
        except Exception:  # noqa: BLE001
            shop = {}
        for sid, info in tot_check.items():
            st = shop.get(sid)
            if isinstance(st, (int, float)) and abs(st - info["to_us"]) > 0.50:
                total_mismatches.append({"order": info["order"], "monday_to_us": round(info["to_us"], 2),
                                         "shopify_total": round(st, 2), "diff": round(st - info["to_us"], 2)})
        total_mismatches.sort(key=lambda x: -abs(x["diff"]))
    return {"ok": True, "orders_checked": len(seen), "orders_fixed": orders_fixed,
            "filled": filled, "cleared_total_cost": cleared_tc, "cancelled": cancelled,
            "total_mismatches": total_mismatches[:60], "n_total_mismatches": len(total_mismatches),
            "items": items[:60]}


def delete_subitem(sub_id, token: str | None = None, attempts: int = 6) -> bool:
    """Delete a subitem (an invoice / credit note) from Monday. DESTRUCTIVE and permanent —
    the caller must confirm first. Raises on API failure.

    Retries on Monday's rate-limit / complexity-budget throttling (HTTP 429 or a
    'Complexity budget exhausted' error), backing off for the wait Monday asks for. Without
    this, deleting many subitems in a burst (e.g. the bulk 'delete duplicates' button) had the
    later deletes silently throttled, so they survived and the button had to be clicked again."""
    import time as _time
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")
    q = "mutation ($id: ID!) { delete_item(item_id: $id) { id } }"
    last_err = None
    for i in range(max(1, attempts)):
        r = requests.post(MONDAY_API, json={"query": q, "variables": {"id": str(sub_id)}},
                          headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
        if r.status_code == 429:                       # rate limited — wait and retry
            wait = _monday_retry_after(r) or (2 ** i)
            _time.sleep(min(wait, 30))
            last_err = "HTTP 429 rate limited"
            continue
        r.raise_for_status()
        payload = r.json()
        errs = payload.get("errors")
        if errs:
            blob = str(errs).lower()
            if any(w in blob for w in ("complexity", "rate limit", "try again", "throttle",
                                       "minute", "too many")):
                wait = _monday_retry_after(r) or _retry_seconds_from_errors(errs) or (2 ** i)
                _time.sleep(min(wait, 30))
                last_err = f"Monday throttled delete: {errs}"
                continue
            raise RuntimeError(f"Monday rejected delete: {errs}")
        return True
    raise RuntimeError(last_err or "Monday delete failed after retries")


def _monday_retry_after(resp):
    """Seconds to wait from a Retry-After header, or None."""
    try:
        v = resp.headers.get("Retry-After") or resp.headers.get("retry-after")
        return int(float(v)) if v else None
    except (TypeError, ValueError):
        return None


def _retry_seconds_from_errors(errs):
    """Pull a 'try again in N seconds' / retry_in_seconds hint out of a Monday errors payload."""
    import re as _re
    try:
        for e in (errs or []):
            ext = (e.get("extensions") or {}) if isinstance(e, dict) else {}
            for k in ("retry_in_seconds", "retryInSeconds", "retry_after"):
                if isinstance(ext.get(k), (int, float)):
                    return int(ext[k])
        m = _re.search(r"in\s+(\d+)\s+second", str(errs), _re.I)
        return int(m.group(1)) if m else None
    except Exception:  # noqa: BLE001
        return None


def get_invoice_status(sub_id, token: str | None = None) -> str | None:
    """Read a subitem's current Payment Status label (status7__1)."""
    token = token or get_token()
    if not token:
        raise RuntimeError("No MONDAY_API_TOKEN configured")
    q = ('query ($ids: [ID!]) { items(ids: $ids) { '
         'column_values(ids: ["status7__1"]) { text } } }')
    r = requests.post(MONDAY_API, json={"query": q, "variables": {"ids": [str(sub_id)]}},
                      headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
    r.raise_for_status()
    items = (r.json().get("data") or {}).get("items") or []
    cv = items[0].get("column_values") if items else None
    return cv[0].get("text") if cv else None


def find_kind_words(emails: list) -> dict | None:
    """Find the single most positive / appreciative customer message among
    `emails`. Returns {"quote", "about"} or None if nothing genuinely kind.
    Raises if ANTHROPIC_API_KEY isn't set or the call fails."""
    import json as _json
    import re

    key = get_secret("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("No ANTHROPIC_API_KEY configured")
    if not emails:
        return None

    block = "\n".join(
        f"{i}. SUBJECT: {e['subject']}\n   PREVIEW: {e['preview']}"
        for i, e in enumerate(emails[:60], 1))
    prompt = (
        "Below are recent customer emails (subject + first line) to a UK building-supplies "
        "retailer. Find the SINGLE most positive, appreciative or kind message — a thank-you, "
        "praise, or genuinely happy comment. Reply with ONLY a JSON object, no other text:\n"
        '{"found": true|false, '
        '"quote": "a short warm lightly-tidied version of what the customer said '
        '(max ~140 chars, keep their voice, no personal names)", '
        '"about": "2-4 word summary of what they were happy about"}\n'
        'If NONE of the emails are genuinely positive, return {"found": false}. '
        "Never invent praise that isn't there.\n\n"
        f"EMAILS:\n{block}"
    )
    r = requests.post(
        ANTHROPIC_API,
        headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
        json={"model": SENTIMENT_MODEL, "max_tokens": 300,
              "messages": [{"role": "user", "content": prompt}]},
        timeout=45,
    )
    r.raise_for_status()
    txt = r.json()["content"][0]["text"].strip()
    match = re.search(r"\{.*\}", txt, re.S)
    if not match:
        return None
    data = _json.loads(match.group(0))
    if not data.get("found") or not data.get("quote"):
        return None
    return {"quote": data["quote"].strip(), "about": (data.get("about") or "").strip()}


def fetch_sales_pulse(token: str | None = None) -> dict:
    """Today's Shopify takings vs the same clock-time yesterday (Europe/London).
    Returns {today, yesterday, count_today, ahead_pct, currency}. Raises if
    Shopify isn't configured or the orders read scope isn't granted."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    store = get_secret("SHOPIFY_STORE")
    token = token or shopify_products_token()
    tz = ZoneInfo("Europe/London")
    now = datetime.now(tz)
    today0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    yest0 = today0 - timedelta(days=1)
    yest_cutoff = yest0 + (now - today0)         # same time-of-day, yesterday
    since_utc = yest0.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")

    query = """
    query ($q: String!, $cursor: String) {
      orders(first: 250, query: $q, after: $cursor, sortKey: CREATED_AT) {
        edges { cursor node { createdAt test cancelledAt
          currentTotalPriceSet { shopMoney { amount currencyCode } } } }
        pageInfo { hasNextPage }
      }
    }"""
    qfilter = f"created_at:>={since_utc}"
    today_sum = yest_sum = 0.0
    today_n = 0
    currency = "GBP"
    cursor = None
    for _ in range(20):                          # safety cap ~5000 orders
        r = requests.post(
            f"https://{store}/admin/api/2024-10/graphql.json",
            json={"query": query, "variables": {"q": qfilter, "cursor": cursor}},
            headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
            timeout=25,
        )
        r.raise_for_status()
        payload = r.json()
        if payload.get("errors"):
            raise RuntimeError(f"Shopify error: {payload['errors']}")
        conn = payload["data"]["orders"]
        for e in conn["edges"]:
            n = e["node"]
            cursor = e["cursor"]
            if n.get("test") or n.get("cancelledAt"):
                continue
            money = (n.get("currentTotalPriceSet") or {}).get("shopMoney") or {}
            amt = float(money.get("amount") or 0)
            currency = money.get("currencyCode") or currency
            created = datetime.fromisoformat(
                n["createdAt"].replace("Z", "+00:00")).astimezone(tz)
            if created >= today0:
                today_sum += amt
                today_n += 1
            elif yest0 <= created <= yest_cutoff:
                yest_sum += amt
        if not conn["pageInfo"]["hasNextPage"]:
            break
    ahead = round((today_sum - yest_sum) / yest_sum * 100) if yest_sum > 0 else None
    return {"today": round(today_sum), "yesterday": round(yest_sum),
            "count_today": today_n, "ahead_pct": ahead, "currency": currency}


def analyze_customer_mood(emails: list) -> dict:
    """Judge overall customer mood + top themes from outstanding emails.
    Returns {mood, score, summary, themes:[{theme,count}]}. Raises if the
    ANTHROPIC_API_KEY isn't set or the call fails."""
    import json as _json
    import re

    key = get_secret("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("No ANTHROPIC_API_KEY configured")
    if not emails:
        raise RuntimeError("No emails to analyse")

    block = "\n".join(
        f"{i}. SUBJECT: {e['subject']}\n   PREVIEW: {e['preview']}"
        for i, e in enumerate(emails[:60], 1))
    prompt = (
        "You are reading the outstanding customer-support emails (subject + first line) of a UK "
        "building-supplies retailer. Judge the OVERALL customer mood from the tone of what they wrote "
        "and what they are asking for. Reply with ONLY a JSON object, no other text:\n"
        '{"mood":"Happy|Calm|Mixed|Tense|Stressed","score":<0-100>,'
        '"summary":"one short sentence on how customers feel right now",'
        '"themes":[{"theme":"short phrase","count":<int>}]}\n'
        "score = how frustrated/stressed customers are (0 = happy/calm, 100 = very angry). "
        "themes = the top 3-5 things customers want or are frustrated about, each with how many emails relate to it.\n\n"
        f"EMAILS ({len(emails)} shown):\n{block}"
    )
    r = requests.post(
        ANTHROPIC_API,
        headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
        json={"model": SENTIMENT_MODEL, "max_tokens": 700,
              "messages": [{"role": "user", "content": prompt}]},
        timeout=45,
    )
    r.raise_for_status()
    txt = r.json()["content"][0]["text"].strip()
    match = re.search(r"\{.*\}", txt, re.S)
    if not match:
        raise RuntimeError("AI returned no JSON")
    return _json.loads(match.group(0))


# ---------------------------------------------------------------------------
# QuickBooks Online (READ-ONLY) — OAuth2 + durable token storage + a small
# query client. Scope: Accounting (read). Refresh tokens ROTATE, and Streamlit
# Cloud can't write its own secrets, so the latest tokens are persisted (base64)
# on a private Monday "TradeHub Config" item. intuit_tid is logged on errors.
# ---------------------------------------------------------------------------
QBO_SCOPE = "com.intuit.quickbooks.accounting"
QBO_REDIRECT_DEFAULT = "https://tradesuperstoreonline.streamlit.app/"


def qbo_redirect_uri() -> str:
    """The OAuth redirect back to THIS app. Driven by the APP_BASE_URL env var so it works on
    whichever host serves the app (Render sets its own URL; the old Streamlit Cloud app has none set
    → falls back to the Streamlit URL). Must be registered in the Intuit app's redirect URIs."""
    u = (get_secret("APP_BASE_URL") or QBO_REDIRECT_DEFAULT).strip()
    return u if u.endswith("/") else u + "/"
QBO_AUTH_URL = "https://appcenter.intuit.com/connect/oauth2"
QBO_TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
QBO_REVOKE_URL = "https://developer.api.intuit.com/v2/oauth2/tokens/revoke"
QBO_API_BASE = "https://quickbooks.api.intuit.com"
QBO_DISCOVERY = "https://developer.api.intuit.com/.well-known/openid_configuration"
QBO_CONFIG_BOARD = "TradeHub Config"
QBO_CONFIG_ITEM = "QuickBooks OAuth"


def _qbo_creds():
    cid = get_secret("QBO_CLIENT_ID")
    csec = get_secret("QBO_CLIENT_SECRET")
    if not cid or not csec:
        raise RuntimeError("QuickBooks keys missing - set QBO_CLIENT_ID and QBO_CLIENT_SECRET "
                           "in Streamlit Secrets.")
    return cid, csec


def qbo_endpoints():
    """Auth / token / revoke endpoints from Intuit's OpenID discovery doc (defaults on failure)."""
    try:
        d = requests.get(QBO_DISCOVERY, timeout=15).json()
        return (d.get("authorization_endpoint") or QBO_AUTH_URL,
                d.get("token_endpoint") or QBO_TOKEN_URL,
                d.get("revocation_endpoint") or QBO_REVOKE_URL)
    except Exception:  # noqa: BLE001
        return QBO_AUTH_URL, QBO_TOKEN_URL, QBO_REVOKE_URL


# ---- durable token store (a private Monday config item; base64 in an update) ----
def _qbo_config_item(token=None):
    token = token or get_token()
    board_id = monday_find_or_create_board(QBO_CONFIG_BOARD, token)
    data = _monday_gql("query($b:[ID!]){boards(ids:$b){items_page(limit:10){items{id name}}}}",
                       {"b": [str(board_id)]}, token)
    items = (((data.get("boards") or [{}])[0].get("items_page") or {}).get("items") or [])
    for it in items:
        if it.get("name") == QBO_CONFIG_ITEM:
            return it["id"]
    return monday_create_item(board_id, QBO_CONFIG_ITEM, token)


def qbo_store_tokens(tokens: dict, token=None):
    import base64 as _b64
    import json as _json
    token = token or get_token()
    item_id = _qbo_config_item(token)
    blob = _b64.b64encode(_json.dumps(tokens).encode()).decode()
    monday_post_update(item_id, blob, token)
    # Phase 1: also keep the token in the database (durable) — best-effort; Monday stays the fallback.
    try:
        import supabase_db
        if supabase_db.configured():
            supabase_db.qbo_tokens_set(tokens)
    except Exception:  # noqa: BLE001
        pass


def qbo_load_tokens(token=None):
    import base64 as _b64
    import json as _json
    import re as _re
    # Database first when connected (durable) — falls back to the Monday store below.
    try:
        import supabase_db
        if supabase_db.configured():
            _t = supabase_db.qbo_tokens_get()
            if _t:
                return _t
    except Exception:  # noqa: BLE001
        pass
    token = token or get_token()
    item_id = _qbo_config_item(token)
    data = _monday_gql("query($i:[ID!]){items(ids:$i){updates(limit:1){body}}}",
                       {"i": [str(item_id)]}, token)
    ups = (((data.get("items") or [{}])[0]).get("updates") or [])
    if not ups:
        return None
    b64 = _re.sub(r"[^A-Za-z0-9+/=]", "", ups[0].get("body") or "")
    try:
        out = _json.loads(_b64.b64decode(b64).decode()) or None
    except Exception:  # noqa: BLE001
        out = None
    # Backfill the database from the Monday store so the next load is durable and self-migrating.
    if out:
        try:
            import supabase_db
            if supabase_db.configured():
                supabase_db.qbo_tokens_set(out)
        except Exception:  # noqa: BLE001
            pass
    return out


def qbo_is_connected() -> bool:
    try:
        t = qbo_load_tokens()
        return bool(t and t.get("refresh_token") and t.get("realm_id"))
    except Exception:  # noqa: BLE001
        return False


# ---- OAuth flow ----
def qbo_auth_url(state: str) -> str:
    import urllib.parse
    cid, _ = _qbo_creds()
    auth, _t, _r = qbo_endpoints()
    q = urllib.parse.urlencode({"client_id": cid, "response_type": "code", "scope": QBO_SCOPE,
                                "redirect_uri": qbo_redirect_uri(), "state": state})
    return f"{auth}?{q}"


def _qbo_token_request(form: dict) -> dict:
    import base64 as _b64
    import time as _t
    cid, csec = _qbo_creds()
    _a, tokurl, _r = qbo_endpoints()
    basic = _b64.b64encode(f"{cid}:{csec}".encode()).decode()
    hdrs = {"Authorization": "Basic " + basic, "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded"}
    for attempt in range(4):
        try:
            r = requests.post(tokurl, data=form, headers=hdrs, timeout=30)
            if r.status_code == 400:                 # invalid_grant etc - don't retry
                raise RuntimeError(f"QuickBooks auth rejected: {r.text[:200]}")
            r.raise_for_status()
            return r.json()
        except RuntimeError:
            raise
        except Exception:  # noqa: BLE001
            if attempt == 3:
                raise
            _t.sleep(1.5 * (attempt + 1))
    raise RuntimeError("QuickBooks token request failed after retries")


def qbo_exchange_code(code: str, realm_id: str) -> dict:
    """Swap the authorization code for tokens and persist them."""
    import time as _t
    j = _qbo_token_request({"grant_type": "authorization_code", "code": code,
                            "redirect_uri": qbo_redirect_uri()})
    tokens = {"refresh_token": j["refresh_token"], "access_token": j.get("access_token"),
              "access_expiry": int(_t.time()) + int(j.get("expires_in", 3600)) - 60,
              "realm_id": str(realm_id)}
    qbo_store_tokens(tokens)
    return tokens


def qbo_valid_access():
    """(access_token, realm_id), refreshing the access token if it has expired. Raises if not
    connected. The refresh token rotates, so the new one is re-persisted."""
    import time as _t
    t = qbo_load_tokens()
    if not t or not t.get("refresh_token") or not t.get("realm_id"):
        raise RuntimeError("QuickBooks isn't connected yet.")
    if t.get("access_token") and int(t.get("access_expiry", 0)) > int(_t.time()):
        return t["access_token"], t["realm_id"]
    try:
        j = _qbo_token_request({"grant_type": "refresh_token", "refresh_token": t["refresh_token"]})
    except RuntimeError as e:
        # A dead/expired refresh token (invalid_grant) → clear it so the panel offers Connect again
        # (a stale token otherwise reads as 'connected', hiding the reconnect button), and say so.
        if "auth rejected" in str(e).lower() or "invalid_grant" in str(e).lower():
            try:
                qbo_store_tokens({})
            except Exception:  # noqa: BLE001
                pass
            raise RuntimeError("QuickBooks needs reconnecting — the saved connection has expired. "
                               "Open the QuickBooks panel and click Connect QuickBooks.")
        raise
    t["access_token"] = j.get("access_token")
    t["access_expiry"] = int(_t.time()) + int(j.get("expires_in", 3600)) - 60
    t["refresh_token"] = j.get("refresh_token", t["refresh_token"])
    qbo_store_tokens(t)
    return t["access_token"], t["realm_id"]


def qbo_query(sql: str) -> dict:
    """Run a read-only QuickBooks query. Logs intuit_tid on error. Returns QueryResponse."""
    import urllib.parse
    access, realm = qbo_valid_access()
    url = (f"{QBO_API_BASE}/v3/company/{realm}/query?query="
           + urllib.parse.quote(sql) + "&minorversion=70")
    r = requests.get(url, headers={"Authorization": "Bearer " + access,
                                   "Accept": "application/json"}, timeout=30)
    tid = r.headers.get("intuit_tid")
    if r.status_code >= 400:
        print(f"[QBO] query error {r.status_code} intuit_tid={tid}: {r.text[:300]}")
        raise RuntimeError(f"QuickBooks API error {r.status_code} (ref {tid}): {r.text[:200]}")
    return ((r.json() or {}).get("QueryResponse") or {})


def qbo_company_name():
    try:
        rows = qbo_query("select * from CompanyInfo")
        return ((rows.get("CompanyInfo") or [{}])[0]).get("CompanyName")
    except Exception:  # noqa: BLE001
        return None


def qbo_disconnect():
    """Revoke the refresh token at Intuit and clear the stored tokens."""
    import base64 as _b64
    t = qbo_load_tokens()
    if t and t.get("refresh_token"):
        try:
            cid, csec = _qbo_creds()
            _a, _tk, rev = qbo_endpoints()
            basic = _b64.b64encode(f"{cid}:{csec}".encode()).decode()
            requests.post(rev, json={"token": t["refresh_token"]},
                          headers={"Authorization": "Basic " + basic, "Accept": "application/json",
                                   "Content-Type": "application/json"}, timeout=20)
        except Exception:  # noqa: BLE001
            pass
    qbo_store_tokens({})


# ---------------------------------------------------------------------------
# Supplier STATEMENT reconciliation — read a statement PDF (any layout) with
# the AI, and read the matching bills from QuickBooks, so we can reconcile what
# the supplier says we owe against what we've entered / paid.
# ---------------------------------------------------------------------------
def statement_xlsx_to_text(xlsx_bytes: bytes, max_rows: int = 2000) -> str:
    """Flatten an .xlsx/.xls supplier statement to tab-separated text so read_statement_pdf's parser
    can read it (Travis Perkins & others send statements as Excel, not PDF). Dates become ISO, blank
    trailing cells are trimmed, empty rows dropped. One line per row, across all non-empty sheets."""
    import io
    import datetime as _dt
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True, read_only=True)
    lines = []
    for ws in wb.worksheets:
        for row in ws.iter_rows(values_only=True):
            vals = list(row)
            while vals and vals[-1] in (None, ""):
                vals.pop()
            if not vals:
                continue
            cells = []
            for v in vals:
                if isinstance(v, (_dt.datetime, _dt.date)):
                    cells.append(v.strftime("%Y-%m-%d"))
                elif v is None:
                    cells.append("")
                else:
                    cells.append(str(v))
            lines.append("\t".join(cells))
            if len(lines) >= max_rows:
                break
        if len(lines) >= max_rows:
            break
    return "\n".join(lines)


def read_statement_pdf(pdf_url: str = None, pdf_bytes: bytes = None, text: str = None) -> dict:
    """Read a supplier statement of account with Claude — from a PDF (URL or bytes) OR from
    already-extracted `text` (Excel/CSV statements). Returns:
    {supplier, customer_ref, statement_date, currency, balance,
     lines:[{date, due_date, type(invoice|credit|payment), invoice_no, order_ref, amount, unpaid}],
     aged:{current, m1, m2, m3, m4plus}}. `date` = the invoice/document (issue) date for the line;
     `due_date` = the payment due date for the line if the statement shows one. Amounts GBP;
     credits/payments negative."""
    import base64 as _b64
    import hashlib as _hl
    import json as _json
    import re as _re
    key = get_secret("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("No ANTHROPIC_API_KEY configured")
    # Cache the AI read by content hash, so re-running a statement already read doesn't re-parse it
    # (the slow step). New statements still cost one read; repeats are near-instant.
    _ckey = None
    try:
        _raw = pdf_bytes if pdf_bytes is not None else (str(text).encode() if text is not None else None)
        if _raw is not None:
            _ckey = "stmt:" + _hl.sha1(_raw).hexdigest()
            import supabase_db
            if supabase_db.configured():
                _cached = supabase_db.invoice_parse_get(_ckey)
                if _cached and not _cached.get("error"):
                    return _cached
    except Exception:  # noqa: BLE001
        _ckey = _ckey if "_ckey" in dir() else None
    prompt = (
        "Read this SUPPLIER STATEMENT OF ACCOUNT carefully and extract every transaction line. "
        "Reply with ONLY a JSON object, no other text:\n"
        '{"supplier":"the supplier/company that issued the statement",'
        '"customer_ref":"our account/customer number on the statement, or null",'
        '"statement_date":"YYYY-MM-DD","currency":"GBP",'
        '"balance":<the FINAL total the statement says we owe right now — the figure printed as '
        '"Balance Outstanding" / "Balance Due" / "Total Outstanding" / "Amount Due" / the closing '
        'balance. This is the single headline total the supplier is chasing. Do NOT add up the '
        'individual invoice lines yourself, and do NOT use an aged-analysis bucket or a sub-total — '
        'use the printed outstanding balance. Number.>,'
        '"lines":[{"date":"the invoice/document (issue) date for this line, YYYY-MM-DD",'
        '"due_date":"the payment DUE date for this line if the statement shows one (a separate '
        '\\"Due Date\\"/\\"Date Due\\"/\\"Payment Due\\" column, or the invoice date plus the stated '
        'payment terms if the statement prints a due date), YYYY-MM-DD, else null",'
        '"type":"invoice OR credit OR payment (invoices/SL Inv = invoice; credit notes = credit; '
        'receipts/payments = payment)",'
        '"invoice_no":"the supplier document/invoice/credit number for this line",'
        '"order_ref":"OUR order or reference number for this line if shown (e.g. a 5-digit order), '
        'else null",'
        '"amount":<line total, number; NEGATIVE for credits and payments>,'
        '"unpaid":<amount still outstanding on this line, number, or null>}],'
        '"aged":{"current":<n>,"m1":<n>,"m2":<n>,"m3":<n>,"m4plus":<n>}}\n'
        "All amounts GBP. Credits and payments MUST be negative. Include EVERY line on the "
        "statement. If a value is genuinely absent use null. Do not invent lines or totals.\n"
        "INVOICE NUMBER — pick the right column: invoice_no must be the supplier's INVOICE/DOCUMENT "
        "number (the one printed on their actual invoices), NOT an internal finance/ledger "
        "reference. If a line shows several codes, choose the one that reads like an invoice number. "
        "**TOOLBANK statements specifically** have an 'Internal Ref.' column (e.g. FIN-2-000326856) "
        "AND a 'Transaction' column (e.g. 6006173): use the **Transaction** number as invoice_no "
        "(it matches their invoice, e.g. Invoice6006173) and NEVER use the FIN-2-... Internal Ref — "
        "put that internal ref in order_ref if you like, but not in invoice_no."
    )
    if text is not None:                         # Excel/CSV statement: send the extracted text
        content = [{"type": "text",
                    "text": prompt + "\n\nSTATEMENT CONTENT:\n" + str(text)[:150000]}]
    else:                                        # PDF statement: send the document
        if pdf_bytes is None:
            pdf = requests.get(pdf_url, timeout=90)
            pdf.raise_for_status()
            pdf_bytes = pdf.content
        b64 = _b64.standard_b64encode(pdf_bytes).decode()
        content = [{"type": "document",
                    "source": {"type": "base64", "media_type": "application/pdf", "data": b64}},
                   {"type": "text", "text": prompt}]
    body = {"model": INVOICE_MODEL, "max_tokens": 32000,   # long statements → lots of line JSON
            "messages": [{"role": "user", "content": content}]}
    r = requests.post(ANTHROPIC_API,
                      headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                               "content-type": "application/json"},
                      json=body, timeout=180)
    r.raise_for_status()
    blocks = r.json().get("content", [])
    txt = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
    m = _re.search(r"\{.*\}", txt, _re.S)
    if not m:
        raise RuntimeError("Could not read the statement PDF")
    raw = m.group(0)

    def _cache(parsed):
        if _ckey and isinstance(parsed, dict) and not parsed.get("error"):
            try:
                import supabase_db
                if supabase_db.configured():
                    supabase_db.invoice_parse_set(_ckey, parsed)
            except Exception:  # noqa: BLE001
                pass
        return parsed

    try:
        return _cache(_json.loads(raw))
    except _json.JSONDecodeError:
        # Very long statement → the model's JSON came back truncated/malformed. Salvage: rebuild
        # from the header fields + every COMPLETE line object we can parse, so reconciliation still
        # works on what we could read (better than failing the whole statement).
        def _fld(name):
            mm = _re.search(r'"%s"\s*:\s*("(?:[^"\\]|\\.)*"|-?\d[\d.]*|null)' % name, raw)
            try:
                return _json.loads(mm.group(1)) if mm else None
            except Exception:  # noqa: BLE001
                return None
        seg = raw[raw.find('"lines"'):] if '"lines"' in raw else ""
        line_objs = []
        for lm in _re.finditer(r"\{[^{}]*\}", seg):        # line objects have no nested braces
            try:
                obj = _json.loads(lm.group(0))
            except _json.JSONDecodeError:
                continue
            if obj.get("invoice_no") or obj.get("amount") is not None:
                line_objs.append(obj)
        if not line_objs:
            raise RuntimeError("Couldn't read the statement — the parse came back malformed "
                               "(the statement may be very long). Reboot and try again.")
        return _cache({"supplier": _fld("supplier"), "customer_ref": _fld("customer_ref"),
                       "statement_date": _fld("statement_date"), "currency": _fld("currency") or "GBP",
                       "balance": _fld("balance"), "lines": line_objs, "aged": {},
                       "_partial": True})


def qbo_find_vendor(name: str):
    """Best-match QuickBooks Vendor for a supplier name → {id, name, balance}. None if not found.
    Tries an exact-ish name match, then a contains match on the statement supplier."""
    import re as _re
    n = (name or "").strip()
    if not n:
        return None
    # MAXRESULTS matters: QuickBooks defaults to only 100 rows, so without it vendors past the first
    # 100 were never seen and matches failed even though the vendor exists (the "UPB isn't matched
    # though it's right there" bug). Pull all active vendors.
    rows = qbo_query("select Id, DisplayName, Balance from Vendor where Active = true MAXRESULTS 1000")
    vendors = rows.get("Vendor") or []
    low = n.lower()
    _nn = lambda s: _re.sub(r"[^a-z0-9]", "", (s or "").lower())   # punctuation/space-insensitive
    nlow = _nn(n)
    # normalised-exact, then exact, then startswith, then token-overlap
    def score(v):
        d = (v.get("DisplayName") or "").lower()
        if nlow and _nn(d) == nlow:
            return 4
        if d == low:
            return 3
        if d.startswith(low[:6]) or low.startswith(d[:6]):
            return 2
        aw, bw = set(low.split()), set(d.split())
        return 1 if (aw & bw) else 0
    vendors = [v for v in vendors if score(v) > 0]
    if not vendors:
        return None
    best = max(vendors, key=score)
    return {"id": best.get("Id"), "name": best.get("DisplayName"),
            "balance": best.get("Balance")}


def qbo_list_vendors(limit: int = 1000):
    """All ACTIVE QuickBooks vendors → [{id, name}] sorted by name — for the statement-recon supplier
    picker, so a supplier is selected (and matches QB exactly) rather than typed."""
    rows = qbo_query(f"select Id, DisplayName from Vendor where Active = true MAXRESULTS {int(limit)}")
    out = [{"id": v.get("Id"), "name": (v.get("DisplayName") or "").strip()}
           for v in (rows.get("Vendor") or []) if (v.get("DisplayName") or "").strip()]
    out.sort(key=lambda v: v["name"].lower())
    return out


def qbo_vendor_bills(vendor_id: str, limit: int = 1000):
    """QuickBooks Bills for a vendor → [{doc_no, date, total, balance, paid, ref}].
    balance 0 = paid. Read-only."""
    vid = str(vendor_id).replace("'", "''")
    rows = qbo_query(f"select Id, DocNumber, TxnDate, DueDate, TotalAmt, Balance, PrivateNote "
                     f"from Bill where VendorRef = '{vid}' MAXRESULTS {int(limit)}")
    out = []
    for b in (rows.get("Bill") or []):
        bal = b.get("Balance")
        out.append({
            "id": b.get("Id"), "doc_no": (b.get("DocNumber") or "").strip(),
            "date": b.get("TxnDate"), "due": b.get("DueDate"), "total": b.get("TotalAmt"),
            "balance": bal, "paid": (isinstance(bal, (int, float)) and abs(bal) < 0.005),
            "ref": (b.get("PrivateNote") or "").strip(),
        })
    return out


def qbo_vendor_for_docnumbers(docs, max_probe: int = 6):
    """Find which QuickBooks VENDOR actually holds bills carrying these DocNumbers. Used to correct a
    statement reconciled against the WRONG vendor record — QuickBooks can hold duplicate vendors (two
    "MB Decor"), and the name match can land on the empty one, so every invoice reads "not in
    QuickBooks". Probes up to `max_probe` distinct doc numbers (vendor-agnostic lookups) and returns
    {"vid","name","hits"} for the vendor most of them belong to, or None if none are found anywhere."""
    from collections import Counter
    cnt, names, probed = Counter(), {}, []
    for d in docs or []:
        s = str(d or "").strip()
        if not s or s in probed:
            continue
        probed.append(s)
        if len(probed) > max_probe:
            break
        doc = s.replace("'", "\\'")
        try:
            r = qbo_query(f"select VendorRef, DocNumber from Bill where DocNumber = '{doc}' MAXRESULTS 5")
        except Exception:  # noqa: BLE001
            continue
        for b in (r.get("Bill") or []):
            vr = b.get("VendorRef") or {}
            vid = str(vr.get("value") or "")
            if vid:
                cnt[vid] += 1
                if vr.get("name"):
                    names[vid] = vr["name"]
    if not cnt:
        return None
    vid, hits = cnt.most_common(1)[0]
    return {"vid": vid, "name": names.get(vid), "hits": hits}


def qbo_open_bills(limit: int = 1000):
    """EVERY unpaid QuickBooks Bill across ALL vendors in one query → the payables backbone for the
    Upcoming Payments planner. Returns [{id, doc_no, vendor_id, vendor_name, date, due, total,
    balance}] (balance > 0 = still owed). Read-only."""
    rows = qbo_query("select Id, DocNumber, TxnDate, DueDate, TotalAmt, Balance, VendorRef "
                     f"from Bill where Balance > '0' MAXRESULTS {int(limit)}")
    out = []
    for b in (rows.get("Bill") or []):
        bal = b.get("Balance")
        if not isinstance(bal, (int, float)) or abs(bal) < 0.005:
            continue
        vr = b.get("VendorRef") or {}
        out.append({
            "id": b.get("Id"), "doc_no": (b.get("DocNumber") or "").strip(),
            "vendor_id": str(vr.get("value") or ""), "vendor_name": (vr.get("name") or "").strip(),
            "date": b.get("TxnDate"), "due": b.get("DueDate"),
            "total": b.get("TotalAmt"), "balance": bal,
        })
    return out


def qbo_last_payment_dates(limit: int = 1000):
    """One query → {vendor_id: 'YYYY-MM-DD'} of each supplier's MOST RECENT bill-payment date.
    Ordered newest-first, so the first date seen per vendor is their latest payment."""
    rows = qbo_query(f"select * from BillPayment order by TxnDate desc MAXRESULTS {int(limit)}")
    out = {}
    for p in (rows.get("BillPayment") or []):
        vid = str((p.get("VendorRef") or {}).get("value") or "")
        date = (p.get("TxnDate") or "")[:10]
        if vid and date and vid not in out:
            out[vid] = date
    return out


def qbo_vendor_payments(vendor_id: str, limit: int = 1000):
    """Map each PAID Bill id → the remittance/payment it was settled under:
    {bill_id: {"ref": "<payment reference e.g. Storm B100826>", "date": "YYYY-MM-DD"}}.
    ref = the BillPayment's reference no (DocNumber), else its memo (PrivateNote)."""
    vid = str(vendor_id).replace("'", "''")
    rows = qbo_query(f"select * from BillPayment where VendorRef = '{vid}' "
                     f"MAXRESULTS {int(limit)}")
    out = {}
    for p in (rows.get("BillPayment") or []):
        ref = (p.get("DocNumber") or p.get("PrivateNote") or "").strip()
        date = p.get("TxnDate")
        for line in (p.get("Line") or []):
            for lk in (line.get("LinkedTxn") or []):
                if lk.get("TxnType") == "Bill" and lk.get("TxnId"):
                    out[str(lk["TxnId"])] = {"ref": ref, "date": date}
    return out


# ---- Statement supplier -> QuickBooks vendor mapping (learned once, remembered). Stored (base64)
# on a Monday "Statement Vendor Map" item so it survives restarts. ----
QBO_VENDORMAP_ITEM = "Statement Vendor Map"


def _config_item_named(item_name, token=None):
    token = token or get_token()
    board_id = monday_find_or_create_board(QBO_CONFIG_BOARD, token)
    data = _monday_gql("query($b:[ID!]){boards(ids:$b){items_page(limit:20){items{id name}}}}",
                       {"b": [str(board_id)]}, token)
    items = (((data.get("boards") or [{}])[0].get("items_page") or {}).get("items") or [])
    for it in items:
        if it.get("name") == item_name:
            return it["id"]
    return monday_create_item(board_id, item_name, token)


def qbo_vendor_map_load(token=None):
    """{normalised supplier name: {id, name}} of learned statement->QuickBooks vendor mappings."""
    import base64 as _b64
    import json as _json
    import re as _re
    token = token or get_token()
    item_id = _config_item_named(QBO_VENDORMAP_ITEM, token)
    data = _monday_gql("query($i:[ID!]){items(ids:$i){updates(limit:1){body}}}",
                       {"i": [str(item_id)]}, token)
    ups = (((data.get("items") or [{}])[0]).get("updates") or [])
    out = {}
    if ups:
        b64 = _re.sub(r"[^A-Za-z0-9+/=]", "", ups[0].get("body") or "")
        try:
            out = _json.loads(_b64.b64decode(b64).decode()) or {}
        except Exception:  # noqa: BLE001
            out = {}
    # Merge with the database (DB authoritative), backfilling any Monday-only entries into it.
    try:
        import supabase_db
        if supabase_db.configured():
            db = supabase_db.vendor_map_load() or {}
            for k, v in out.items():
                if k not in db and isinstance(v, dict) and v.get("id"):
                    supabase_db.vendor_map_save(k, v["id"], v.get("name") or "")
            return {**out, **db}
    except Exception:  # noqa: BLE001
        pass
    return out


def qbo_vendor_map_save(supplier_key: str, vendor_id, vendor_name: str, token=None):
    """Remember that a statement supplier maps to this QuickBooks vendor."""
    import base64 as _b64
    import json as _json
    token = token or get_token()
    m = qbo_vendor_map_load(token)
    m[supplier_key] = {"id": str(vendor_id), "name": vendor_name}
    item_id = _config_item_named(QBO_VENDORMAP_ITEM, token)
    monday_post_update(item_id, _b64.b64encode(_json.dumps(m).encode()).decode(), token)
    # Also keep it in the database (durable) — best-effort, Monday stays the fallback.
    try:
        import supabase_db
        if supabase_db.configured():
            supabase_db.vendor_map_save(supplier_key, vendor_id, vendor_name)
    except Exception:  # noqa: BLE001
        pass


def list_supplier_names(token=None) -> list:
    """The supplier names from the 'Suppliers and Contacts' board (9826930125) — the GROUP titles,
    which are the supplier universe (one group per supplier). Used for statement coverage ('which
    suppliers are we missing a statement for')."""
    token = token or get_token()
    try:
        data = _monday_gql('query { boards(ids: 9826930125) { groups { title } } }', {}, token)
        groups = (((data.get("boards") or [{}])[0]).get("groups") or [])
        return [g.get("title") for g in groups if (g.get("title") or "").strip()]
    except Exception:  # noqa: BLE001
        return []


def list_supplier_emails(token=None) -> dict:
    """{normalised supplier name: best accounts email} from the Suppliers board (9826930125)
    subitems (Email col text_mkws3sgb). Prefers an accounts/credit/invoicing/remittance contact,
    then an account manager, then any. Keyed by BOTH the group title and the item name (normalised)
    so a QuickBooks/statement supplier name can be matched. Emails are cleaned of mailto:/quotes/
    trailing junk."""
    import re as _re
    token = token or get_token()

    def _clean(e):
        e = _re.sub(r"^\s*mailto:", "", (e or "").strip(), flags=_re.I)
        m = _re.search(r"[\w.+-]+@[\w.-]+\.\w+", e)
        return m.group(0).rstrip(".") if m else ""

    def _norm(s):
        return _re.sub(r"[^a-z0-9]", "", (s or "").lower())

    def _rank(name):
        n = (name or "").lower()
        if any(k in n for k in ("account", "credit", "invoic", "remit", "billing", "ledger")) and "manager" not in n:
            return 0
        if "manager" in n:
            return 1
        return 2

    q = ('query($b:ID!){boards(ids:[$b]){items_page(limit:200){items{name group{title} '
         'subitems{name column_values(ids:["text_mkws3sgb"]){text}}}}}}')
    try:
        data = _monday_gql(q, {"b": "9826930125"}, token)
    except Exception:  # noqa: BLE001
        return {}
    items = ((((data.get("boards") or [{}])[0]).get("items_page") or {}).get("items") or [])
    out = {}
    for it in items:
        cands = []
        for sub in (it.get("subitems") or []):
            cv = sub.get("column_values") or []
            email = _clean(cv[0].get("text") if cv else "")
            if email:
                cands.append((sub.get("name") or "", email))
        if not cands:
            continue
        cands.sort(key=lambda c: _rank(c[0]))
        best = cands[0][1]
        for k in ((it.get("group") or {}).get("title"), it.get("name")):
            if k and _norm(k) not in out:
                out[_norm(k)] = best
    return out


def fetch_supplier_credit_limits(token=None):
    """{supplier/account name: credit limit (£)} from the 'Suppliers and Contacts' board
    (9826930125), Credit Limit column numeric_mkxckems. Keyed by both the group (supplier)
    name and the item name so either can be matched to a QuickBooks vendor."""
    token = token or get_token()
    data = _monday_gql(
        'query { boards(ids: 9826930125) { groups { title } items_page(limit: 500) { items { '
        'name group { title } column_values(ids: ["numeric_mkxckems"]) { text } } } } }', {}, token)
    boards = data.get("boards") or []
    items = (((boards[0] if boards else {}).get("items_page") or {}).get("items") or [])
    out = {}
    for it in items:
        cv = it.get("column_values") or []
        txt = (cv[0].get("text") if cv else "") or ""
        try:
            lim = float(txt.replace(",", "").replace("£", "").strip())
        except (ValueError, AttributeError):
            continue
        for key in ((it.get("group") or {}).get("title"), it.get("name")):
            if key:
                out[key] = lim
    return out


def fetch_supplier_directory(token=None) -> list:
    """Active suppliers from the 'Suppliers and Contacts' board (9826930125), ONE entry per GROUP
    (supplier), aggregated: account number, Cash/Credit, credit limit, delivery charges, payment terms,
    and every contact (role/name/email/phone) from the group's items + their subitems. Powers the
    Aftersales booklet's read-only reference panel. Returns [] on failure."""
    import re as _re
    token = token or get_token()
    try:
        data = _monday_gql(
            'query { boards(ids: 9826930125) { groups { title } items_page(limit: 300) { items { '
            'name group { title } column_values(ids: ["text_mktv3twq","color_mktvz51q",'
            '"numeric_mkxckems","text_mkwsfsm3","text_mkwsg4yn"]) { id text } '
            'subitems { name column_values(ids: ["text_mkws3sgb","text_mkwsxa5n"]) { id text } } } } } }',
            {}, token)
    except Exception:  # noqa: BLE001
        return []
    board = (data.get("boards") or [{}])[0]
    order = [g.get("title") for g in (board.get("groups") or []) if (g.get("title") or "").strip()]
    items = ((board.get("items_page") or {}).get("items") or [])
    by_group = {}
    for it in items:
        g = ((it.get("group") or {}).get("title") or "").strip()
        if not g:
            continue
        e = by_group.setdefault(g, {"supplier": g, "account_number": "", "account_type": "",
                                    "credit_limit": "", "delivery": "", "payment_terms": "", "contacts": []})
        cv = {c["id"]: (c.get("text") or "").strip() for c in (it.get("column_values") or [])}
        for col, key in (("text_mktv3twq", "account_number"), ("color_mktvz51q", "account_type"),
                         ("numeric_mkxckems", "credit_limit"), ("text_mkwsfsm3", "delivery"),
                         ("text_mkwsg4yn", "payment_terms")):
            if cv.get(col) and not e[key]:
                e[key] = cv[col]
        for sub in (it.get("subitems") or []):
            scv = {c["id"]: (c.get("text") or "").strip() for c in (sub.get("column_values") or [])}
            email = _re.sub(r"^mailto:", "", scv.get("text_mkws3sgb", ""))
            phone = scv.get("text_mkwsxa5n", "")
            if "@" in phone and "@" not in email:          # columns occasionally swapped on the board
                email, phone = phone, email
            role = (sub.get("name") or "").strip()
            if role or email or phone:
                e["contacts"].append({"role": role, "email": email, "phone": phone})
    out = [by_group[g] for g in order if g in by_group]
    out += [e for g, e in by_group.items() if g not in order]
    return out


# ---- Saved statement reconciliations (latest per supplier), shown on login. Stored (base64) on
# a Monday "Statement Reconciliations" config item. ----
QBO_RECON_ITEM = "Statement Reconciliations"


def _recon_monday_blob(token=None):
    """The legacy Monday text-blob store of saved reconciliations ({supplier_key: snapshot}). Used
    only as a fallback when Supabase isn't configured — a single Monday update caps out once many
    full snapshots are stored (which silently reset the list to just the latest run)."""
    import base64 as _b64
    import json as _json
    import re as _re
    token = token or get_token()
    item_id = _config_item_named(QBO_RECON_ITEM, token)
    data = _monday_gql("query($i:[ID!]){items(ids:$i){updates(limit:1){body}}}",
                       {"i": [str(item_id)]}, token)
    ups = (((data.get("items") or [{}])[0]).get("updates") or [])
    if not ups:
        return {}
    b64 = _re.sub(r"[^A-Za-z0-9+/=]", "", ups[0].get("body") or "")
    try:
        return _json.loads(_b64.b64decode(b64).decode()) or {}
    except Exception:  # noqa: BLE001
        return {}


def recon_load_all(token=None):
    """{supplier_key: snapshot} of the latest saved statement reconciliation per supplier. MERGES
    both stores so nothing can vanish: the legacy Monday blob as a base, with Supabase (the durable,
    no-size-cap source of truth) overlaid on top per vendor. So entries survive whether they were
    saved to Monday (older runs) or Supabase (now)."""
    merged = {}
    try:
        merged.update(_recon_monday_blob(token) or {})
    except Exception:  # noqa: BLE001
        pass
    try:
        import supabase_db
        if supabase_db.configured():
            db = supabase_db.recon_load_all() or {}
            merged.update(db)                 # Supabase wins per vendor (newest)
    except Exception:  # noqa: BLE001
        pass
    return merged


def recon_save(supplier_key: str, snapshot: dict, token=None):
    """Save/replace the latest reconciliation snapshot for a supplier (one per QuickBooks vendor).
    Writes to Supabase (durable, no size cap) when configured — that's the source of truth and avoids
    the Monday-blob size limit that was resetting the list to just the last run. Only falls back to
    the Monday blob when there's no database."""
    vid = str(snapshot.get("vid") or "")
    ok_db = False
    try:
        import supabase_db
        if supabase_db.configured():
            ok_db = bool(supabase_db.recon_save(vid or supplier_key, snapshot))
            if ok_db:
                try:
                    supabase_db.audit("", "recon_save",
                                      str(snapshot.get("supplier") or supplier_key), supplier_key)
                except Exception:  # noqa: BLE001
                    pass
    except Exception:  # noqa: BLE001
        ok_db = False
    # Also keep the Monday blob updated (one-per-vendor replace) as a fallback — but when Supabase
    # already has it, skip the Monday write if the blob would get too big (the old overflow bug).
    try:
        import base64 as _b64
        import json as _json
        token = token or get_token()
        m = _recon_monday_blob(token)
        if vid:
            m = {k: v for k, v in m.items()
                 if k == supplier_key or str(v.get("vid") or "") != vid}
        m[supplier_key] = snapshot
        body = _b64.b64encode(_json.dumps(m).encode()).decode()
        if not (ok_db and len(body) > 350000):
            item_id = _config_item_named(QBO_RECON_ITEM, token)
            monday_post_update(item_id, body, token)
    except Exception:  # noqa: BLE001
        pass


def recon_delete(supplier_key: str, vid: str | None = None, token=None) -> bool:
    """Remove a saved reconciliation so it drops off the list — from Supabase (all rows for the
    vendor) and the legacy Monday blob. Returns True if anything was removed."""
    vid = str(vid or "") or (supplier_key[1:] if str(supplier_key).startswith("v") else "")
    done = False
    try:
        import supabase_db
        if supabase_db.configured() and vid:
            done = bool(supabase_db.recon_delete(vid)) or done
    except Exception:  # noqa: BLE001
        pass
    try:
        import base64 as _b64
        import json as _json
        token = token or get_token()
        m = _recon_monday_blob(token)
        if m:
            keep = {k: v for k, v in m.items()
                    if k != supplier_key and not (vid and str(v.get("vid") or "") == vid)}
            if len(keep) != len(m):
                item_id = _config_item_named(QBO_RECON_ITEM, token)
                monday_post_update(item_id, _b64.b64encode(_json.dumps(keep).encode()).decode(), token)
                done = True
    except Exception:  # noqa: BLE001
        pass
    return done


# ---- Applied credit notes --------------------------------------------------------------------
# Credit notes live only on the supplier statement — QuickBooks has no API to apply a vendor credit,
# so once a credit is used on a remittance nothing stops it reappearing on the next statement rec and
# being double-counted. This little ledger remembers which credits have been applied (per QB vendor)
# so they're flagged 'already applied' and not offered again. Same Monday-blob pattern as recon_save.
QBO_CREDITS_ITEM = "Applied Credit Notes"


def _credit_key(ref, amount) -> str:
    """Stable key for a credit note = normalised ref + absolute amount (2dp), so the same credit
    matches across statements even if the sign or spacing differs."""
    import re as _re
    r = _re.sub(r"[^a-z0-9]", "", str(ref or "").lower())
    try:
        a = f"{abs(float(amount or 0)):.2f}"
    except Exception:  # noqa: BLE001
        a = "0.00"
    return f"{r}|{a}"


def applied_credits_load(token=None) -> dict:
    """{vid: {credit_key: {ref, amount, date, applied_at, remit_ref}}} of credit notes already used."""
    import base64 as _b64
    import json as _json
    import re as _re
    token = token or get_token()
    item_id = _config_item_named(QBO_CREDITS_ITEM, token)
    data = _monday_gql("query($i:[ID!]){items(ids:$i){updates(limit:1){body}}}",
                       {"i": [str(item_id)]}, token)
    ups = (((data.get("items") or [{}])[0]).get("updates") or [])
    if not ups:
        return {}
    b64 = _re.sub(r"[^A-Za-z0-9+/=]", "", ups[0].get("body") or "")
    try:
        return _json.loads(_b64.b64decode(b64).decode()) or {}
    except Exception:  # noqa: BLE001
        return {}


def _applied_credits_write(m: dict, token=None):
    import base64 as _b64
    import json as _json
    token = token or get_token()
    item_id = _config_item_named(QBO_CREDITS_ITEM, token)
    monday_post_update(item_id, _b64.b64encode(_json.dumps(m).encode()).decode(), token)


def applied_credits_mark(vid, credits, remit_ref="", token=None) -> int:
    """Record credit notes as applied for a vendor. credits: [{ref, amount, date}]. Returns count."""
    import time as _t
    if not vid or not credits:
        return 0
    token = token or get_token()
    m = applied_credits_load(token)
    vid = str(vid)
    bucket = dict(m.get(vid) or {})
    stamp = _t.strftime("%Y-%m-%d")
    n = 0
    for c in credits:
        if not (c.get("ref") or c.get("amount")):
            continue
        bucket[_credit_key(c.get("ref"), c.get("amount"))] = {
            "ref": c.get("ref"), "amount": c.get("amount"), "date": c.get("date"),
            "applied_at": stamp, "remit_ref": remit_ref}
        n += 1
    m[vid] = bucket
    _applied_credits_write(m, token)
    return n


def applied_credits_unmark(vid, credits, token=None) -> int:
    """Remove credit notes from the applied store (undo). Returns count removed."""
    if not vid or not credits:
        return 0
    token = token or get_token()
    m = applied_credits_load(token)
    vid = str(vid)
    bucket = dict(m.get(vid) or {})
    n = 0
    for c in credits:
        k = _credit_key(c.get("ref"), c.get("amount"))
        if k in bucket:
            del bucket[k]
            n += 1
    if bucket:
        m[vid] = bucket
    else:
        m.pop(vid, None)
    _applied_credits_write(m, token)
    return n


def applied_credits_annotate(vid, credits, token=None) -> list:
    """Return the credits list with 'applied'/'applied_at'/'remit_ref' set from the store."""
    if not credits:
        return credits or []
    try:
        bucket = (applied_credits_load(token).get(str(vid)) or {})
    except Exception:  # noqa: BLE001
        return credits
    out = []
    for c in credits:
        cc = dict(c)
        rec = bucket.get(_credit_key(c.get("ref"), c.get("amount")))
        if rec:
            cc.update(applied=True, applied_at=rec.get("applied_at"), remit_ref=rec.get("remit_ref"))
        out.append(cc)
    return out


def _config_file_column(token=None):
    """(board_id, file_column_id) for a 'Statement' file column on the TradeHub Config board;
    created if it doesn't exist."""
    token = token or get_token()
    board_id = monday_find_or_create_board(QBO_CONFIG_BOARD, token)
    data = _monday_gql("query($b:[ID!]){boards(ids:$b){columns{id title type}}}",
                       {"b": [str(board_id)]}, token)
    cols = ((data.get("boards") or [{}])[0]).get("columns") or []
    for c in cols:
        if c.get("type") == "file" and c.get("title") == "Statement":
            return board_id, c["id"]
    cd = _monday_gql(
        'mutation($b:ID!){create_column(board_id:$b,title:"Statement",column_type:file){id}}',
        {"b": str(board_id)}, token)
    return board_id, (cd.get("create_column") or {}).get("id")


def recon_upload_statement(file_bytes: bytes, filename: str, token=None):
    """Upload a statement file to the reconciliation config item; return its Monday asset id
    (use monday_asset_url(asset_id) to get a fresh download link later)."""
    token = token or get_token()
    _board, col = _config_file_column(token)
    item_id = _config_item_named(QBO_RECON_ITEM, token)
    q = ('mutation ($file: File!) { add_file_to_column (item_id: %s, column_id: "%s", file: $file) '
         '{ assets { id created_at } } }' % (item_id, col))
    r = requests.post("https://api.monday.com/v2/file",
                      headers={"Authorization": token},
                      data={"query": q, "map": '{"file":"variables.file"}'},
                      files={"file": (filename or "statement.pdf", file_bytes,
                                      "application/octet-stream")}, timeout=180)
    r.raise_for_status()
    payload = r.json()
    if "errors" in payload:
        raise RuntimeError(f"Monday file upload error: {payload['errors']}")
    assets = (((payload.get("data") or {}).get("add_file_to_column") or {}).get("assets") or [])
    if not assets:
        return None
    return max(assets, key=lambda a: int(a.get("id") or 0)).get("id")


def qbo_create(entity: str, body: dict) -> dict:
    """Create an object in QuickBooks (a WRITE). Logs intuit_tid. Returns the created object."""
    access, realm = qbo_valid_access()
    url = f"{QBO_API_BASE}/v3/company/{realm}/{entity}?minorversion=70"
    r = requests.post(url, headers={"Authorization": "Bearer " + access, "Accept": "application/json",
                                    "Content-Type": "application/json"}, json=body, timeout=30)
    tid = r.headers.get("intuit_tid")
    if r.status_code >= 400:
        print(f"[QBO] create {entity} error {r.status_code} intuit_tid={tid}: {r.text[:400]}")
        raise RuntimeError(f"QuickBooks write error {r.status_code} (ref {tid}): {r.text[:220]}")
    return r.json()


# QuickBooks Bill defaults — copied from the Make "Create a Bill on QB" scenario so a native bill is
# built IDENTICALLY (these ids are specific to Trade Superstore's QuickBooks company).
QBO_BILL_ACCOUNT_REF = "8"      # the purchases/cost expense account
QBO_BILL_TAX_CODE_REF = "6"     # 20% VAT (standard)
QBO_BILL_TERM_REF = "3"         # payment terms


def qbo_create_bill(vendor_id, doc_number, total_inc_vat, txn_date=None, description=None,
                    private_note=None) -> dict:
    """Create a supplier bill in QuickBooks — the native replacement for Make's 'Create a Bill on QB'
    scenario, built to the SAME shape: one ex-VAT AccountBasedExpenseLine (total ÷ 1.2) on account 8
    at tax code 6 (20% VAT), DocNumber = the invoice number, TaxExcluded, terms 3. TxnDate is set to
    the invoice date when given (Make left it as today). Returns the created bill. Raises on error."""
    ex_vat = round(float(total_inc_vat) / 1.2, 2)
    body = {
        "VendorRef": {"value": str(vendor_id)},
        "DocNumber": str(doc_number)[:21],          # QuickBooks DocNumber max length is 21
        "GlobalTaxCalculation": "TaxExcluded",
        "SalesTermRef": {"value": QBO_BILL_TERM_REF},
        "TxnTaxDetail": {"TxnTaxCodeRef": {"value": QBO_BILL_TAX_CODE_REF}},
        "Line": [{
            "DetailType": "AccountBasedExpenseLineDetail",
            "Amount": ex_vat,
            "Description": (description or str(doc_number))[:4000],
            "AccountBasedExpenseLineDetail": {
                "AccountRef": {"value": QBO_BILL_ACCOUNT_REF},
                "TaxCodeRef": {"value": QBO_BILL_TAX_CODE_REF},
            },
        }],
    }
    if private_note:
        body["PrivateNote"] = str(private_note)[:4000]
    if txn_date:
        body["TxnDate"] = str(txn_date)[:10]
    return qbo_create("bill", body)


def qbo_approve_invoice(invoice_no, inv_date=None) -> dict:
    """Approve ONE invoice to QuickBooks: resolve the vendor, create the bill (idempotent — never
    double-creates), and mark the Monday subitem 'Approved (To QB by TradeHub)'. inv_date is a
    fallback when Monday has no invoice date (else today). The reusable core of the manual
    /recon/approve, used by the scheduled auto-approver. Returns {ok, detail}."""
    import datetime as _dt
    import recon_core
    name = (invoice_no or "").strip()
    if not name:
        return {"ok": False, "detail": "no invoice number"}
    det = (subitems_bill_details([name]) or {}).get(name)
    if not det:
        return {"ok": False, "detail": "couldn't find this invoice on Monday"}
    d = (det.get("invoice_date") or inv_date or "")[:10] or _dt.date.today().isoformat()
    total = det.get("total")
    if not isinstance(total, (int, float)) or total == 0:
        return {"ok": False, "detail": "no invoice total on Monday"}
    # Credit note (negative total): never post as a QB bill — QuickBooks rejects negative bills with a
    # business-validation error (SC10972), and a credit belongs as a Vendor Credit, handled manually.
    # Skip cleanly so neither the manual Push nor the auto-pusher throws a QB error on it.
    if total < 0:
        return {"ok": False, "credit_note": True,
                "detail": "credit note — not auto-pushed to QuickBooks (enter it as a vendor credit)"}
    supplier = det.get("supplier") or ""
    try:
        vinfo = (qbo_vendor_map_load() or {}).get(recon_core.norm_code(supplier))
        vid = vinfo.get("id") if vinfo else None
        if not vid:
            v = qbo_find_vendor(supplier)
            vid = v.get("id") if v else None
    except Exception:  # noqa: BLE001
        vid = None
    if not vid:
        return {"ok": False, "detail": f"couldn't match supplier “{supplier}” to a QuickBooks vendor"}
    if not det.get("invoice_date") and det.get("sub_id"):
        try:
            set_subitem_text(det["sub_id"], "date_mm3d1ear", d)
        except Exception:  # noqa: BLE001
            pass
    try:
        if qbo_bill_exists(name):
            created = "already on QuickBooks"
        else:
            qbo_create_bill(vid, name, total, txn_date=d, description=name,
                            private_note=det.get("parent_name"))
            created = f"bill created in QuickBooks (£{total:,.2f})"
        if det.get("sub_id"):
            try:
                set_invoice_status(det["sub_id"], "Approved (To QB by TradeHub)", create_missing=True)
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True, "detail": created}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "detail": str(e)[:160]}


def subitems_bill_details(names, token=None) -> dict:
    """For invoice numbers (subitem names), return {name: {sub_id, total, invoice_date, status,
    parent_name}} — everything needed to create a QuickBooks bill for an approved-but-missing
    invoice. Exact-name match on the invoices subitems board."""
    import re as _re
    token = token or get_token()

    def _num(v):
        if v in (None, ""):
            return None
        t = _re.sub(r"[^0-9.\-]", "", str(v))
        try:
            return float(t) if t not in ("", "-", ".", "-.") else None
        except ValueError:
            return None

    import json as _json
    uniq = list(dict.fromkeys(str(n).strip() for n in (names or []) if str(n).strip()))
    out = {}
    q = ('query($b:ID!,$vals:[String]!){items_page_by_column_values(board_id:$b,limit:500,'
         'columns:[{column_id:"name",column_values:$vals}]){items{id name '
         'column_values(ids:["numbers4","status7__1","date_mm3d1ear","file_mm38gx3j"]){id text value} '
         'parent_item{name column_values(ids:["dropdown_mkyqdeqd"]){text}}}}}')
    for i in range(0, len(uniq), 50):
        chunk = uniq[i:i + 50]
        try:
            data = _monday_gql(q, {"b": str(SUBITEMS_BOARD_ID), "vals": chunk}, token)
        except Exception:  # noqa: BLE001
            continue
        for it in (((data.get("items_page_by_column_values") or {}).get("items")) or []):
            cvs = {c["id"]: (c.get("text") or "") for c in (it.get("column_values") or [])}
            raw = {c["id"]: c.get("value") for c in (it.get("column_values") or [])}
            asset_id = None
            try:
                files = (_json.loads(raw.get("file_mm38gx3j") or "{}") or {}).get("files") or []
                if files:
                    asset_id = files[0].get("assetId")
            except Exception:  # noqa: BLE001
                asset_id = None
            parent = it.get("parent_item") or {}
            pcv = parent.get("column_values") or []
            out[str(it.get("name") or "").strip()] = {
                "sub_id": it.get("id"), "total": _num(cvs.get("numbers4")),
                "invoice_date": cvs.get("date_mm3d1ear") or "",
                "status": cvs.get("status7__1") or "",
                "parent_name": parent.get("name") or "",
                "supplier": (pcv[0].get("text") if pcv else "") or "",
                "asset_id": asset_id,
            }
    return out


def qbo_bill_exists(doc_number) -> bool:
    """True if a QuickBooks Bill with this DocNumber already exists — the duplicate guard before
    creating a bill (so re-approving, or a bill Make already made, never double-creates). Tolerant of a
    leading-zero difference (e.g. '6036010' vs '06036010') so it never creates a duplicate just because
    the zero-padding differs between the statement and QuickBooks (Daniela 2026-12-07)."""
    doc = str(doc_number or "").strip()
    if not doc:
        return False
    core = doc.lstrip("0") or doc
    cands = {doc, core, "0" + core, "00" + core}
    inlist = ",".join("'" + c.replace("'", "\\'") + "'" for c in cands if c)
    try:
        r = qbo_query(f"select Id from Bill where DocNumber in ({inlist}) MAXRESULTS 1")
        return bool(r.get("Bill"))
    except Exception:  # noqa: BLE001
        return False


def qbo_bank_accounts():
    """QuickBooks bank accounts → [{id, name}] for the 'pay from' picker."""
    rows = qbo_query("select Id, Name from Account where AccountType = 'Bank' MAXRESULTS 100")
    return [{"id": a.get("Id"), "name": a.get("Name")} for a in (rows.get("Account") or [])]


def qbo_pay_bills(vendor_id, bank_account_id, lines, memo="", date=None, doc_no=""):
    """Create a QuickBooks BillPayment that settles the given bills (marks them paid).
    lines = [{bill_id, amount}]. memo → the payment's PrivateNote; doc_no → its Ref no. (DocNumber,
    e.g. 'B160826') so the payment is named in QuickBooks, not just noted."""
    total = round(sum(float(l["amount"]) for l in lines), 2)
    body = {
        "VendorRef": {"value": str(vendor_id)},
        "PayType": "Check",
        "CheckPayment": {"BankAccountRef": {"value": str(bank_account_id)}},
        "TotalAmt": total,
        "PrivateNote": memo or "",
        "Line": [{"Amount": round(float(l["amount"]), 2),
                  "LinkedTxn": [{"TxnId": str(l["bill_id"]), "TxnType": "Bill"}]} for l in lines],
    }
    if doc_no:
        body["DocNumber"] = str(doc_no)[:21]      # QuickBooks caps DocNumber at 21 chars
    if date:
        body["TxnDate"] = date
    return qbo_create("billpayment", body)


# ---------------------------------------------------------------------------
# Pull supplier STATEMENTS straight from the accounts@ inbox — find the most
# recent statement email from each supplier so they can be reconciled without
# hunting through the mailbox. Reading only (Mail.Read); nothing is sent.
# ---------------------------------------------------------------------------
_STATEMENT_EXT = (".pdf", ".xlsx", ".xls", ".csv")
_STATEMENT_HINTS = ("statement", "stmt", "soa", "s.o.a", "aged", "s/a")


def _looks_like_statement(att_name: str, subject: str) -> bool:
    n = (att_name or "").lower()
    if not n.endswith(_STATEMENT_EXT):
        return False
    blob = n + " " + (subject or "").lower()
    return any(k in blob for k in _STATEMENT_HINTS)


def fetch_supplier_statements(mailbox: str, since_days: int = 120, max_msgs: int = 200,
                              folder_name: str = "Statement", token: str | None = None) -> list:
    """Scan a mailbox folder for statement emails and return the LATEST one per supplier:
    [{supplier, from_email, domain, subject, received, message_id, attachment_id,
      attachment_name, attachment_ctype}]. Groups by sender domain; messages are read newest
    first so the first hit per domain is the latest. Attachment bytes are NOT downloaded here.

    Looks in the `folder_name` sub-folder first (where a mailbox rule files statements) — there
    every attachment is treated as a statement. If that folder isn't found, it falls back to the
    Inbox and only keeps attachments that look like statements by name/subject."""
    from datetime import datetime, timedelta, timezone
    token = token or ms_token()
    since = datetime.now(timezone.utc) - timedelta(days=since_days)
    folder = _find_folder(mailbox, folder_name, token) if folder_name else None
    in_statements_folder = folder is not None
    scope = f"mailFolders/{folder['id']}" if in_statements_folder else "mailFolders/inbox"
    # Step 1: list recent messages (newest first). No $expand/$filter — Graph 400s when those are
    # combined with $orderby on a message collection; we filter in Python instead.
    r = requests.get(
        f"{GRAPH}/users/{mailbox}/{scope}/messages",
        headers={"Authorization": f"Bearer {token}"},
        params={"$top": str(max_msgs), "$orderby": "receivedDateTime desc",
                "$select": "subject,from,receivedDateTime,hasAttachments"},
        timeout=45,
    )
    r.raise_for_status()
    seen: dict = {}
    for m in r.json().get("value", []):
        if not m.get("hasAttachments"):
            continue
        rec = m.get("receivedDateTime") or ""
        try:
            if rec and datetime.fromisoformat(rec.replace("Z", "+00:00")) < since:
                continue
        except ValueError:
            pass
        frm = ((m.get("from") or {}).get("emailAddress") or {})
        addr = (frm.get("address") or "").lower()
        domain = addr.split("@")[-1] if "@" in addr else addr
        key = domain or addr
        if key in seen:
            continue
        subj = m.get("subject") or ""
        # Step 2: only for the latest message per supplier, fetch its attachments to grab the file.
        try:
            ar = requests.get(
                f"{GRAPH}/users/{mailbox}/messages/{m['id']}/attachments",
                headers={"Authorization": f"Bearer {token}"},
                params={"$select": "id,name,contentType,size"}, timeout=30)
            ar.raise_for_status()
            atts = ar.json().get("value", [])
        except Exception:  # noqa: BLE001
            atts = []
        att = None
        for a in atts:
            nm = (a.get("name") or "").lower()
            ok = (nm.endswith(_STATEMENT_EXT) if in_statements_folder
                  else _looks_like_statement(a.get("name"), subj))
            if ok:
                att = a
                break
        if not att:
            continue
        seen[key] = {"supplier": frm.get("name") or domain or addr,
                     "from_email": addr, "domain": domain, "subject": subj.strip(),
                     "received": rec[:10],
                     "message_id": m.get("id"), "attachment_id": att.get("id"),
                     "attachment_name": att.get("name"),
                     "attachment_ctype": (att.get("contentType") or "")}
    return sorted(seen.values(), key=lambda d: d["received"], reverse=True)


def fetch_statement_attachment(mailbox: str, message_id: str, attachment_id: str,
                               token: str | None = None):
    """Download one attachment's bytes → (name, bytes). For reconciling a pulled statement."""
    import base64 as _b64
    token = token or ms_token()
    # No $select: contentBytes lives on the fileAttachment subtype, and selecting it on the base
    # attachment type 400s. The default response for a file attachment already includes it.
    r = requests.get(
        f"{GRAPH}/users/{mailbox}/messages/{message_id}/attachments/{attachment_id}",
        headers={"Authorization": f"Bearer {token}"}, timeout=60,
    )
    r.raise_for_status()
    a = r.json()
    data = a.get("contentBytes")
    if not data:   # not a file attachment (e.g. item/reference) — pull the raw bytes instead
        rv = requests.get(
            f"{GRAPH}/users/{mailbox}/messages/{message_id}/attachments/{attachment_id}/$value",
            headers={"Authorization": f"Bearer {token}"}, timeout=60)
        rv.raise_for_status()
        return a.get("name"), rv.content
    return a.get("name"), _b64.b64decode(data)


# ---------------------------------------------------------------------------
# Remittance advice PDF — a QuickBooks-style document to attach to the email
# sent to a supplier's accounts team, instead of a plain typed-up message.
# ---------------------------------------------------------------------------
REMIT_COMPANY = [
    "Trade Superstore Online",
    "Unit 8",
    "Derby  DE21 4ED GBR",
    "daniela@tradesuperstoreonline.co.uk",
    "www.tradesuperstoreonline.co.uk",
]


def _remit_ddmmyyyy(s):
    s = (s or "")[:10]
    try:
        y, m, d = s.split("-")
        return f"{d}/{m}/{y}"
    except (ValueError, AttributeError):
        return s or ""


def _remit_money(x):
    try:
        return f"{float(x):,.2f}"
    except (TypeError, ValueError):
        return ""


REMIT_ORANGE = (242, 106, 33)
REMIT_GRAPHITE = (33, 36, 43)


def build_remittance_pdf(supplier, ref, date_str, lines, total, memo="", company=None):
    """A branded (Trade Superstore Online) remittance-advice PDF as bytes: orange header band,
    Payment To / Date / Reference, a Bill Number/Bill Date/Due Date/Original/Balance/Payment
    table with zebra striping, then Memo, Total and a signature line. `lines` = [{bill_no,
    bill_date, due_date, original, balance, payment}]."""
    from fpdf import FPDF
    company = company or REMIT_COMPANY
    org, gra = REMIT_ORANGE, REMIT_GRAPHITE
    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.set_margins(15, 14, 15)
    pdf.add_page()
    # --- Brand header band ---
    pdf.set_fill_color(*org)
    pdf.rect(0, 0, 210, 26, style="F")
    pdf.set_text_color(255, 255, 255)
    pdf.set_xy(15, 6)
    pdf.set_font("Helvetica", "B", 23)
    pdf.cell(0, 11, "Trade Superstore Online", ln=1)
    pdf.set_xy(15, 17)
    pdf.set_font("Helvetica", "", 9)
    pdf.cell(0, 5, "Building & Trade Supplies", ln=1)
    # --- Address (left) + REMITTANCE ADVICE (right) ---
    pdf.set_text_color(*gra)
    pdf.set_xy(15, 32)
    top = pdf.get_y()
    pdf.set_font("Helvetica", "", 9)
    for line in company[1:]:            # skip the name (already in the band)
        pdf.set_x(15)
        pdf.cell(110, 5, line, ln=1)
    pdf.set_xy(120, top)
    pdf.set_text_color(*org)
    pdf.set_font("Helvetica", "B", 19)
    pdf.cell(75, 10, "REMITTANCE ADVICE", align="R", ln=1)
    pdf.set_text_color(*gra)
    pdf.set_y(max(pdf.get_y(), top + 20) + 3)
    # --- Payment To / Date / Reference ---
    pdf.set_x(15)
    pdf.set_font("Helvetica", "B", 9)
    pdf.set_text_color(120, 120, 120)
    pdf.cell(120, 5, "PAYMENT TO", ln=0)
    pdf.cell(0, 5, f"Date: {date_str}", align="R", ln=1)
    pdf.set_x(15)
    pdf.set_text_color(*gra)
    pdf.set_font("Helvetica", "B", 13)
    pdf.cell(120, 7, str(supplier or ""), ln=0)
    pdf.set_font("Helvetica", "", 10)
    pdf.cell(0, 7, f"Reference: {ref}", align="R", ln=1)
    pdf.ln(4)
    # --- Table ---
    cols = [("Bill Number", 32, "L"), ("Bill Date", 25, "L"), ("Due Date", 25, "L"),
            ("Original Amount", 35, "R"), ("Balance", 26, "R"), ("Payment", 27, "R")]
    pdf.set_x(15)
    pdf.set_font("Helvetica", "B", 9)
    pdf.set_fill_color(*gra)
    pdf.set_text_color(255, 255, 255)
    for name, w, align in cols:
        pdf.cell(w, 8, "  " + name if align == "L" else name + "  ", align=align, fill=True)
    pdf.ln()
    pdf.set_text_color(*gra)
    pdf.set_font("Helvetica", "", 9)
    for i, L in enumerate(lines):
        pdf.set_x(15)
        pdf.set_fill_color(245, 245, 245) if i % 2 else pdf.set_fill_color(255, 255, 255)
        vals = [str(L.get("bill_no") or ""), _remit_ddmmyyyy(L.get("bill_date")),
                _remit_ddmmyyyy(L.get("due_date")), _remit_money(L.get("original")),
                _remit_money(L.get("balance")), _remit_money(L.get("payment"))]
        for (name, w, align), v in zip(cols, vals):
            pdf.cell(w, 7, ("  " + v if align == "L" else v + "  "), align=align, fill=True)
        pdf.ln()
    pdf.set_draw_color(*org)
    pdf.set_line_width(0.5)
    pdf.line(15, pdf.get_y() + 1, 195, pdf.get_y() + 1)
    pdf.ln(6)
    # --- Memo + Total ---
    pdf.set_x(15)
    pdf.set_font("Helvetica", "", 10)
    pdf.cell(120, 7, f"Memo: {memo}", ln=0)
    pdf.set_font("Helvetica", "B", 14)
    pdf.set_text_color(*org)
    try:
        pdf.cell(0, 7, f"Total Paid: £{float(total):,.2f}", align="R", ln=1)
    except (TypeError, ValueError):
        pdf.cell(0, 7, f"Total Paid: {total}", align="R", ln=1)
    pdf.set_text_color(*gra)
    pdf.ln(14)
    pdf.set_x(15)
    pdf.set_font("Helvetica", "", 10)
    pdf.cell(0, 6, "Signature: ______________________________", ln=1)
    # --- Footer ---
    pdf.set_y(-18)
    pdf.set_draw_color(*org)
    pdf.set_line_width(0.4)
    pdf.line(15, pdf.get_y(), 195, pdf.get_y())
    pdf.ln(2)
    pdf.set_x(15)
    pdf.set_font("Helvetica", "", 8)
    pdf.set_text_color(120, 120, 120)
    pdf.cell(0, 5, "www.tradesuperstoreonline.co.uk   ·   accounts@tradesuperstoreonline.co.uk",
             align="C", ln=1)
    out = pdf.output()
    return bytes(out)


# ===========================================================================
# ORDER PROCESSING — read the "NEW ORDERS TO SEND OUT TO SUPPLIERS (NATASHA)"
# group on the Orders board (1786542990) and write processing decisions back to
# it (Monday stays the source of truth; TradeHub is the cockpit).
# ===========================================================================
ORDERS_NEW_GROUP = "new_group66719"      # "NEW ORDERS TO SEND OUT TO SUPPLIERS (NATASHA)"
WDL_GROUP = "new_group41404"             # "Windows, Doors & Lanterns (DANIELA)"


def move_order_to_group(item_id, group_id, token: str | None = None) -> bool:
    """Move an order item into another group on the ORDERS board (e.g. doors → Windows, Doors &
    Lanterns). Returns True on success."""
    token = token or get_token()
    q = "mutation($i:ID!,$g:String!){move_item_to_group(item_id:$i, group_id:$g){id}}"
    p = _monday_gql(q, {"i": str(item_id), "g": str(group_id)}, token)
    return bool(((p or {}).get("move_item_to_group") or {}).get("id"))
# Order-board column ids used by the processor.
OP_COLS = {
    "order_no": "text_mkv6z0nt", "customer": "text2", "address": "customer_address8",
    "phone": "text20", "cust_email": "text52", "items": "order_items0",
    "shopify_id": "text_mm04tmac", "supplier": "dropdown_mkyqdeqd", "branch": "text1",
    "branch_email": "email", "branch_phone": "phone", "cost_supplier": "numbers6",
    "sell": "numbers48", "stage": "color_mktyje8e", "po_file": "file_mm5cdddj",
}
OP_STAGE_COL = "color_mktyje8e"
OP_SUPPLIER_COL = "dropdown_mkyqdeqd"
OP_PO_COL = "file_mm5cdddj"
# Order Process Stage labels the processor can set (from the live board).
OP_STAGES = ["Needs Review", "Go To Portal", "Needs Quote", "SEND PO", "SEND QUOTE",
             "PO SENT", "QUOTE REQUESTED", "Processed", "On Hold", "Reviewed",
             "Cancelled with Supplier", "STOP"]


def fetch_new_orders(limit: int = 2000, token: str | None = None) -> list:
    """Orders in the NATASHA new-orders group with everything the processor needs:
    [{item_id, name, order_no, customer, address, phone, cust_email, items, shopify_id,
      supplier, branch, branch_email, cost_supplier, sell, stage, po_assets:[{id,name,url,size}]}].
    Reads straight from Monday (paginated — pulls the WHOLE group, not just the first 60)."""
    token = token or get_token()
    ids = ",".join(f'"{c}"' for c in OP_COLS.values())
    fields = ("id name assets{id name url public_url file_size} "
              "column_values(ids:[%s]){id text}" % ids)
    first_q = ("query($b:[ID!],$g:[String!],$lim:Int!){boards(ids:$b){groups(ids:$g){"
               "items_page(limit:$lim){cursor items{%s}}}}}" % fields)
    next_q = ("query($c:String!,$lim:Int!){next_items_page(cursor:$c,limit:$lim){cursor items{%s}}}"
              % fields)
    page_size = min(int(limit), 500)          # Monday caps a page at 500 — follow the cursor for more
    data = _monday_gql(first_q, {"b": [str(ORDERS_BOARD_ID)], "g": [ORDERS_NEW_GROUP],
                                 "lim": page_size}, token)
    groups = (((data.get("boards") or [{}])[0]).get("groups") or [])
    page = ((groups[0].get("items_page") if groups else {}) or {})
    items = list(page.get("items") or [])
    cursor, pages = page.get("cursor"), 1
    while cursor and len(items) < limit and pages < 20:      # page through the rest of the group
        nd = _monday_gql(next_q, {"c": cursor, "lim": page_size}, token)
        npage = (nd.get("next_items_page") or {})
        items.extend(npage.get("items") or [])
        cursor = npage.get("cursor")
        pages += 1
    items = items[:limit]
    inv = {v: k for k, v in OP_COLS.items()}
    out = []
    for it in items:
        row = {"item_id": it["id"], "name": it.get("name") or "",
               "po_assets": [{"id": a.get("id"), "name": a.get("name"), "url": a.get("url"),
                              "public_url": a.get("public_url"),
                              "size": a.get("file_size")} for a in (it.get("assets") or [])]}
        for cv in (it.get("column_values") or []):
            key = inv.get(cv.get("id"))
            if key:
                row[key] = (cv.get("text") or "")
        out.append(row)
    return out


def op_set_status(item_id, label: str, column_id: str = OP_STAGE_COL, token: str | None = None):
    """Set a status column (default Order Process Stage) by label — or CLEAR it if label is empty.
    Writes to Monday."""
    import json as _json
    token = token or get_token()
    val = {"label": label} if (label or "").strip() else {}      # {} clears the status
    q = ("mutation($b:ID!,$i:ID!,$c:String!,$v:JSON!){change_column_value(board_id:$b,item_id:$i,"
         "column_id:$c,value:$v){id}}")
    r = requests.post(MONDAY_API, json={"query": q, "variables": {
        "b": str(ORDERS_BOARD_ID), "i": str(item_id), "c": column_id, "v": _json.dumps(val)}},
        headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
    r.raise_for_status()
    p = r.json()
    if "errors" in p:
        raise RuntimeError(f"Monday rejected status write: {p['errors']}")
    return True


def op_set_supplier(item_id, label: str, token: str | None = None):
    """Set the Supplier dropdown to a label — or CLEAR it if label is empty. Writes to Monday."""
    import json as _json
    token = token or get_token()
    val = {"labels": [label]} if (label or "").strip() else {"labels": []}   # empty list clears
    # create_labels_if_missing → a brand-new supplier (e.g. National Plastics) auto-creates its
    # Monday dropdown label the first time it's written, so adding a supplier only needs the code.
    q = ("mutation($b:ID!,$i:ID!,$c:String!,$v:JSON!){change_column_value(board_id:$b,item_id:$i,"
         "column_id:$c,value:$v,create_labels_if_missing:true){id}}")
    r = requests.post(MONDAY_API, json={"query": q, "variables": {
        "b": str(ORDERS_BOARD_ID), "i": str(item_id), "c": OP_SUPPLIER_COL,
        "v": _json.dumps(val)}},
        headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
    r.raise_for_status()
    p = r.json()
    if "errors" in p:
        raise RuntimeError(f"Monday rejected supplier write: {p['errors']}")
    return True


def op_board_supplier_labels(token: str | None = None) -> list:
    """The live Supplier dropdown labels on the Orders board (so the UI only offers labels that
    actually exist — writing a non-existent label would fail)."""
    token = token or get_token()
    q = ('query($b:[ID!]){boards(ids:$b){columns(ids:["%s"]){settings_str}}}' % OP_SUPPLIER_COL)
    data = _monday_gql(q, {"b": [str(ORDERS_BOARD_ID)]}, token)
    import json as _json
    cols = (((data.get("boards") or [{}])[0]).get("columns") or [])
    if not cols:
        return []
    settings = _json.loads(cols[0].get("settings_str") or "{}")
    return [l.get("label") for l in (settings.get("labels") or []) if l.get("label")]


def op_upload_po(item_id, file_bytes: bytes, filename: str, replace: bool = True,
                 token: str | None = None) -> dict:
    """Attach (or replace) a PO / packing-slip PDF on the order's PO file column, then VERIFY it
    by reading the assets back and confirming the exact byte size — never trust the write response
    (the hard-won lesson from the old process: 'Accepted' / 200 OK is NOT proof a file landed).
    Returns {ok, asset_id, name, size, want}. Raises on API failure."""
    import json as _json
    token = token or get_token()
    want = len(file_bytes)
    if replace:                                   # clear old POs first so they don't stack
        cq = ("mutation($b:ID!,$i:ID!,$c:String!,$v:JSON!){change_column_value(board_id:$b,"
              "item_id:$i,column_id:$c,value:$v){id}}")
        requests.post(MONDAY_API, json={"query": cq, "variables": {
            "b": str(ORDERS_BOARD_ID), "i": str(item_id), "c": OP_PO_COL,
            "v": _json.dumps({"clear_all": True})}},
            headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
    q = ('mutation ($file: File!){add_file_to_column(item_id:%s,column_id:"%s",file:$file)'
         '{id}}' % (int(item_id), OP_PO_COL))
    r = requests.post("https://api.monday.com/v2/file", headers={"Authorization": token},
                      data={"query": q, "map": '{"file":"variables.file"}'},
                      files={"file": (filename, file_bytes, "application/pdf")}, timeout=180)
    r.raise_for_status()
    if "errors" in r.json():
        raise RuntimeError(f"Monday rejected PO upload: {r.json()['errors']}")
    # Independent read-back verification.
    d = _monday_gql("query($i:[ID!]){items(ids:$i){assets{id name file_size}}}",
                    {"i": [str(item_id)]}, token)
    assets = (((d.get("items") or [{}])[0]).get("assets") or [])
    for a in assets:
        try:
            sz = int(a.get("file_size") or 0)
        except (TypeError, ValueError):
            sz = 0
        if a.get("name") == filename and abs(sz - want) <= 2:
            return {"ok": True, "asset_id": a.get("id"), "name": a.get("name"),
                    "size": sz, "want": want, "n_assets": len(assets)}
    return {"ok": False, "asset_id": None, "name": filename, "size": None, "want": want,
            "n_assets": len(assets)}


ORDERS_JOB_COL = "file_mkv1qa2c"       # the "Job" file column on the Orders board — where a validated
                                       # supplier ORDER CONFIRMATION / acknowledgement PDF is attached.


def add_pdf_to_item_file(item_id, file_bytes: bytes, filename: str, column_id: str = ORDERS_JOB_COL,
                         skip_if_named: bool = True, token: str | None = None) -> dict:
    """Attach a PDF to a main Orders-item file column (default the 'Job' column), with read-back byte
    verification (never trust the write response). When `skip_if_named`, a file already on the column
    with the SAME name + matching size is left as-is (so re-running the dry-run can't stack duplicate
    confirmations). Returns {ok, skipped, asset_id, name, size, want, n_assets}. Raises on API failure."""
    token = token or get_token()
    want = len(file_bytes)
    # Idempotency: look for an existing asset with this name already on the item.
    d0 = _monday_gql("query($i:[ID!]){items(ids:$i){assets{id name file_size}}}",
                     {"i": [str(item_id)]}, token)
    existing = (((d0.get("items") or [{}])[0]).get("assets") or [])
    if skip_if_named:
        for a in existing:
            try:
                sz = int(a.get("file_size") or 0)
            except (TypeError, ValueError):
                sz = 0
            if a.get("name") == filename and abs(sz - want) <= 2:
                return {"ok": True, "skipped": True, "asset_id": a.get("id"), "name": filename,
                        "size": sz, "want": want, "n_assets": len(existing)}
    q = ('mutation ($file: File!){add_file_to_column(item_id:%s,column_id:"%s",file:$file){id}}'
         % (int(item_id), column_id))
    r = requests.post("https://api.monday.com/v2/file", headers={"Authorization": token},
                      data={"query": q, "map": '{"file":"variables.file"}'},
                      files={"file": (filename, file_bytes, "application/pdf")}, timeout=180)
    r.raise_for_status()
    if "errors" in r.json():
        raise RuntimeError(f"Monday rejected file upload: {r.json()['errors']}")
    d = _monday_gql("query($i:[ID!]){items(ids:$i){assets{id name file_size}}}",
                    {"i": [str(item_id)]}, token)
    assets = (((d.get("items") or [{}])[0]).get("assets") or [])
    for a in assets:
        try:
            sz = int(a.get("file_size") or 0)
        except (TypeError, ValueError):
            sz = 0
        if a.get("name") == filename and abs(sz - want) <= 2:
            return {"ok": True, "skipped": False, "asset_id": a.get("id"), "name": filename,
                    "size": sz, "want": want, "n_assets": len(assets)}
    return {"ok": False, "skipped": False, "asset_id": None, "name": filename, "size": None,
            "want": want, "n_assets": len(assets)}


def op_set_branch(item_id, branch=None, email=None, phone=None, token: str | None = None):
    """Set the routed branch (text1), branch email and/or branch phone on an order. Pass any of
    them as "" to CLEAR that field (portal suppliers keep them empty); pass None to leave it
    untouched. Writes to Monday."""
    import json as _json
    token = token or get_token()
    hdr = {"Authorization": token, "API-Version": "2024-10"}
    if branch is not None:
        q = ("mutation($b:ID!,$i:ID!,$c:String!,$v:String!){change_simple_column_value("
             "board_id:$b,item_id:$i,column_id:$c,value:$v){id}}")
        r = requests.post(MONDAY_API, json={"query": q, "variables": {
            "b": str(ORDERS_BOARD_ID), "i": str(item_id), "c": OP_COLS["branch"],
            "v": str(branch)}}, headers=hdr, timeout=30)
        r.raise_for_status()
    if email is not None:
        val = {} if not email else {"email": email, "text": email}
        q = ("mutation($b:ID!,$i:ID!,$c:String!,$v:JSON!){change_column_value("
             "board_id:$b,item_id:$i,column_id:$c,value:$v){id}}")
        r = requests.post(MONDAY_API, json={"query": q, "variables": {
            "b": str(ORDERS_BOARD_ID), "i": str(item_id), "c": OP_COLS["branch_email"],
            "v": _json.dumps(val)}}, headers=hdr, timeout=30)
        r.raise_for_status()
    if phone is not None:
        import re as _re
        # Monday's phone column needs DIGITS ONLY — a formatted "0333 032 3229" is rejected.
        _digits = _re.sub(r"\D", "", str(phone))
        val = {} if not _digits else {"phone": _digits, "countryShortName": "GB"}
        q = ("mutation($b:ID!,$i:ID!,$c:String!,$v:JSON!){change_column_value("
             "board_id:$b,item_id:$i,column_id:$c,value:$v){id}}")
        r = requests.post(MONDAY_API, json={"query": q, "variables": {
            "b": str(ORDERS_BOARD_ID), "i": str(item_id), "c": OP_COLS["branch_phone"],
            "v": _json.dumps(val)}}, headers=hdr, timeout=30)
        r.raise_for_status()
    return True


def op_get_branch_email(item_id, token: str | None = None) -> str | None:
    """Read the Branch email currently on an order (the address Monday's SEND PO automation emails
    the PO to). Returns the email string, or None if the column is empty. Used to make sure a PO is
    never auto-advanced to SEND PO with nowhere to send it."""
    import json as _json
    token = token or get_token()
    q = ("query($i:[ID!]){items(ids:$i){column_values(ids:[\"" + OP_COLS["branch_email"]
         + "\"]){ text value }}}")
    r = requests.post(MONDAY_API, json={"query": q, "variables": {"i": [str(item_id)]}},
                      headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
    r.raise_for_status()
    items = (r.json().get("data") or {}).get("items") or []
    if not items:
        return None
    cv = (items[0].get("column_values") or [{}])[0]
    email = (cv.get("text") or "").strip()
    if not email and cv.get("value"):
        try:
            email = (_json.loads(cv["value"]) or {}).get("email") or ""
        except Exception:  # noqa: BLE001
            email = ""
    return email.strip() or None


def op_duplicate_item(item_id, token: str | None = None):
    """Duplicate an order item on the Orders board (for splitting an order across suppliers).
    Returns the new item's id. Monday's create_item is blocked, so we duplicate + edit."""
    token = token or get_token()
    q = ("mutation($b:ID!,$i:ID!){duplicate_item(board_id:$b,item_id:$i,with_updates:false)"
         "{id}}")
    r = requests.post(MONDAY_API, json={"query": q, "variables": {
        "b": str(ORDERS_BOARD_ID), "i": str(item_id)}},
        headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
    r.raise_for_status()
    p = r.json()
    if "errors" in p:
        raise RuntimeError(f"Monday rejected duplicate: {p['errors']}")
    return ((p.get("data") or {}).get("duplicate_item") or {}).get("id")


# --- Restoring archived orders (Archive 2026 → main Orders board) ------------------------------
ARCHIVE_2026_BOARD_ID = 18420888867          # "Archive 2026" board
ARCHIVE_ORDER_NO_COL = "text_mm51rs8h"       # its "Order no." column
ARCHIVE_SUPPLIER_COL = "dropdown_mm519agg"   # its "Supplier" column
ORDERS_DELIVERED_GROUP = "group_mkv7mvgm"    # main Orders board → "Delivered Orders (MALYEKA)" group

# Column TYPES that carry a literal value we can safely map straight across boards. Status/dropdown
# map by label INDEX (which differs between boards) so we DON'T map them — a mis-mapped status could
# even read as 'SEND PO'. Supplier is re-set separately by label after the move.
_MOVE_SAFE_TYPES = {"text", "long_text", "numbers", "numeric", "date", "email", "phone",
                    "link", "hour", "people", "week", "world_clock", "location"}


def find_archive_order_items(order_no: str, token: str | None = None) -> list:
    """Find item(s) on the Archive 2026 board by order number (its Order no. column, else an exact
    item-name match), each with its supplier label. Returns [{id, name, order_no, supplier}]."""
    num = (order_no or "").strip()
    if not num:
        return []
    q = ("query($b:ID!,$col:String!,$val:String!){items_page_by_column_values(board_id:$b,limit:10,"
         "columns:[{column_id:$col,column_values:[$val]}]){items{id name column_values(ids:[\""
         + ARCHIVE_ORDER_NO_COL + "\",\"" + ARCHIVE_SUPPLIER_COL + "\"]){id text}}}}")
    try:
        data = _monday_gql(q, {"b": str(ARCHIVE_2026_BOARD_ID), "col": ARCHIVE_ORDER_NO_COL,
                               "val": num}, token)
        items = ((data.get("items_page_by_column_values") or {}).get("items") or [])
    except Exception:  # noqa: BLE001
        items = []
    if not items:                      # fallback: the order number is often the item NAME
        q2 = ('query($b:ID!,$v:String!){boards(ids:[$b]){items_page(limit:10,query_params:{rules:['
              '{column_id:"name",compare_value:[$v],operator:contains_text}]}){items{id name '
              'column_values(ids:["' + ARCHIVE_ORDER_NO_COL + '","' + ARCHIVE_SUPPLIER_COL
              + '"]){id text}}}}}')
        try:
            data2 = _monday_gql(q2, {"b": str(ARCHIVE_2026_BOARD_ID), "v": num}, token)
            items = [it for it in ((((data2.get("boards") or [{}])[0]).get("items_page") or {})
                                   .get("items") or []) if (it.get("name") or "").strip() == num]
        except Exception:  # noqa: BLE001
            items = []
    out = []
    for it in items:
        cv = {c["id"]: (c.get("text") or "") for c in (it.get("column_values") or [])}
        out.append({"id": it["id"], "name": it.get("name"),
                    "order_no": (cv.get(ARCHIVE_ORDER_NO_COL) or "").strip(),
                    "supplier": (cv.get(ARCHIVE_SUPPLIER_COL) or "").strip()})
    return out


def _board_columns(board_id, token: str | None = None) -> list:
    data = _monday_gql("query($b:[ID!]){boards(ids:$b){columns{id title type}}}",
                       {"b": [str(board_id)]}, token)
    return (((data.get("boards") or [{}])[0]).get("columns") or [])


def archive_to_orders_column_map(token: str | None = None) -> list:
    """[{source, target}] mapping Archive-2026 columns to the matching main-Orders columns by
    title+type, for the SAFE literal types only (see _MOVE_SAFE_TYPES) — so a cross-board move keeps
    order no., customer details, dates, £/INV columns and branch email, and never mis-maps a
    status/dropdown by index."""
    import re as _re
    src = _board_columns(ARCHIVE_2026_BOARD_ID, token)
    dst = _board_columns(ORDERS_BOARD_ID, token)

    def _k(c):
        return (_re.sub(r"[^a-z0-9]", "", (c.get("title") or "").lower()), c.get("type"))

    dst_by = {}
    for c in dst:
        dst_by.setdefault(_k(c), c["id"])
    out = []
    for c in src:
        if c.get("type") not in _MOVE_SAFE_TYPES:
            continue
        t = dst_by.get(_k(c))
        if t:
            out.append({"source": c["id"], "target": t})
    return out


def move_item_to_board(item_id, dest_board_id, dest_group_id, columns_mapping=None,
                       token: str | None = None):
    """Move an item to another board + group, carrying the mapped columns' values. Returns the item
    id. `columns_mapping` is [{source, target}] of column ids (unmapped columns are NOT carried)."""
    token = token or get_token()
    q = ("mutation($b:ID!,$g:String!,$i:ID!,$cm:[ColumnMappingInput!]){move_item_to_board("
         "board_id:$b,group_id:$g,item_id:$i,columns_mapping:$cm){id}}")
    r = requests.post(MONDAY_API, json={"query": q, "variables": {
        "b": str(dest_board_id), "g": str(dest_group_id), "i": str(item_id),
        "cm": columns_mapping or []}},
        headers={"Authorization": token, "API-Version": "2024-10"}, timeout=45)
    r.raise_for_status()
    p = r.json()
    if "errors" in p:
        raise RuntimeError(f"Monday move failed: {p['errors']}")
    return ((p.get("data") or {}).get("move_item_to_board") or {}).get("id")


def op_archive_item(item_id, token: str | None = None):
    """Archive an order item (used when merging split parts — the absorbed part is archived, not
    hard-deleted, so it's recoverable from Monday's archive). Returns the archived item id."""
    token = token or get_token()
    q = "mutation($i:ID!){archive_item(item_id:$i){id}}"
    r = requests.post(MONDAY_API, json={"query": q, "variables": {"i": str(item_id)}},
                      headers={"Authorization": token, "API-Version": "2024-10"}, timeout=30)
    r.raise_for_status()
    p = r.json()
    if "errors" in p:
        raise RuntimeError(f"Monday rejected archive: {p['errors']}")
    return ((p.get("data") or {}).get("archive_item") or {}).get("id")


def _shopify_admin_gql(query, variables, token=None):
    """POST a GraphQL query/mutation to the Shopify Admin API. Raises on transport/GraphQL error."""
    store = get_secret("SHOPIFY_STORE")
    token = token or shopify_products_token()
    r = requests.post(f"https://{store}/admin/api/2024-10/graphql.json",
                      json={"query": query, "variables": variables},
                      headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
                      timeout=30)
    r.raise_for_status()
    p = r.json()
    if p.get("errors"):
        raise RuntimeError(str(p["errors"])[:200])
    return p.get("data") or {}


def split_fulfillment_by_supplier(order_id, key_to_supplier, token=None):
    """Group an order's OPEN fulfilment order line items BY SUPPLIER onto their own fulfilment
    orders (all UPB together, all GAP together, etc.). Lines with no supplier in the map (samples /
    in-house) are LEFT ALONE. `key_to_supplier` maps 'sku:<norm>' and 'ttl:<norm>' → supplier.
    Returns a list of action strings. Only separates PENDING fulfilment orders — never fulfils or
    ships. Needs a Shopify token with write-fulfilment scope (surfaces the error if not)."""
    import re as _re
    token = token or shopify_products_token()

    def nk(s):
        return _re.sub(r"[^a-z0-9]", "", (s or "").lower())

    gid = f"gid://shopify/Order/{str(order_id).strip()}"
    q = ("query($id:ID!){order(id:$id){fulfillmentOrders(first:10){nodes{id status "
         "lineItems(first:50){nodes{id remainingQuantity lineItem{sku title}}}}}}}")
    data = _shopify_admin_gql(q, {"id": gid}, token)
    fos = (((data.get("order") or {}).get("fulfillmentOrders") or {}).get("nodes") or [])
    split_mut = ("mutation($s:[FulfillmentOrderSplitInput!]!){fulfillmentOrderSplit("
                 "fulfillmentOrderSplits:$s){userErrors{message} "
                 "fulfillmentOrderSplits{remainingFulfillmentOrder{id}}}}")
    actions = []
    for fo in fos:
        if fo.get("status") != "OPEN":
            continue
        nodes = [li for li in ((fo.get("lineItems") or {}).get("nodes") or [])
                 if (li.get("remainingQuantity") or 0) > 0]
        groups = {}
        for li in nodes:
            item = li.get("lineItem") or {}
            sup = (key_to_supplier.get("sku:" + nk(item.get("sku")))
                   or key_to_supplier.get("ttl:" + nk(item.get("title"))))
            if not sup:
                continue                                  # sample / in-house — leave it
            groups.setdefault(sup, []).append({"id": li["id"], "quantity": li["remainingQuantity"]})
        if not groups:
            continue
        supplier_lines = sum(len(v) for v in groups.values())
        has_leftover = len(nodes) > supplier_lines        # non-supplier (sample) lines remain
        sup_list = list(groups.items())
        peel = sup_list if has_leftover else sup_list[:-1]  # keep one group on the original FO
        for sup, items in peel:
            d = _shopify_admin_gql(split_mut, {"s": [{"fulfillmentOrderId": fo["id"],
                                                      "fulfillmentOrderLineItems": items}]}, token)
            errs = ((d.get("fulfillmentOrderSplit") or {}).get("userErrors")) or []
            actions.append(f"{sup}: split failed ({errs[0].get('message', '?')[:40]})" if errs
                           else f"{sup}: own fulfilment ✓")
        if not has_leftover and sup_list:
            actions.append(f"{sup_list[-1][0]}: stays on original ✓")
    return actions


def _resolve_order_gid(order_ref, token=None):
    """Shopify order GID from either a numeric order id, a full gid, or an order NAME/number
    (e.g. '30479' / '#30479'). None if it can't be found. Reads orders (needs read_orders)."""
    ref = str(order_ref or "").strip()
    if not ref:
        return None
    if ref.startswith("gid://"):
        return ref
    digits = re.sub(r"\D", "", ref)
    if digits and len(digits) >= 10:               # a real Shopify order id (orders are ~13 digits)
        return f"gid://shopify/Order/{digits}"
    # Otherwise it's the human order number → look it up by name (with and without '#').
    name = ref if ref.startswith("#") else f"#{digits or ref}"
    q = ('query($q:String!){orders(first:5,query:$q){edges{node{id name}}}}')
    try:
        data = _shopify_admin_gql(q, {"q": f"name:{name}"}, token)
    except Exception:  # noqa: BLE001
        return None
    edges = ((data.get("orders") or {}).get("edges") or [])
    for e in edges:                                 # exact name match first
        n = e.get("node") or {}
        if (n.get("name") or "").lstrip("#") == name.lstrip("#"):
            return n.get("id")
    return edges[0]["node"]["id"] if edges else None


def fulfill_order_for_supplier(order_ref, supplier=None, skus=None, notify=False, token=None):
    """Mark a Shopify order FULFILLED — used when an invoice is approved (Daniela 2026-09-06).
    Default = fulfil the WHOLE order (every open fulfilment-order line still to ship): Daniela would
    rather over-fulfil than miss lines when a supplier's invoice SKUs don't line up (2026-09-06).
    If `skus` ARE passed it fulfils only the matching lines (partial) — kept for callers that want
    it, but the invoice approval passes none. Quiet by default (no customer email). Returns
    {ok, fulfilled, note}; never raises for a business reason — a problem comes back in `note`.
    Needs write_merchant_managed_fulfillment_orders."""
    def nk(s):
        return re.sub(r"[^a-z0-9]", "", (s or "").lower())

    def keys(s):                                     # tolerant sku forms (bare + TSO-prefixed)
        k = nk(s)
        out = {k}
        if k.startswith("tso"):
            out.add(k[3:])
        else:
            out.add("tso" + k)
        return {x for x in out if x}

    try:
        token = token or shopify_products_token()
        gid = _resolve_order_gid(order_ref, token)
        if not gid:
            return {"ok": False, "fulfilled": 0, "note": f"couldn't find order {order_ref} on Shopify"}
        q = ("query($id:ID!){order(id:$id){fulfillmentOrders(first:25){nodes{id status "
             "lineItems(first:100){nodes{id remainingQuantity lineItem{sku}}}}}}}")
        data = _shopify_admin_gql(q, {"id": gid}, token)
        fos = (((data.get("order") or {}).get("fulfillmentOrders") or {}).get("nodes") or [])
        open_fos = [f for f in fos if (f.get("status") or "").upper() in ("OPEN", "IN_PROGRESS")]
        if not open_fos:
            return {"ok": True, "fulfilled": 0, "note": "already fulfilled / nothing open"}

        want = set()
        for s in (skus or []):
            want |= keys(s)

        entries = []
        for fo in open_fos:
            lines = [li for li in ((fo.get("lineItems") or {}).get("nodes") or [])
                     if (li.get("remainingQuantity") or 0) > 0]
            if want:
                sel = [li for li in lines
                       if keys(((li.get("lineItem") or {}).get("sku"))) & want]
            else:
                sel = lines                          # no skus given → fulfil the WHOLE order
            if sel:
                entries.append({"fulfillmentOrderId": fo["id"],
                                "fulfillmentOrderLineItems": [
                                    {"id": li["id"], "quantity": li["remainingQuantity"]}
                                    for li in sel]})
        if not entries:
            return {"ok": False, "fulfilled": 0,
                    "note": f"couldn't match {supplier}'s lines to an open fulfilment on {order_ref}"}

        mut = ("mutation($f:FulfillmentV2Input!){fulfillmentCreateV2(fulfillment:$f){"
               "fulfillment{id status} userErrors{field message}}}")
        res = _shopify_admin_gql(mut, {"f": {"lineItemsByFulfillmentOrder": entries,
                                             "notifyCustomer": bool(notify)}}, token)
        payload = res.get("fulfillmentCreateV2") or {}
        errs = payload.get("userErrors") or []
        if errs:
            return {"ok": False, "fulfilled": 0, "note": errs[0].get("message", "?")[:120]}
        n = sum(len(e["fulfillmentOrderLineItems"]) for e in entries)
        return {"ok": True, "fulfilled": n, "note": ""}
    except Exception as e:  # noqa: BLE001 — fulfilment is best-effort; never break invoice approval
        return {"ok": False, "fulfilled": 0, "note": str(e)[:120]}


def fulfill_with_tracking(order_ref, tracking_url, company="Other", notify=True, token=None):
    """Fulfil the WHOLE Shopify order and attach a courier tracking link — for National Skirting /
    Stream orders where the 'tracking number' IS the go2stream live link (Daniela 2026-11-12). Sets
    trackingInfo {company, number=link, url=link} so the customer's fulfilment email carries a clickable
    'track' link, and notifies the customer by default. Idempotent: if nothing is open it returns
    fulfilled 0 with a note (already fulfilled). Returns {ok, fulfilled, note}; never raises for a
    business reason. Needs write_merchant_managed_fulfillment_orders."""
    try:
        token = token or shopify_products_token()
        gid = _resolve_order_gid(order_ref, token)
        if not gid:
            return {"ok": False, "fulfilled": 0, "note": f"couldn't find order {order_ref} on Shopify"}
        q = ("query($id:ID!){order(id:$id){fulfillmentOrders(first:25){nodes{id status "
             "lineItems(first:100){nodes{id remainingQuantity}}}}}}")
        data = _shopify_admin_gql(q, {"id": gid}, token)
        fos = (((data.get("order") or {}).get("fulfillmentOrders") or {}).get("nodes") or [])
        open_fos = [f for f in fos if (f.get("status") or "").upper() in ("OPEN", "IN_PROGRESS")]
        if not open_fos:
            return {"ok": True, "fulfilled": 0, "note": "already fulfilled / nothing open"}
        entries = []
        for fo in open_fos:
            sel = [li for li in ((fo.get("lineItems") or {}).get("nodes") or [])
                   if (li.get("remainingQuantity") or 0) > 0]
            if sel:
                entries.append({"fulfillmentOrderId": fo["id"],
                                "fulfillmentOrderLineItems": [
                                    {"id": li["id"], "quantity": li["remainingQuantity"]} for li in sel]})
        if not entries:
            return {"ok": True, "fulfilled": 0, "note": "nothing open to fulfil"}
        tinfo = {"number": tracking_url, "url": tracking_url}
        if company:
            tinfo["company"] = company
        mut = ("mutation($f:FulfillmentV2Input!){fulfillmentCreateV2(fulfillment:$f){"
               "fulfillment{id status} userErrors{field message}}}")
        res = _shopify_admin_gql(mut, {"f": {"lineItemsByFulfillmentOrder": entries,
                                             "trackingInfo": tinfo,
                                             "notifyCustomer": bool(notify)}}, token)
        payload = res.get("fulfillmentCreateV2") or {}
        errs = payload.get("userErrors") or []
        if errs:
            return {"ok": False, "fulfilled": 0, "note": errs[0].get("message", "?")[:140]}
        n = sum(len(e["fulfillmentOrderLineItems"]) for e in entries)
        return {"ok": True, "fulfilled": n, "note": ""}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "fulfilled": 0, "note": str(e)[:140]}


SUGGESTIONS_BOARD = "TradeHub Suggestions"   # dedicated board — one row per note


def op_save_suggestion(who: str, msg: str, token: str | None = None) -> bool:
    """Save a team note / suggestion as a VISIBLE ROW on its own 'TradeHub Suggestions' board
    (named '[who] message'), so Daniela can scan them on a dedicated board — not buried in an
    item's Updates conversation. Full text also goes in the row's update in case the name is
    truncated. Returns True (raises if Monday rejects the create)."""
    token = token or get_token()
    board_id = monday_find_or_create_board(SUGGESTIONS_BOARD, token)
    who = (who or "team").strip()
    msg = msg.strip()
    item_id = monday_create_item(board_id, f"[{who}] {msg}"[:250], token)
    try:
        monday_post_update(item_id, f"[{who}] {msg}", token)   # full text (name may be truncated)
    except Exception:  # noqa: BLE001
        pass
    return bool(item_id)


def op_load_suggestions(limit: int = 8, token: str | None = None) -> list:
    """Recent saved notes → [{body, created_at}], newest first. Reads the 💡-prefixed rows on the
    TradeHub Config board."""
    token = token or get_token()
    board_id = monday_find_or_create_board(SUGGESTIONS_BOARD, token)
    data = _monday_gql("query($b:[ID!]){boards(ids:$b){items_page(limit:100)"
                       "{items{name created_at}}}}", {"b": [str(board_id)]}, token)
    items = (((data.get("boards") or [{}])[0].get("items_page") or {}).get("items") or [])
    items.sort(key=lambda i: i.get("created_at") or "", reverse=True)
    return [{"body": i.get("name") or "", "created_at": i.get("created_at") or ""}
            for i in items[:int(limit)]]
