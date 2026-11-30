"""Site Health — Phase 3: live HOMEPAGE check for the Shopify store.

Two kinds of check:
  - cheap rules: the homepage actually loads (HTTP 200) and has real content;
  - a Claude JUDGMENT pass (Haiku, cheap): reads the homepage's visible text and flags anything that
    looks expired or out of season for TODAY — a sale/promo that has clearly ended, a seasonal message
    that no longer fits, an old year, a delivery cut-off date that has passed. This is the one place in
    Phase 3 that needs judgment; everything else stays plain code.

DORMANT BY DEFAULT and READ-ONLY: a caller invokes scan_homepage(); it only fetches the public page
and never changes the store or the theme. Findings are 'human' review tasks (homepage edits are
manual / theme work). Grounded: Claude judges only the text it is given, against today's date.
"""
from __future__ import annotations

import datetime as _dt
import json
import re
from html import unescape

import requests

import data_sources as ds
import site_health as sh

FIX_MODEL = "claude-haiku-4-5"

META = {
    "homepage_unreachable": ("high", "human"),
    "homepage_thin": ("medium", "human"),
    "homepage_content": ("medium", "human"),
}
_TITLES = {
    "homepage_unreachable": "Homepage not loading",
    "homepage_thin": "Homepage looks empty",
    "homepage_content": "Homepage may be out of date",
}


def homepage_url() -> str:
    """The store's public primary domain (what customers see)."""
    try:
        data = sh._gql("{ shop { primaryDomain { url } } }")
        url = ((data.get("shop") or {}).get("primaryDomain") or {}).get("url")
        if url:
            return url
    except Exception:  # noqa: BLE001
        pass
    return f"https://{sh._store()}"


def _visible_text(html: str) -> str:
    h = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", html or "")
    h = re.sub(r"(?is)<!--.*?-->", " ", h)
    txt = unescape(re.sub(r"<[^>]+>", " ", h))
    return re.sub(r"\s+", " ", txt).strip()


def fetch_homepage() -> tuple:
    url = homepage_url()
    r = requests.get(url, timeout=30, headers={"User-Agent": "TradeHub-SiteHealth/1.0 (monitoring)"})
    return url, r.status_code, r.text


def _claude_homepage(text: str) -> list:
    """Ask Haiku to flag expired / out-of-season homepage content for today's date. Returns a list of
    short issue strings (empty if all fine). Never invents — judges only the supplied text."""
    key = ds.get_secret("ANTHROPIC_API_KEY")
    if not key:
        return []
    today = _dt.date.today().strftime("%A %d %B %Y")
    prompt = (
        f"Today is {today}. Below is the visible text of the HOMEPAGE of Trade Superstore Online, a UK "
        "building-supplies retailer. Flag anything that looks EXPIRED or OUT OF SEASON for today: a "
        "sale or promotion that has clearly ended, a seasonal/holiday message that no longer fits the "
        "date, an old year, a delivery cut-off or event date that has passed, or a countdown that is "
        "over. Only report clear, specific problems — ignore evergreen copy. Judge ONLY the text given; "
        "do not guess about anything not shown.\n\n"
        "Reply with ONLY a JSON array of short strings (one per issue), e.g. "
        '["Homepage still shows \'Summer Sale\' but it is now late November"]. Empty array [] if fine.\n\n'
        "HOMEPAGE TEXT:\n" + text[:6000]
    )
    body = {"model": FIX_MODEL, "max_tokens": 500,
            "messages": [{"role": "user", "content": prompt}]}
    r = requests.post(ds.ANTHROPIC_API,
                      headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                               "content-type": "application/json"},
                      json=body, timeout=60)
    r.raise_for_status()
    j = r.json()
    try:
        ds._track_usage(FIX_MODEL, "site_health_homepage", j)
    except Exception:  # noqa: BLE001
        pass
    txt = "".join(b.get("text", "") for b in j.get("content", []) if b.get("type") == "text")
    m = re.search(r"\[.*\]", txt, re.S)
    if not m:
        return []
    try:
        arr = json.loads(m.group(0))
        return [str(x).strip() for x in arr if str(x).strip()][:8]
    except Exception:  # noqa: BLE001
        return []


def check_homepage(cfg: dict | None = None) -> tuple:
    """Return (url, findings). findings: list of {check_type,severity,fixable,title,detail,fix}."""
    def finding(ct, detail, fix):
        sev, fixable = META[ct]
        return {"check_type": ct, "severity": sev, "fixable": fixable,
                "title": _TITLES[ct], "detail": detail, "fix": fix}

    url, status, html = fetch_homepage()
    if status != 200:
        return url, [finding("homepage_unreachable", f"Homepage returned HTTP {status}.",
                             "Check the site is up and the homepage loads.")]
    text = _visible_text(html)
    out = []
    if len(text) < 500:
        out.append(finding("homepage_thin", f"Homepage has very little visible text ({len(text)} chars).",
                           "Check the homepage is rendering its content."))
        return url, out
    issues = _claude_homepage(text)
    if issues:
        out.append(finding("homepage_content",
                           f"{len(issues)} thing(s) may be out of date: " + " | ".join(issues),
                           "Review and update the homepage content/promos."))
    return url, out


def scan_homepage(cfg: dict | None = None):
    """Check the homepage; yield one {entity_id,title,url,findings} if there are findings."""
    url, findings = check_homepage(cfg)
    if findings:
        yield {"entity_id": "homepage", "entity_title": "Homepage", "entity_url": url,
               "findings": findings}
