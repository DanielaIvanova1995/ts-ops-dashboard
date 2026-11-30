"""MB Decor dropship delivery — zone-based carriage by delivery postcode.

MB Decor (MB Direct / MB Distribution) charges US a flat per-delivery carriage that depends ONLY on the
delivery postcode's zone (not order value, no free-over threshold). From their dropship page:

    Zone DS A  North East England   £10 + VAT
    Zone DS B  UK Mainland          £25 + VAT
    Zone DS C  Southern             £25 + VAT
    Zone DS D  Southern             £35 + VAT
    Zone DS E  Scotland             £35 + VAT

We charge the CUSTOMER the exact same rate (pass-through), so this one lookup serves both the invoice
checker (what MB Decor bills us) and the customer-delivery split (what we charge the customer).

`mbdecor_delivery.json` maps each postcode pattern from MB Decor's own service-area spreadsheet to its
ex-VAT rate. Patterns are either district-level ("LL19") or sector-level ("TS9 0"); the lookup tries the
more specific sector first, then the district. A postcode not in the file returns None (not in MB Decor's
service area → can't price → the checker treats it as a query rather than a false flag).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

_MAP = None

_UK = {"", "GB", "UK", "UNITED KINGDOM", "GREAT BRITAIN", "ENGLAND", "SCOTLAND", "WALES",
       "NORTHERN IRELAND"}


def _load() -> dict:
    global _MAP
    if _MAP is None:
        try:
            _MAP = json.loads(Path(__file__).with_name("mbdecor_delivery.json").read_text("utf-8"))
        except Exception:  # noqa: BLE001
            _MAP = {}
    return _MAP


def _candidates(postcode: str) -> list[str]:
    """From a postcode, the keys to try most-specific first: 'OUTWARD SECTORDIGIT' then 'OUTWARD'."""
    pc = re.sub(r"[^A-Z0-9]", "", (postcode or "").upper())
    if len(pc) >= 5:
        inward, outward = pc[-3:], pc[:-3]
        return [f"{outward} {inward[0]}", outward]
    return [pc] if pc else []


def zone_rate(postcode: str):
    """Ex-VAT MB Decor carriage for a delivery postcode, or None if not in their service area."""
    mp = _load()
    for k in _candidates(postcode):
        if k in mp:
            return mp[k]
    return None


def _ship_parts(ship):
    if isinstance(ship, dict):
        return (ship.get("postcode") or ship.get("zip") or ""), (ship.get("country") or "")
    return (ship or ""), ""


def expected(ship):
    """Ex-VAT MB Decor delivery for this destination (ship = {postcode,country} or a postcode string),
    or None if outside the UK or the postcode isn't in MB Decor's service area."""
    postcode, country = _ship_parts(ship)
    if (country or "").strip().upper() not in _UK:
        return None
    return zone_rate(postcode)


def describe(ship=None) -> str:
    """Plain-English summary (for the delivery catalog / transparency)."""
    if ship is not None:
        r = expected(ship)
        pc = _ship_parts(ship)[0] or "no postcode"
        return f"£{r:,.2f} (ex VAT) for {pc}" if r is not None else f"not in MB Decor's service area ({pc})"
    return "zone by postcode: £10 (NE) / £25 (mainland & south) / £35 (far south & Scotland), ex VAT"
