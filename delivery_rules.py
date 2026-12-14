"""Shared supplier delivery-charge rules (ex-VAT), used by BOTH the invoice checker and Order
Processing so a PO's delivery line and the invoice check agree. Mirrors the logic in app.py.

expected_delivery(supplier, goods, ship, lines) → the MAX legitimate ex-VAT delivery £, or None
if it can't be priced (unknown supplier / postcode not covered). ship = {postcode, country};
lines = [{sku, description, qty}].
"""
import json
import re
from functools import lru_cache
from pathlib import Path

BASE = Path(__file__).resolve().parent


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _is_delivery(text):
    t = (text or "").lower()
    return any(w in t for w in ("deliver", "carriage", "carrier", "courier", "freight",
                                "shipping", "postage", "haulage", "transport",
                                "minimum order", "min order", "small order"))


def _is_surcharge(text):
    t = (text or "").lower()
    return "surcharge" in t or "uplift" in t


def _product_lines(lines):
    out = []
    for l in (lines or []):
        s, d = l.get("sku") or "", l.get("description") or ""
        if _is_delivery(s) or _is_delivery(d) or _is_surcharge(s) or _is_surcharge(d):
            continue
        out.append(l)
    return out


# --- Flat / free-over suppliers (confident) -------------------------------------------------
FLAT = {
    # UPB: £15 + VAT when the order is under £100 ex-VAT, free at/above £100 (Daniela 2026-10-05;
    # matches the invoice-check rate). Was £12.50.
    "upb": (15.00, 100), "nbp": (17.00, 250), "eurocell": (12.50, 100),
    "travisperkins": (24.99, 100), "gap": (20.83, 150), "pjh": (37.50, 1000),
    "molan": (23.74, None), "decor8": (5.99, 50),
    "chasehardware": (10.00, None), "bricklink": (16.99, 100),
    "markovitz": (35.00, 350),          # £35 under £350 net, free over
    "edmundson": (10.00, None),         # £10 + VAT per delivery, to us AND to customer (Daniela 2026-11-10)
    "storm": (22.00, None),             # £22 + VAT per delivery (Daniela 2026-12-14; was £21)
    "huwsgray": (25.00, 150),           # £25 for orders under £150, free over (Daniela 2026-11-24)
    "wallsandfloors": (40.00, 399),     # £40 + VAT under £399 ex-VAT, carriage-included over (Daniela 2026-11-25)
}


# --- Carron (zone by delivery postcode) -----------------------------------------------------
# THE single source for Carron carriage (invoice_core + app.py delegate here). 'name'/'small' are
# carried for the zone label; carron_expected itself only uses 'large'.
CARRON_FREE_OVER = 250.0
CARRON_ZONES = {
    1: {"name": "UK Mainland", "large": 25.0, "small": 10.0},
    2: {"name": "Scotland", "large": 50.0, "small": 20.0},
    3: {"name": "Scottish Highlands", "large": 85.0, "small": 25.0},
    4: {"name": "Northern Ireland", "large": 65.0, "small": 25.0},
    5: {"name": "Republic of Ireland", "large": None, "small": None},
    6: {"name": "Isles", "large": 105.0, "small": 25.0},
}
CARRON_AREA_ZONE = {"AB": 2, "DD": 2, "DG": 2, "EH": 2, "FK": 2, "G": 2, "KA": 2, "KY": 2,
                    "ML": 2, "PA": 2, "TD": 2, "IV": 3, "KW": 3, "PH": 3, "BT": 4,
                    "HS": 6, "ZE": 6, "IM": 6}


def carron_zone(ship):
    if not ship:
        return 1
    country = (ship.get("country") or "").strip().upper()
    if country in ("IE", "IRL", "IRELAND", "REPUBLIC OF IRELAND", "EIRE"):
        return 5
    pc = re.sub(r"[^A-Z0-9]", "", (ship.get("postcode") or "").upper())
    area = (re.match(r"[A-Z]+", pc) or [""])[0] if pc else ""
    return CARRON_AREA_ZONE.get(area, 1)


_carron_zone = carron_zone          # back-compat alias (was the private name)


def carron_zone_label(ship):
    z = carron_zone(ship)
    pc = (ship or {}).get("postcode") or "no postcode"
    return f"Carron Zone {z} — {CARRON_ZONES[z]['name']}, {pc}"


def carron_expected(goods, ship):
    z = carron_zone(ship)
    if z == 1 and goods is not None and goods >= CARRON_FREE_OVER:
        return 0.0
    return CARRON_ZONES[z]["large"]


# --- C TIE (UK £7 <£100 free-over; NI £13 <£250 free-over) -----------------------------------
def ctie_expected(goods, ship):
    pc = re.sub(r"[^A-Z0-9]", "", ((ship or {}).get("postcode") or "").upper())
    area = (re.match(r"[A-Z]+", pc) or [""])[0] if pc else ""
    country = ((ship or {}).get("country") or "").strip().upper()
    is_ni = area == "BT" or country in ("GB-NIR", "NORTHERN IRELAND")
    rule = (13.0, 250.0) if is_ni else (7.0, 100.0)
    if goods is not None and goods >= rule[1]:
        return 0.0
    return rule[0]


# --- Southern Sheeting (postcode colour zone) -----------------------------------------------
@lru_cache(maxsize=1)
def _southern_zones():
    try:
        with open(BASE / "southern_zones.json", encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def southern_expected(ship):
    pc = ((ship or {}).get("postcode") or "").upper().strip()
    if not pc:
        return None
    if " " in pc:
        outward = pc.split(" ")[0]
    elif len(pc) > 3:
        outward = pc[:-3]
    else:
        outward = pc
    return _southern_zones().get(outward.strip())


# --- RoofArt (via Southern Sheeting): NOT postcode-zoned. £14.99+VAT for small items, £40+VAT once
# any item is 1m or longer, FREE over £500 net (Daniela 2026-11-19 + the Southern terms doc). ------
ROOFART_FREE_OVER = 500.0
ROOFART_SMALL = 14.99
ROOFART_LARGE = 40.0


def _is_roofart(lines):
    for l in (lines or []):
        blob = _norm((l.get("sku") or "") + " " + (l.get("description") or ""))
        if blob.startswith("ra1") or "roofart" in blob:
            return True
    return False


def _has_1m_plus(lines):
    """True if any line names a length of 1 metre or more (e.g. '3.0m', '3m', '3000mm')."""
    for l in (lines or []):
        txt = ((l.get("description") or "") + " " + (l.get("sku") or "")).lower()
        for m in re.finditer(r'(\d+(?:\.\d+)?)\s*m(?![a-z])', txt):      # '3m' / '3.0m' (not 'mm')
            try:
                if float(m.group(1)) >= 1.0:
                    return True
            except ValueError:
                pass
        for m in re.finditer(r'(\d{3,5})\s*mm', txt):                    # '3000mm'
            if int(m.group(1)) >= 1000:
                return True
    return False


def roofart_expected(goods, lines):
    if goods is not None and goods >= ROOFART_FREE_OVER:
        return 0.0
    return ROOFART_LARGE if _has_1m_plus(lines) else ROOFART_SMALL


# --- JB Kind (door count) -------------------------------------------------------------------
JBKIND_DOOR_DELIVERY = {1: 42.0, 2: 47.0, 3: 52.0, 4: 57.0}
JBKIND_5PLUS = 62.0
JBKIND_IRONMONGERY = 15.0
_JBKIND_IRONMONGERY_WORDS = (
    "hinge", "handle", "latch", "knob", "pull", "bolt", "escutcheon", "spindle", "screw",
    "fixing", "lock", "catch", "stay", "hook", "numeral", "letterplate", "letter plate",
    "doorstop", "door stop", "tubular", "mortice", "cylinder", "keep", "strike", "ironmongery",
    "kit", "sparta")   # hardware KITS (Deanta Sparta bathroom/latch kits) are not doors
_JBKIND_EXCLUDED_AREAS = {"BT", "GY", "HS", "IM", "IV", "JE", "KW", "ZE"}
_JBKIND_EXCLUDED_RANGES = {"KA": (27, 28), "PA": (20, 80), "PH": (39, 44),
                           "PO": (30, 41), "TR": (21, 25)}


def _jbkind_excluded(ship):
    pc = ((ship or {}).get("postcode") or "").upper().strip()
    m = re.match(r"([A-Z]{1,2})(\d{1,2})", pc)
    if not m:
        return False
    area, dist = m.group(1), int(m.group(2))
    if area in _JBKIND_EXCLUDED_AREAS:
        return True
    if area in _JBKIND_EXCLUDED_RANGES:
        lo, hi = _JBKIND_EXCLUDED_RANGES[area]
        return lo <= dist <= hi
    return False


def _jbkind_doors(lines):
    doors, iron = 0, False
    for l in _product_lines(lines):
        d = l.get("description") or ""
        q = l.get("qty") if isinstance(l.get("qty"), (int, float)) else 1
        if any(w in d.lower() for w in _JBKIND_IRONMONGERY_WORDS):
            iron = True
        else:
            doors += q
    return int(round(doors)), iron


def jbkind_expected(lines, ship=None):
    if ship and _jbkind_excluded(ship):
        return None
    doors, iron = _jbkind_doors(lines)
    if doors <= 0:
        return JBKIND_IRONMONGERY if iron else None
    if doors >= 5:
        return JBKIND_5PLUS
    return JBKIND_DOOR_DELIVERY.get(doors)


# --- LPD (door count + postcode surcharge) --------------------------------------------------
LPD_DOOR_BASE, LPD_DOOR_STEP, LPD_DOOR_CAP = 40.0, 5.0, 80.0
LPD_HARDWARE_LO, LPD_HARDWARE_HI = 15.0, 20.0
_LPD_CONGESTION = {"W1", "NW1", "WC1", "WC2", "EC1", "EC2", "EC3", "EC4", "E1", "SE1", "SE11"}
# NEXT-DAY / EXPRESS courier — when the customer picks express LPD door delivery on Shopify, LPD add
# a next-day uplift ON TOP of the standard door charge + any postcode surcharge (flyer 2025, per
# delivery: 1-2 doors +£50, 3-4 +£70, 5+ +£90). E.g. order 32925 = 1 door express → £40 + £50 = £90.
LPD_NEXTDAY = ((2, 50.0), (4, 70.0))
LPD_NEXTDAY_OVER = 90.0


def _lpd_nextday_uplift(doors):
    for hi, c in LPD_NEXTDAY:
        if doors <= hi:
            return c
    return LPD_NEXTDAY_OVER


def _lpd_pc_parts(ship):
    pc = ((ship or {}).get("postcode") or "").upper().strip()
    m = re.match(r"([A-Z]{1,2})(\d{1,2})", pc)
    if not m:
        return None, None, None
    outward = pc.split(" ")[0] if " " in pc else (pc[:-3] if len(pc) > 3 else pc)
    return m.group(1), int(m.group(2)), outward.strip()


def _lpd_surcharge(ship):
    area, dist, outward = _lpd_pc_parts(ship)
    if area is None:
        return 0.0, False
    if area in ("GY", "IM", "JE"):
        return 0.0, True
    if (area == "IV" and dist == 40) or (area == "TR" and 21 <= dist <= 25) \
            or (area == "PO" and 30 <= dist <= 40):
        return 0.0, True
    s = 0.0
    if area == "AB":
        s = 37.0
    elif area == "BT":
        s = 70.0
    elif area == "DD":
        s = 42.0
    elif area == "HS":
        s = 95.0
    elif area == "IV":
        s = 40.0
    elif area == "KY":
        s = 37.0
    elif area == "PH":
        s = 40.0
    elif area == "ZE":
        s = 95.0
    elif area == "KW":
        s = 40.0 if dist <= 14 else 95.0
    elif area == "PA":
        s = 37.0 if dist <= 19 else 67.50
    elif area == "KA" and 27 <= dist <= 28:
        s = 95.0
    elif area == "FK" and 8 <= dist <= 21:
        s = 20.0
    elif area == "G" and (dist == 63 or 82 <= dist <= 84):
        s = 20.0
    if f"{area}{dist}" in _LPD_CONGESTION:
        s += 15.0
    return s, False


def _lpd_doors(lines):
    doors, packs = 0, 0
    for l in _product_lines(lines):
        d = l.get("description") or ""
        q = l.get("qty") if isinstance(l.get("qty"), (int, float)) else 1
        if any(w in d.lower() for w in _JBKIND_IRONMONGERY_WORDS):
            packs += q
        else:
            doors += q
    return int(round(doors)), int(round(packs))


# --- LPD HOME FURNITURE: a SEPARATE range (Shopify tag 'Home Furniture') delivered by LPD Home, and
# priced by WEIGHT per product (not door count). Flyer Sept 2024: per-product weight band, summed,
# CAPPED at £85/delivery; plus a per-delivery surcharge for Highlands/Offshore/NI (small vs large
# parcel = >20kg); some areas LPD can't deliver (GY/IM/JE, TR21-25, PO30-40, ROI). Weight (kg) must be
# set on the product — a furniture line with no weight returns None (so it flags, never mis-prices).
_LPD_FURN_BANDS = [(10.0, 14.0), (20.0, 21.0), (40.0, 30.0), (50.0, 42.0), (60.0, 55.0)]  # (max-kg, £)
_LPD_FURN_OVER = 65.0        # over 60kg
_LPD_FURN_CAP = 85.0         # multiple products to one address capped at £85/delivery


def _lpd_furn_unit(w):
    if not isinstance(w, (int, float)) or w <= 0:
        return None          # no weight on the product → can't price
    for hi, charge in _LPD_FURN_BANDS:
        if w <= hi:
            return charge
    return _LPD_FURN_OVER


def _lpd_furn_surcharge(ship):
    """(small_parcel£, large_parcel£) added per delivery for remote postcodes, (0,0) standard, or None
    where LPD can't deliver. Large parcel = >1.2m OR >20kg (we detect >20kg; length isn't on file)."""
    area, dist, _ = _lpd_pc_parts(ship)
    if area is None:
        return 0.0, 0.0
    if area in ("GY", "IM", "JE") or (area == "TR" and 21 <= dist <= 25) or (area == "PO" and 30 <= dist <= 40):
        return None                                                   # LPD can't deliver (port only)
    if area in ("HS", "ZE") or (area == "KA" and dist in (27, 28)) or (area == "KW" and dist >= 15) \
            or (area == "PA" and dist >= 20):
        return 35.0, 70.0                                             # Scottish Offshore
    if area == "BT":
        return 25.0, 70.0                                             # Northern Ireland
    if area in ("AB", "DD", "FK", "IV", "KW", "KY", "PH") or (area == "PA" and dist <= 19) \
            or (area == "G" and dist in (63, 82, 83, 84)):
        return 15.0, 45.0                                             # Scottish Highlands
    return 0.0, 0.0


def _is_lpd_furniture(lines):
    """A line belongs to LPD's Home Furniture range (weight-priced), not the door range (door-count)."""
    for l in (lines or []):
        if any("furniture" in str(t).lower() for t in (l.get("tags") or [])):
            return True
        if "furniture" in (l.get("product_type") or "").lower():
            return True
    return False


def lpd_furniture_expected(lines, ship=None):
    sc = _lpd_furn_surcharge(ship)
    if sc is None:
        return None
    small, large = sc
    total, any_large = 0.0, False
    for l in _product_lines(lines):
        unit = _lpd_furn_unit(l.get("weight"))
        if unit is None:
            return None          # a furniture line has no weight on file → can't price it
        q = l.get("qty") if isinstance(l.get("qty"), (int, float)) else 1
        total += unit * q
        if (l.get("weight") or 0) > 20:
            any_large = True
    if total <= 0:
        return None
    return round(min(total, _LPD_FURN_CAP) + (large if any_large else small), 2)


def lpd_expected(lines, ship=None):
    # LPD Home Furniture is a separate, WEIGHT-priced range — route it away from door-count pricing.
    if _is_lpd_furniture(lines):
        return lpd_furniture_expected(lines, ship)
    surcharge, poa = _lpd_surcharge(ship)
    if poa:
        return None
    doors, packs = _lpd_doors(lines)
    if doors > 0:
        base = min(LPD_DOOR_BASE + (doors - 1) * LPD_DOOR_STEP, LPD_DOOR_CAP)
        if _is_express(ship):
            base += _lpd_nextday_uplift(doors)   # customer picked express/next-day courier
    elif packs > 0:
        base = LPD_HARDWARE_LO if packs <= 10 else LPD_HARDWARE_HI
    else:
        return None
    return base + surcharge


# --- Deanta (door count + postcode surcharge; hardware-only cheap/FOC) -----------------------
# 2026 Direct-to-Site carriage: 1 door £40, then +£5/door, 7+ capped at £70 (multi-product also
# capped £70 ex-surcharge). Hardware-only £8 under £100 / FOC over £100 (and free if going with
# doors). Postcode surcharges on top; some areas POA.
DEANTA_DOOR_BASE, DEANTA_DOOR_STEP, DEANTA_DOOR_CAP = 40.0, 5.0, 70.0
DEANTA_HARDWARE, DEANTA_HARDWARE_FOC_OVER = 8.0, 100.0
DEANTA_NEXT_DAY = 50.0            # NEXT DAY / express service = +£50 on top of standard (per sheet)


def _is_express(ship):
    m = ((ship or {}).get("shipping_method") or "").lower()
    return any(w in m for w in ("express", "next day", "next-day", "nextday", "expedited",
                                "priority", "24 hour"))


def _deanta_surcharge(ship):
    area, dist, _out = _lpd_pc_parts(ship)
    if area is None:
        return 0.0, False
    if area == "HS" or (area == "IV" and dist >= 40):      # HS / IV40+ = POA
        return 0.0, True
    s = 0.0
    if area == "AB":
        s = 37.0
    elif area == "DD":
        s = 42.0
    elif area == "KY":
        s = 37.0
    elif area == "PH":
        s = 40.0
    elif area == "ZE":
        s = 150.0
    elif area == "DG" and 6 <= dist <= 9:
        s = 60.0
    elif area == "IV" and 1 <= dist <= 39:
        s = 40.0
    elif area == "KW":
        s = 40.0 if dist <= 14 else 110.0
    elif area == "PA":
        s = 37.0 if dist <= 19 else 68.0
    elif area == "KA" and 27 <= dist <= 28:
        s = 150.0
    elif area == "FK" and 8 <= dist <= 21:
        s = 20.0
    elif area == "G" and (dist == 63 or 82 <= dist <= 84):
        s = 20.0
    return s, False


def is_deanta_doc(l):
    """Deanta Q-Mark fire-door documentation lines (e.g. SKU 'QMARKDS', description 'Q-Mark Fire
    Door Documents') are £0 paperwork, not a product — exclude from door counting and the checks."""
    blob = _norm((l.get("sku") or "") + " " + (l.get("description") or ""))
    return "qmark" in blob or "firedoordocument" in blob


# Deanta product categories whose DELIVERY is a flat £70 + VAT regardless of door count (Daniela
# 2026-11-19): folding door systems, pocket doors, the Immerse range, and skirting.
DEANTA_FLAT70 = 70.0
_DEANTA_FLAT70_KEYS = ("folding", "pocket", "immerse", "skirting")


def _deanta_is_flat70(lines):
    for l in (lines or []):
        blob = _norm((l.get("sku") or "") + " " + (l.get("description") or ""))
        if any(k in blob for k in _DEANTA_FLAT70_KEYS):
            return True
    return False


def deanta_expected(goods, lines, ship=None):
    surcharge, poa = _deanta_surcharge(ship)
    if poa:
        return None
    lines = [l for l in (lines or []) if not is_deanta_doc(l)]   # drop £0 Q-Mark doc lines
    # Folding door systems / pocket doors / Immerse / skirting: delivery is ALWAYS a flat £70 + VAT.
    if _deanta_is_flat70(lines):
        return DEANTA_FLAT70
    doors, packs = _lpd_doors(lines)          # same door vs hardware split as LPD
    if doors > 0:
        base = min(DEANTA_DOOR_BASE + (doors - 1) * DEANTA_DOOR_STEP, DEANTA_DOOR_CAP)
    elif packs > 0:                           # hardware only
        base = 0.0 if (goods is not None and goods >= DEANTA_HARDWARE_FOC_OVER) else DEANTA_HARDWARE
    else:
        return None
    next_day = DEANTA_NEXT_DAY if _is_express(ship) else 0.0   # express = +£50 on top
    return base + next_day + surcharge


# --- Vista (door canopies): box-count, with carriage-paid over a category threshold ----------
# 1 box £15, 2 £17.50, 3 £20, 4 £25, 5 £30 (5+ capped at £30). Carriage paid over the category
# threshold (Wall Ties £225 / Metalwork £450 / Beads-Mesh £625 / Deck-Fencing £450) — we can't
# read the category from the order, so we use the HIGHEST (£625) as a safe free-over (only very
# large orders assumed carriage-paid), box-count below. Boxes ≈ number of product lines.
VISTA_BOX = {1: 15.0, 2: 17.50, 3: 20.0, 4: 25.0, 5: 30.0}
VISTA_CARRIAGE_PAID = 625.0


def vista_expected(goods, lines):
    if goods is not None and goods >= VISTA_CARRIAGE_PAID:
        return 0.0
    boxes = len(_product_lines(lines)) or 1
    return VISTA_BOX[5] if boxes >= 5 else VISTA_BOX.get(boxes, 15.0)


# --- Dolle (per-product delivery: column G of their pricelist, by courier band) -------------
@lru_cache(maxsize=1)
def _delivery_map():
    """{supplier_norm: {sku_norm: delivery£}} from price_overrides.json '_delivery' — per-SKU
    carriage (e.g. Dolle's courier bands £5 Evri / £19 APC / £28 DX / £40 Palletways)."""
    try:
        with open(BASE / "price_overrides.json", encoding="utf-8") as f:
            ov = json.load(f)
    except Exception:  # noqa: BLE001
        return {}
    return {_norm(sup): {_norm(k): v for k, v in (m or {}).items() if isinstance(v, (int, float))}
            for sup, m in (ov.get("_delivery") or {}).items()}


def dolle_expected(lines):
    """Dolle carriage = the HIGHEST per-product delivery band among the ordered products (Daniela:
    on a mixed-courier order they charge the single highest shipping value, not the sum). None if no
    line can be priced."""
    rates = _delivery_map().get("dolle") or {}
    if not rates:
        return None
    vals = [rates[_norm(l.get("sku"))] for l in _product_lines(lines)
            if _norm(l.get("sku")) in rates]
    return round(max(vals), 2) if vals else None


# --- dispatch -------------------------------------------------------------------------------
def expected_delivery(supplier, goods=None, ship=None, lines=None):
    s = _norm(supplier)
    if s.startswith("carron"):
        return carron_expected(goods, ship)
    if s.startswith("ctie"):
        return ctie_expected(goods, ship)
    if s == "ajw":
        # AJW Cedral: flat per-zone carriage by delivery postcode, free over the zone's ex-VAT cost
        # threshold (our cost = goods). White/unknown postcode → None (can't price → quote).
        try:
            import ajw_delivery
            r = ajw_delivery.tso_carriage((ship or {}).get("postcode") or "", goods or 0)
            return None if (r.get("quote") or not r.get("known")) else r.get("charge")
        except Exception:  # noqa: BLE001
            return None
    if s.startswith("nuie"):
        # Nuie (Roxor/Hudson Reed): per-product load type (datapack) x zone, highest single line, +10%.
        try:
            import nuie_delivery
            return nuie_delivery.expected(lines, ship)
        except Exception:  # noqa: BLE001
            return None
    if s.startswith("mbdecor") or s.startswith("mbdiy"):
        # MB Decor dropship: flat per-delivery carriage by postcode zone (£10/£25/£35 ex-VAT), no
        # free-over threshold. Postcode outside their service area → None (query, not a false flag).
        try:
            import mbdecor_delivery
            return mbdecor_delivery.expected(ship)
        except Exception:  # noqa: BLE001
            return None
    if s.startswith("southern"):
        # RoofArt (rainwater/steel sheeting via Southern) uses its own value/size model, not the
        # postcode zones.
        if _is_roofart(lines):
            return roofart_expected(goods, lines)
        return southern_expected(ship)
    if s.startswith("jbkind"):
        return jbkind_expected(lines, ship)
    if s.startswith("lpd"):
        return lpd_expected(lines, ship)
    if s.startswith("deanta"):
        return deanta_expected(goods, lines, ship)
    if s.startswith("dolle"):
        return dolle_expected(lines)
    if s.startswith("vista"):
        return vista_expected(goods, lines)
    if s == "gap":
        # GAP's Derby branch delivers to our office (DE21 4ED) FREE; any charge there is an overcharge
        # to query. Everywhere else falls through to GAP's flat rate below.
        if re.sub(r"[^a-z0-9]", "", str((ship or {}).get("postcode") or "").lower()) == "de214ed":
            return 0.0
    if s in FLAT:
        flat, free_over = FLAT[s]
        if free_over is not None and goods is not None and goods >= free_over:
            return 0.0
        return flat
    return None
