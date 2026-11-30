"""Site Health — Phase 4: SPEED check (Core Web Vitals) via Google PageSpeed Insights.

Runs PageSpeed Insights (free API) on a few key pages and flags slow performance, a slow LCP (largest
contentful paint) or high CLS (layout shift). Speed is a direct conversion + SEO factor, so these
become review tasks pointing at the full PageSpeed report.

DORMANT BY DEFAULT and READ-ONLY: a caller invokes scan_speed(); it only measures pages, never changes
anything. No API key is required for occasional use; set PAGESPEED_API_KEY (a free Google key) to avoid
the shared-quota rate limit if scans get frequent. Findings are 'human' tasks (speed fixes are theme /
image / app work, done with review).
"""
from __future__ import annotations

import requests

import data_sources as ds
import site_health as sh
import site_health_homepage as shh

PSI_ENDPOINT = "https://www.googleapis.com/pagespeedonline/v5/runPagespeed"

DEFAULTS = {
    "speed_strategy": "mobile",   # mobile is what Google ranks on
    "perf_min": 50.0,             # performance score 0-100; below → flag
    "lcp_max": 2.5,               # seconds
    "cls_max": 0.1,               # unitless
}

META = {
    "low_performance": ("medium", "human"),
    "slow_lcp": ("medium", "human"),
    "high_cls": ("low", "human"),
}
_TITLES = {
    "low_performance": "Slow page (low performance score)",
    "slow_lcp": "Slow to load (LCP)",
    "high_cls": "Layout shifts while loading (CLS)",
}


def _pages():
    """The pages to measure: homepage + the all-products listing (both always exist)."""
    base = shh.homepage_url().rstrip("/")
    return [(base, "Homepage"), (base + "/collections/all", "All products page")]


def _report_url(url: str, strategy: str) -> str:
    return f"https://pagespeed.web.dev/report?url={requests.utils.quote(url, safe='')}&form_factor={strategy}"


def psi(url: str, strategy: str = "mobile") -> dict:
    """Run PageSpeed Insights for one URL. Returns {score, lcp_s, cls, tbt_ms} (values may be None)."""
    params = {"url": url, "strategy": strategy, "category": "performance"}
    key = ds.get_secret("PAGESPEED_API_KEY")
    if key:
        params["key"] = key
    r = requests.get(PSI_ENDPOINT, params=params, timeout=90)
    r.raise_for_status()
    lh = (r.json() or {}).get("lighthouseResult") or {}
    cats = lh.get("categories") or {}
    audits = lh.get("audits") or {}
    score = (cats.get("performance") or {}).get("score")

    def _num(aid):
        v = (audits.get(aid) or {}).get("numericValue")
        return float(v) if isinstance(v, (int, float)) else None

    lcp = _num("largest-contentful-paint")
    return {
        "score": round(score * 100) if isinstance(score, (int, float)) else None,
        "lcp_s": round(lcp / 1000.0, 2) if lcp is not None else None,
        "cls": _num("cumulative-layout-shift"),
        "tbt_ms": _num("total-blocking-time"),
    }


def check_page(name: str, url: str, strategy: str, cfg: dict) -> list[dict]:
    m = psi(url, strategy)
    out = []

    def finding(ct, detail):
        sev, fixable = META[ct]
        return {"check_type": ct, "severity": sev, "fixable": fixable,
                "title": _TITLES[ct], "detail": detail,
                "fix": f"See the full report: {_report_url(url, strategy)}"}

    if m["score"] is not None and m["score"] < cfg["perf_min"]:
        out.append(finding("low_performance",
                           f"{name} scores {m['score']}/100 on {strategy} (below {cfg['perf_min']:.0f})."))
    if m["lcp_s"] is not None and m["lcp_s"] > cfg["lcp_max"]:
        out.append(finding("slow_lcp",
                           f"{name}: largest content loads in {m['lcp_s']:.1f}s ({strategy}) — aim for "
                           f"under {cfg['lcp_max']:.1f}s."))
    if m["cls"] is not None and m["cls"] > cfg["cls_max"]:
        out.append(finding("high_cls",
                           f"{name}: layout shift (CLS) {m['cls']:.2f} ({strategy}) — aim for under "
                           f"{cfg['cls_max']:.2f}."))
    return out


def scan_speed(cfg: dict | None = None):
    """Measure the key pages; yield one dict per page: {entity_id,title,url,findings,ok,error?}.
    ok=True pages are synced (findings or clean → auto-close); ok=False means PageSpeed failed for that
    page (e.g. quota) and MUST NOT be synced, so a real issue isn't wrongly auto-closed."""
    cfg = {**DEFAULTS, **(cfg or {})}
    strategy = cfg.get("speed_strategy", "mobile")
    for url, name in _pages():
        try:
            findings = check_page(name, url, strategy, cfg)
            yield {"entity_id": url, "entity_title": name, "entity_url": _report_url(url, strategy),
                   "findings": findings, "ok": True}
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if "429" in msg or "Quota" in msg or "quota" in msg:
                msg = ("PageSpeed quota reached — add a free PAGESPEED_API_KEY (Google) so speed checks "
                       "run reliably.")
            yield {"entity_id": url, "entity_title": name, "entity_url": _report_url(url, strategy),
                   "findings": [], "ok": False, "error": msg[:200]}
