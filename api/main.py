"""TradeHub API — the backend for the new web app (Phase 1: order processing).

This is a thin FastAPI layer over the EXISTING TradeHub Python (order_routing, data_sources,
order_docs). It does not reimplement any business logic — it reuses it and exposes it over HTTP so
a fast React front-end can call it. The live Streamlit app is untouched and keeps running.

Run locally:   uvicorn api.main:app --reload --port 8000   (needs the same env vars as the app)
Deploy:        a SEPARATE Render service, rootDir = repo root,
               start = uvicorn api.main:app --host 0.0.0.0 --port $PORT
"""
from __future__ import annotations

import hmac
import os
import sys
from pathlib import Path

import requests                                        # noqa: E402 (reused — Shopify/Monday HTTP)

# Make the repo root importable so we reuse the existing TradeHub modules as-is.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware            # noqa: E402
from fastapi.responses import HTMLResponse, RedirectResponse   # noqa: E402
from pydantic import BaseModel                                # noqa: E402

import data_sources as ds                             # noqa: E402  (reused — Monday/Shopify calls)
import order_routing as routing                       # noqa: E402  (reused — routing rules)

app = FastAPI(title="TradeHub API", version="0.1.0")

# Allow the Next.js front-end (local dev + its deployed origin) to call this API. Set WEB_ORIGINS on
# the host to the front-end's URL(s), comma-separated. Defaults to local Next.js dev.
_origins = [o.strip() for o in (os.environ.get("WEB_ORIGINS")
                                or "http://localhost:3000").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware, allow_origins=_origins, allow_credentials=True,
    allow_methods=["*"], allow_headers=["*"],
)


@app.on_event("startup")
def _start_scheduler():
    """Run the always-on triage scheduler inside this (always-on) API service, so email + quote
    triage no longer depend on the Streamlit app being open. A Supabase lease stops it double-running
    with the Streamlit worker. Disable with RUN_SCHEDULER=0."""
    try:
        import scheduler
        if scheduler.start():
            print("[scheduler] triage scheduler started")
    except Exception as e:  # noqa: BLE001
        print(f"[scheduler] not started: {e}")

# ---- Shared access-code lock ---------------------------------------------------------------------
# Set TRADEHUB_ACCESS_KEY on the host to a shared code. The front-end sends it as the
# X-TradeHub-Key header on every request; the API rejects anything else. `/health` and `/` stay open
# (the host's health check needs /health). If the env var is UNSET the API stays open — so it MUST be
# set on the deployed service. Interim gate until per-person Supabase logins land.
_ACCESS_KEY = (os.environ.get("TRADEHUB_ACCESS_KEY") or "").strip()
_SHOP_STORE = (ds.get_secret("SHOPIFY_STORE") or "").strip()  # e.g. xxx.myshopify.com — for admin links


def _bearer_user(request: Request):
    """The logged-in user from the session token, or None. Only meaningful when per-user auth is
    enabled. Accepts the token from Authorization: Bearer <token>, or from the X-TradeHub-Key header
    (so the hub pages that already send that header carry the login token with no per-page change)."""
    import auth_core
    hdr = request.headers.get("authorization") or ""
    tok = hdr[7:].strip() if hdr[:7].lower() == "bearer " else ""
    if not tok:
        tok = (request.headers.get("x-tradehub-key") or "").strip()
    return auth_core.user_from_token(tok)


def require_key(request: Request, x_tradehub_key: str | None = Header(default=None)):
    import auth_core
    if auth_core.enabled():                     # per-user mode: check the signed-in user + module
        user = _bearer_user(request)
        if user is None:
            raise HTTPException(status_code=401, detail="Please sign in")
        if not auth_core.user_can(user, auth_core.module_for_path(request.url.path)):
            raise HTTPException(status_code=403, detail="You don't have access to this section")
        return
    if not _ACCESS_KEY:
        return  # no code configured → open (set TRADEHUB_ACCESS_KEY on the host to lock it)
    if not x_tradehub_key or not hmac.compare_digest(x_tradehub_key, _ACCESS_KEY):
        raise HTTPException(status_code=401, detail="Invalid or missing access code")


# Extra passcode on the Statements/reconciliation section (financial data) — set
# TRADEHUB_STATEMENTS_KEY on the host to Daniela's private PIN. The recon endpoints require it in
# addition to the shared access key, via the X-TradeHub-Statements-Key header. If UNSET the section
# stays open (so nothing breaks before it's configured) — set it on the host to activate the lock.
_STATEMENTS_KEY = (os.environ.get("TRADEHUB_STATEMENTS_KEY") or "").strip()


def require_statements_key(request: Request, x_tradehub_statements_key: str | None = Header(default=None)):
    """Guard the Statements section. The 6-digit statements passcode gets you in on its OWN — the
    shared access code is NOT required here (Daniela 2026-10-27). 403 (not 401) on a bad PIN so the
    front-end re-prompts for the statements passcode only. In per-user mode the 6-digit passcode is
    retired — access to Statements is the 'recon' module permission instead."""
    import auth_core
    if auth_core.enabled():
        user = _bearer_user(request)
        if user is None:
            raise HTTPException(status_code=401, detail="Please sign in")
        if not auth_core.user_can(user, auth_core.module_for_path(request.url.path)):
            raise HTTPException(status_code=403, detail="You don't have access to this section")
        return
    if not _STATEMENTS_KEY:
        return  # no statements PIN configured → section open until TRADEHUB_STATEMENTS_KEY is set
    if not x_tradehub_statements_key or not hmac.compare_digest(x_tradehub_statements_key, _STATEMENTS_KEY):
        raise HTTPException(status_code=403, detail="Invalid or missing Statements passcode")


def require_key_or_statements(request: Request, x_tradehub_key: str | None = Header(default=None),
                              x_tradehub_statements_key: str | None = Header(default=None)):
    """Pass if EITHER the shared access code OR the Statements passcode is valid. For actions reached
    from both the main hub (access code) and the Statements section (6-digit), e.g. approving a bill.
    In per-user mode, any signed-in active user may call these cross-section actions."""
    import auth_core
    if auth_core.enabled():
        if _bearer_user(request) is not None:
            return
        raise HTTPException(status_code=401, detail="Please sign in")
    if not _ACCESS_KEY and not _STATEMENTS_KEY:
        return
    if _ACCESS_KEY and x_tradehub_key and hmac.compare_digest(x_tradehub_key, _ACCESS_KEY):
        return
    if _STATEMENTS_KEY and x_tradehub_statements_key and hmac.compare_digest(x_tradehub_statements_key, _STATEMENTS_KEY):
        return
    raise HTTPException(status_code=401, detail="Invalid or missing access code")


@app.get("/recon/lock-status")
def recon_lock_status():
    """Whether the Statements section has a passcode configured — so the front-end knows to prompt."""
    return {"locked": bool(_STATEMENTS_KEY)}


# ---- Per-user auth (Platform Phase 2) ------------------------------------------------------------
def require_admin(request: Request):
    import auth_core
    if not auth_core.enabled():
        raise HTTPException(status_code=503, detail="Per-user logins are not enabled")
    user = _bearer_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="Please sign in")
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    return user


@app.get("/auth/status")
def auth_status():
    """Open: tells the hub which sign-in mode to show (per-user logins vs the shared access code),
    and whether a first admin still needs creating."""
    import auth_core
    on = auth_core.enabled()
    return {"enabled": on, "has_users": (auth_core.count_users() > 0 if on else False),
            "locked": bool(_ACCESS_KEY)}


@app.get("/auth/modules")
def auth_modules():
    import auth_core
    return {"modules": auth_core.MODULES}


class LoginIn(BaseModel):
    email: str
    password: str


@app.post("/auth/login")
def auth_login(body: LoginIn):
    import auth_core
    if not auth_core.enabled():
        raise HTTPException(status_code=503, detail="Per-user logins are not enabled")
    res = auth_core.authenticate(body.email, body.password)
    if not res:
        raise HTTPException(status_code=401, detail="Wrong email or password (or the account is inactive)")
    return {"ok": True, **res}


@app.get("/auth/me")
def auth_me(request: Request):
    import auth_core
    if not auth_core.enabled():
        raise HTTPException(status_code=503, detail="Per-user logins are not enabled")
    user = _bearer_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="Please sign in")
    return {"ok": True, "user": user}


class BootstrapIn(BaseModel):
    email: str
    name: str = ""
    password: str


@app.post("/auth/bootstrap")
def auth_bootstrap(body: BootstrapIn, x_tradehub_key: str | None = Header(default=None)):
    """Create the FIRST admin — allowed only while no users exist, and only for someone who knows the
    current shared access code. After this, user management is via the admin screen."""
    import auth_core
    if not auth_core.enabled():
        raise HTTPException(status_code=503, detail="Set TRADEHUB_AUTH + TRADEHUB_AUTH_SECRET first")
    if auth_core.count_users() > 0:
        raise HTTPException(status_code=409, detail="An admin already exists — sign in instead")
    if _ACCESS_KEY and not (x_tradehub_key and hmac.compare_digest(x_tradehub_key, _ACCESS_KEY)):
        raise HTTPException(status_code=401, detail="The shared access code is required to create the first admin")
    try:
        user = auth_core.create_user(body.email, body.name or body.email, body.password,
                                     role="admin", modules=list(auth_core.MODULES.keys()), active=True)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    res = auth_core.authenticate(body.email, body.password)
    return {"ok": True, "user": user, "token": (res or {}).get("token")}


@app.get("/auth/users")
def auth_users(admin=Depends(require_admin)):
    import auth_core
    return {"ok": True, "users": auth_core.list_users()}


class UserIn(BaseModel):
    email: str
    name: str = ""
    password: str
    role: str = "staff"
    modules: list[str] = []
    active: bool = True


@app.post("/auth/users")
def auth_create_user(body: UserIn, admin=Depends(require_admin)):
    import auth_core
    try:
        user = auth_core.create_user(body.email, body.name, body.password, role=body.role,
                                     modules=body.modules, active=body.active)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "user": user}


class UserPatch(BaseModel):
    name: str | None = None
    role: str | None = None
    modules: list[str] | None = None
    active: bool | None = None


@app.patch("/auth/users/{uid}")
def auth_update_user(uid: str, body: UserPatch, admin=Depends(require_admin)):
    import auth_core
    if str(uid) == str(admin.get("id")) and (body.role == "staff" or body.active is False):
        raise HTTPException(status_code=400, detail="You can't demote or deactivate your own admin account")
    user = auth_core.update_user(uid, name=body.name, role=body.role, modules=body.modules, active=body.active)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return {"ok": True, "user": user}


class PasswordIn(BaseModel):
    password: str


@app.post("/auth/users/{uid}/password")
def auth_set_password(uid: str, body: PasswordIn, admin=Depends(require_admin)):
    import auth_core
    try:
        auth_core.set_password(uid, body.password)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True}


@app.delete("/auth/users/{uid}")
def auth_delete_user(uid: str, admin=Depends(require_admin)):
    import auth_core
    if str(uid) == str(admin.get("id")):
        raise HTTPException(status_code=400, detail="You can't delete your own account")
    auth_core.delete_user(uid)
    return {"ok": True}


def _hub_url() -> str:
    """The front-end hub's base URL, for redirecting back after the QuickBooks OAuth handshake.
    Prefers the custom hub domain over the *.vercel.app default (so the user keeps their saved access
    code / PIN, which are per-origin). Falls back to the production hub."""
    https = [o.rstrip("/") for o in _origins if o.startswith("https://")]
    for o in https:                      # prefer a custom domain (e.g. hub.tradesuperstoreonline.co.uk)
        if "vercel.app" not in o:
            return o
    return https[0] if https else "https://hub.tradesuperstoreonline.co.uk"


@app.get("/")
def root(code: str | None = None, realmId: str | None = None, state: str | None = None):
    """Service status — AND the QuickBooks OAuth callback. When Intuit redirects here with
    code+realmId (needs APP_BASE_URL set to this API's URL and this URL registered in the Intuit app),
    finish the handshake (store the shared token) and bounce the user to the hub's Statements screen,
    so reconnecting QuickBooks is 100% inside the hub — no Streamlit hop."""
    if code and realmId:
        dest = _hub_url() + "/recon"
        try:
            ds.qbo_exchange_code(code, realmId)
            return RedirectResponse(url=dest + "?qbo=connected", status_code=302)
        except Exception as e:  # noqa: BLE001
            return RedirectResponse(url=dest + "?qbo=error&msg=" + str(e)[:120].replace(" ", "+"),
                                    status_code=302)
    return {"service": "tradehub-api", "status": "ok", "locked": bool(_ACCESS_KEY), "docs": "/docs"}


@app.get("/health")
def health():
    """Liveness probe for the host's health check."""
    return {"ok": True, "service": "tradehub-api"}


@app.get("/diag")
def diag(sweep: int = 0):
    """Yes/no status of the backend's integrations — no secrets returned. Open (booleans only) so it
    can be checked quickly. Confirms whether Supabase + QuickBooks are usable from THIS service."""
    out = {"supabase_configured": False, "supabase_read_ok": None, "qbo_connected": None}
    try:
        import supabase_db as sdb
        out["supabase_configured"] = bool(sdb.configured())
        if out["supabase_configured"]:
            try:
                sdb.config_get("invoice_import")   # trivial read → proves it actually connects
                out["supabase_read_ok"] = True
            except Exception as e:  # noqa: BLE001
                out["supabase_read_ok"] = False
                out["supabase_error"] = str(e)[:140]
    except Exception as e:  # noqa: BLE001
        out["supabase_error"] = str(e)[:140]
    try:
        out["qbo_connected"] = bool(ds.qbo_is_connected())
    except Exception as e:  # noqa: BLE001
        out["qbo_error"] = str(e)[:140]
    # Why is the 'pay from' bank dropdown empty? Show the account-type spread (types only, no names).
    try:
        from collections import Counter
        accs = (ds.qbo_query("select Id, AccountType from Account where Active = true MAXRESULTS 600")
                .get("Account") or [])
        out["qbo_accounts"] = {"active_total": len(accs),
                               "by_type": dict(Counter(a.get("AccountType") for a in accs)),
                               "bank": sum(1 for a in accs if a.get("AccountType") == "Bank")}
    except Exception as e:  # noqa: BLE001
        out["qbo_accounts_error"] = str(e)[:160]
    try:
        out["bank_accounts_fn"] = len(ds.qbo_bank_accounts())   # exactly what the pay dropdown calls
    except Exception as e:  # noqa: BLE001
        out["bank_accounts_fn_error"] = str(e)[:160]
    if sweep:   # ?sweep=1 → DRY-run the 'clear ones already on Monday' matcher (diagnostic)
        try:
            import supabase_db as sdb
            frows = sdb.invoice_import_recent(limit=500, status="failed") or []
            nrm = lambda s: _re.sub(r"[^a-z0-9]", "", str(s or "").lower())
            invs = [(r.get("invoice_no") or "").strip() for r in frows if (r.get("invoice_no") or "").strip()]
            uniq = list(dict.fromkeys(invs))
            on_m = set()
            q = ('query($b:ID!,$vals:[String]!){items_page_by_column_values(board_id:$b,limit:500,'
                 'columns:[{column_id:"name",column_values:$vals}]){items{name}}}')
            tok = ds.get_token()
            for i in range(0, len(uniq), 50):
                data = ds._monday_gql(q, {"b": str(ds.SUBITEMS_BOARD_ID), "vals": uniq[i:i + 50]}, tok)
                for it in (((data.get("items_page_by_column_values") or {}).get("items")) or []):
                    on_m.add(nrm(it.get("name")))
            matched = [v for v in uniq if nrm(v) in on_m]
            out["import_sweep"] = {"failed": len(frows), "distinct_invoices": len(uniq),
                                   "would_clear": len(matched),
                                   "sample_match": matched[:10],
                                   "sample_no_match": [v for v in uniq if nrm(v) not in on_m][:15]}
        except Exception as e:  # noqa: BLE001
            out["import_sweep_error"] = str(e)[:200]
    # Background schedulers live in the always-on app host (a separate service), but they write their
    # config + last-run to the SAME Supabase — so surface them here to diagnose "auto isn't running".
    try:
        import supabase_db as sdb
        if out.get("supabase_configured"):
            jobs = {}
            for name in ("email_triage", "quote_triage", "invoice_import", "invoice_check"):
                cfg = sdb.config_get(name) or {}
                stat = sdb.config_get(name + "_status") or {}
                jobs[name] = {
                    "auto_enabled": bool(cfg.get("auto_enabled")),
                    "interval_min": cfg.get("interval_min"),
                    "last_run_at": stat.get("at"),
                    "last_reason": stat.get("reason"),
                    "last_ok": stat.get("ok"),
                    "last_error": (str(stat.get("error"))[:140] if stat.get("error") else None),
                }
            out["jobs"] = jobs
            # Invoice-import health: recent outcomes + the top reasons invoices were left unimported.
            try:
                from collections import Counter
                recent = sdb.invoice_import_recent(limit=400) or []
                by_status = Counter((r.get("status") or "?") for r in recent)
                fail_reasons = Counter()
                fail_suppliers = Counter()     # which suppliers the FAILED (no-order) invoices are from
                fail_mode = Counter()          # no PO on invoice vs PO present but no Monday order
                for r in recent:
                    if r.get("status") in ("failed", "ignored"):
                        d = (r.get("detail") or "").strip()
                        d = _re.sub(r"\b\d{4,}\b", "N", d)[:60]        # collapse ids so reasons group
                        fail_reasons[d or r.get("status")] += 1
                    if r.get("status") == "failed":
                        fail_suppliers[(r.get("supplier") or "?").strip() or "?"] += 1
                        det = (r.get("detail") or "")
                        if "no order on Monday for PO None" in det:
                            fail_mode["no PO/order number on the invoice"] += 1
                        elif "no order on Monday for PO" in det:
                            fail_mode["PO on invoice didn't match a Monday order"] += 1
                        elif "couldn't read" in det:
                            fail_mode["couldn't read the PDF"] += 1
                        else:
                            fail_mode["other"] += 1
                out["invoice_import_log"] = {
                    "sample": len(recent),
                    "by_status": dict(by_status),
                    "top_unimported_reasons": fail_reasons.most_common(12),
                    "top_failed_suppliers": fail_suppliers.most_common(15),
                    "failed_by_mode": dict(fail_mode),
                }
                # ?sweep=1 → the WHOLE failed backlog grouped by supplier, with the real parsed PO
                # (carried in `detail`: "…no order on Monday for PO 'xxx'"). Diagnostic only — no
                # customer names, just supplier + invoice_no + PO so we can see each supplier's pattern
                # (no PO on the invoice / their own ref / our number mangled by a label).
                if sweep:
                    try:
                        frows2 = sdb.invoice_import_recent(limit=500, status="failed") or []
                    except Exception:  # noqa: BLE001
                        frows2 = []
                    sup_count = Counter()
                    sup_mode = {}            # supplier -> {no_po, own_ref_or_mismatch}
                    samp = {}
                    for r in frows2:
                        sup = (r.get("supplier") or "?").strip() or "?"
                        sup_count[sup] += 1
                        det = (r.get("detail") or "")
                        mpo = _re.search(r"for PO (.+?)(?:\s*\[|\s*$)", det)
                        po = mpo.group(1) if mpo else None
                        mdiag = _re.search(r"(\[cust=.*?\])", det)   # new fallback diagnostic, if re-run
                        m = sup_mode.setdefault(sup, {"no_po": 0, "po_present": 0})
                        if po in (None, "None"):
                            m["no_po"] += 1
                        else:
                            m["po_present"] += 1
                        lst = samp.setdefault(sup, [])
                        if len(lst) < 5:
                            lst.append({"invoice_no": r.get("invoice_no"), "po": po,
                                        "match": mdiag.group(1) if mdiag else None})
                    out["invoice_import_samples"] = {
                        "total_failed": len(frows2),
                        "by_supplier": sup_count.most_common(30),
                        "by_supplier_mode": sup_mode,
                        "samples": samp,
                    }
            except Exception as e:  # noqa: BLE001
                out["invoice_import_log_error"] = str(e)[:140]
    except Exception as e:  # noqa: BLE001
        out["jobs_error"] = str(e)[:140]
    # Shopify app identity + scopes (no secrets) — the definitive check of what the live token can do.
    # Site Health "Apply" writes products, so confirm write_products is actually granted here.
    try:
        sc = ds.shopify_token_scopes()
        scopes = sc.get("scopes") or []
        out["shopify"] = {
            "app": sc.get("app"),
            "can_read_products": any(s in scopes for s in ("read_products", "write_products")),
            "can_write_products": "write_products" in scopes,
            "scopes": sorted(scopes),
        }
    except Exception as e:  # noqa: BLE001
        out["shopify_error"] = str(e)[:160]
    return out


def _order_out(o: dict) -> dict:
    """Trim a Monday order row to the fields the board needs (UI-friendly, stable shape)."""
    assets = o.get("po_assets") or []
    po = assets[0] if assets else {}
    sid = (o.get("shopify_id") or "").strip()
    return {
        "item_id": o.get("item_id"),
        # Use the Monday ITEM NAME so the order number matches Monday EXACTLY — including the split
        # suffix (31824-1, 31824-2). The order_no column holds only the base number, so name wins.
        "order_no": o.get("name") or o.get("order_no"),
        "customer": o.get("customer") or "",
        "supplier": (o.get("supplier") or "") or None,
        "stage": (o.get("stage") or "") or None,
        "branch_email": (o.get("branch_email") or "") or None,
        "sell": o.get("sell") or None,
        "cost_supplier": o.get("cost_supplier") or None,
        "shopify_id": sid or None,
        "shopify_url": f"https://{_SHOP_STORE}/admin/orders/{sid}" if (_SHOP_STORE and sid) else None,
        "has_po": bool(assets),
        "po_url": (po.get("public_url") or po.get("url")) if po else None,
        "po_name": po.get("name") if po else None,
    }


@app.get("/orders", dependencies=[Depends(require_key)])
def orders():
    """The live NEW ORDERS group from Monday — reuses data_sources.fetch_new_orders().

    Proves the whole point of Phase 1: the existing Python brain, served over HTTP from live data,
    with no Streamlit. The front-end renders this fast and lets you act on it.
    """
    try:
        rows = ds.fetch_new_orders()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read the orders board: {e}")
    return {"count": len(rows), "orders": [_order_out(o) for o in rows]}


@app.get("/meta", dependencies=[Depends(require_key)])
def meta():
    """CLEAN supplier options for the dropdowns: the real suppliers we actually deal with (routing
    targets + the PO-email and head-office-phone maps), using Monday's exact label spelling where it
    matches so writes still land on a real option. Drops the junk/legacy labels on the raw Monday
    dropdown (fraud, dani, 252.07, typos, dupes, …). Plus the Stage options."""
    import order_processing as op
    real = (set(routing.CANON.values())
            | set(op.SUPPLIER_PO_EMAIL.keys())
            | set(op.SUPPLIER_HEAD_OFFICE_PHONE.keys()))
    try:
        live = [s for s in ds.op_board_supplier_labels() if s]
    except Exception:  # noqa: BLE001
        live = []
    canon_val, live_by_canon, code_name = {}, {}, {}
    for v in routing.CANON.values():
        canon_val.setdefault(_canon(v), v)              # the INTENDED label (e.g. Ctie, LPD, Carron)
    for lbl in live:
        live_by_canon.setdefault(_canon(lbl), []).append(lbl)   # every Monday spelling per supplier
    for n in real:
        code_name.setdefault(_canon(n), n)
    suppliers = set()
    for k in {_canon(n) for n in real}:
        mondays = live_by_canon.get(k, [])
        intended = canon_val.get(k)
        if intended and intended in mondays:
            suppliers.add(intended)         # our intended label AND it's a real Monday option → ideal
        elif intended and not mondays:
            suppliers.add(intended)         # not on Monday yet → use our label
        elif mondays:
            suppliers.add(mondays[0])       # a real Monday option (writes land)
        else:
            suppliers.add(code_name[k])     # from the PO/phone map, not on Monday
    # MB Decor is always offered as "MB Decor" (with the space) — never the legacy "MBDecor" /
    # "MB Decor/DIY" labels (Daniela 2026-10-16). The "MB Decor" Monday label (id 89) exists, so
    # writes land correctly.
    _mb = {s for s in suppliers if "mbdecor" in _canon(s)}
    if _mb:
        suppliers -= _mb
        suppliers.add("MB Decor")
    return {"suppliers": sorted(suppliers, key=str.lower), "stages": list(ds.OP_STAGES)}


class SupplierIn(BaseModel):
    supplier: str = ""   # "" clears the Monday dropdown


class StageIn(BaseModel):
    stage: str = ""      # "" clears the status


@app.post("/orders/{item_id}/supplier", dependencies=[Depends(require_key)])
def set_supplier(item_id: str, body: SupplierIn):
    """Set (or clear) the Supplier on the Monday order — reuses data_sources.op_set_supplier.
    Monday stays the source of truth; this is the same write the Streamlit board does."""
    try:
        ds.op_set_supplier(item_id, (body.supplier or "").strip())
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't set supplier: {e}")
    return {"ok": True, "item_id": item_id, "supplier": (body.supplier or "").strip() or None}


@app.post("/orders/{item_id}/stage", dependencies=[Depends(require_key)])
def set_stage(item_id: str, body: StageIn):
    """Set (or clear) the Stage/status on the Monday order — reuses data_sources.op_set_status."""
    try:
        ds.op_set_status(item_id, (body.stage or "").strip())
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't set stage: {e}")
    return {"ok": True, "item_id": item_id, "stage": (body.stage or "").strip() or None}


# ---- Order detail (summary box) + Monday updates --------------------------------------------------
_SHOPIFY_API = "2024-10"


def _sm(node, key):
    """Pull a float out of a Shopify `<key>Set { shopMoney { amount } }` block, or None."""
    try:
        return float((((node or {}).get(key) or {}).get("shopMoney") or {}).get("amount"))
    except (TypeError, ValueError):
        return None


def _addr_lines(a):
    if not a:
        return []
    parts = [a.get("name"), a.get("company"), a.get("address1"), a.get("address2"),
             " ".join(x for x in [a.get("city"), a.get("province")] if x),
             a.get("zip"), a.get("country")]
    return [str(x).strip() for x in parts if x and str(x).strip()]


def _shopify_order_detail(shopify_id: str) -> dict:
    store = ds.get_secret("SHOPIFY_STORE")
    token = ds.shopify_products_token()
    gid = f"gid://shopify/Order/{str(shopify_id).strip()}"
    # NB: no `customer { … }` — that needs the read_customers scope the API token doesn't have, and
    # it would fail the whole query. Name/phone come from the order's own addresses (order scope).
    query = (
        "query($id: ID!) { order(id: $id) { name createdAt updatedAt displayFinancialStatus "
        "shippingAddress { name company address1 address2 city province zip country phone } "
        "billingAddress { name company address1 address2 city province zip country phone } "
        "totalPriceSet { shopMoney { amount currencyCode } } "
        "subtotalPriceSet { shopMoney { amount } } totalShippingPriceSet { shopMoney { amount } } "
        "totalTaxSet { shopMoney { amount } } "
        "lineItems(first: 100) { edges { node { title variantTitle quantity sku "
        "originalUnitPriceSet { shopMoney { amount } } discountedTotalSet { shopMoney { amount } } "
        "} } } } }")
    r = requests.post(f"https://{store}/admin/api/{_SHOPIFY_API}/graphql.json",
                      json={"query": query, "variables": {"id": gid}},
                      headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
                      timeout=25)
    r.raise_for_status()
    payload = r.json()
    if payload.get("errors"):
        raise RuntimeError(f"Shopify error: {payload['errors']}")
    return (payload.get("data") or {}).get("order") or {}


def _monday_item_updates(item_id: str) -> dict:
    """The Monday item's last-changed time + its updates feed (the 'updates bubble' content)."""
    q = ("query($i:[ID!]){items(ids:$i){ name updated_at "
         "updates(limit:50){ id body created_at creator{ name } } }}")
    data = ds._monday_gql(q, {"i": [str(item_id)]}, ds.get_token())
    items = data.get("items") or []
    it = items[0] if items else {}
    ups = [{"id": u.get("id"), "body": u.get("body"), "created_at": u.get("created_at"),
            "creator": (u.get("creator") or {}).get("name")} for u in (it.get("updates") or [])]
    return {"monday_name": it.get("name"), "monday_updated_at": it.get("updated_at"), "updates": ups}


@app.get("/orders/{item_id}/detail", dependencies=[Depends(require_key)])
def order_detail(item_id: str, shopify_id: str | None = None):
    """Everything for the summary box: customer, BOTH addresses, line items, live totals, when the
    order last changed (Shopify + Monday), and the Monday updates thread. `shopify_id` is passed by
    the board (it already has it); Monday updates come from item_id."""
    out: dict = {"item_id": item_id}
    try:
        out.update(_monday_item_updates(item_id))
    except Exception as e:  # noqa: BLE001
        out["updates"], out["updates_error"] = [], str(e)[:150]
    if shopify_id:
        try:
            o = _shopify_order_detail(shopify_id)
            sa, ba = o.get("shippingAddress") or {}, o.get("billingAddress") or {}
            # Name/phone from the order's own addresses (no read_customers scope needed).
            name = sa.get("name") or ba.get("name") or ""
            items = []
            for e in ((o.get("lineItems") or {}).get("edges") or []):
                n = e.get("node") or {}
                vt = (n.get("variantTitle") or "").strip()
                if vt.lower() == "default title":
                    vt = ""
                items.append({"title": n.get("title"), "variant": vt,
                              "sku": (n.get("sku") or "").strip() or None, "qty": n.get("quantity"),
                              "unit": _sm(n, "originalUnitPriceSet"),
                              "line_total": _sm(n, "discountedTotalSet")})
            out["shopify"] = {
                "order_name": o.get("name"), "created_at": o.get("createdAt"),
                "updated_at": o.get("updatedAt"), "financial_status": o.get("displayFinancialStatus"),
                "customer": {"name": name, "email": None, "phone": sa.get("phone") or ba.get("phone")},
                "shipping": {"lines": _addr_lines(sa), "phone": sa.get("phone")},
                "billing": {"lines": _addr_lines(ba), "phone": ba.get("phone")},
                "totals": {"total": _sm(o, "totalPriceSet"), "subtotal": _sm(o, "subtotalPriceSet"),
                           "shipping": _sm(o, "totalShippingPriceSet"), "tax": _sm(o, "totalTaxSet"),
                           "currency": (((o.get("totalPriceSet") or {}).get("shopMoney") or {})
                                        .get("currencyCode"))},
                "items": items,
            }
        except Exception as e:  # noqa: BLE001
            out["shopify_error"] = str(e)[:150]
    return out


@app.get("/updates-counts", dependencies=[Depends(require_key)])
def updates_counts():
    """Update count per order in the NEW ORDERS group — one Monday call, for the row bubbles."""
    q = ("query($b:[ID!],$g:[String!]){boards(ids:$b){groups(ids:$g){"
         "items_page(limit:200){items{ id updates{ id } }}}}}")
    try:
        data = ds._monday_gql(q, {"b": [str(ds.ORDERS_BOARD_ID)], "g": [ds.ORDERS_NEW_GROUP]},
                              ds.get_token())
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read updates: {e}")
    boards = data.get("boards") or []
    groups = (boards[0].get("groups") if boards else []) or []
    items = ((groups[0].get("items_page") or {}).get("items") if groups else []) or []
    return {"counts": {it["id"]: len(it.get("updates") or []) for it in items}}


import functools   # noqa: E402
import re as _re    # noqa: E402


def _canon(s):
    """Canonical supplier key via the routing CANON map (mirrors order_processing._canon_sup)."""
    n = _re.sub(r"[^a-z0-9]", "", (s or "").lower())
    lbl = routing.CANON.get(n)
    return _re.sub(r"[^a-z0-9]", "", lbl.lower()) if lbl else n


@functools.lru_cache(maxsize=1)
def _feed_table():
    """{normalised SKU: {supplier_canon: cost}} from the pricing feed — Streamlit-free, loaded once."""
    import json
    try:
        path = Path(__file__).resolve().parent.parent / "pricing_lookup.json"
        d = json.load(open(path, encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    out = {}
    for it in d.get("items", []):
        sku = _re.sub(r"[^a-z0-9]", "", (it.get("sku") or "").lower())
        if sku:
            out[sku] = {_canon(o.get("s")): o.get("c") for o in (it.get("offers") or [])}
    return out


def _api_sole_feed_supplier(sku):
    """If the feed prices this SKU from exactly ONE supplier, return it — mirrors
    order_processing._sole_feed_supplier (same colour-suffix tolerance + NBP exclusion)."""
    key = _re.sub(r"[^a-z0-9]", "", (sku or "").lower())
    if len(key) < 5:
        return None
    pr = _feed_table()
    offers = pr.get(key)
    if not offers:
        offers = {}
        for k, v in pr.items():
            if len(k) >= 5 and (k.startswith(key) or key.startswith(k)):
                offers.update(v)
    excl = {_re.sub(r"[^a-z0-9]", "", s.lower()) for s in routing.EXCLUDED_SUPPLIERS}
    sups = {s for s, c in (offers or {}).items() if isinstance(c, (int, float)) and s not in excl}
    return routing.CANON.get(next(iter(sups))) if len(sups) == 1 else None


class RouteIn(BaseModel):
    shopify_id: str = ""
    apply: bool = False   # True = also write the suggested supplier/branch/stage to Monday


@app.post("/orders/{item_id}/route", dependencies=[Depends(require_key)])
def route(item_id: str, body: RouteIn):
    """Route an order with the SAME rules as the live app (order_routing.route_order + the feed
    sole-supplier resolver). Returns the suggestion; with apply=true it writes supplier/branch/stage
    to Monday. NEVER auto-advances to SEND PO here (no PO attached yet) — holds at Needs Review."""
    sid = (body.shopify_id or "").strip()
    if not sid:
        raise HTTPException(status_code=400, detail="shopify_id is required to route")
    try:
        lines = ds.fetch_order_lines_with_vendor(sid)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read order lines: {e}")
    try:
        pc = (ds.fetch_order_shipping(sid) or {}).get("postcode")
    except Exception:  # noqa: BLE001
        pc = None
    res = routing.route_order(lines, postcode=pc, sku_supplier=_api_sole_feed_supplier)
    suggestion = {
        "split": bool(res.get("split")), "supplier": res.get("overall_supplier"),
        "branch": res.get("branch"), "branch_email": res.get("branch_email"),
        "branch_phone": res.get("branch_phone"), "stage": res.get("stage"),
        "route": res.get("route"), "summary": routing.summary(res),
        "needs_branch": bool(res.get("needs_branch")), "conf": res.get("conf"),
    }
    applied, note = False, None
    if body.apply:
        route_ = res.get("route")
        sup = res.get("overall_supplier")
        in_house = (not sup) and route_ in ("SAMPLES", "CLEARANCE")
        if res.get("split"):
            # Multi-supplier order → TradeHub splits it automatically (a part per supplier, each with
            # its own priced PO). Never emails a supplier (splits are excluded from PO auto-send).
            try:
                import order_processing as op
                o = _fetch_one_order(item_id)
                msg = op._process_split(o, res) if o else "couldn't load the order to split"
                applied = bool(o)
                suggestion["applied_stage"] = "Split"
                note = ("Multi-supplier order — TradeHub split it automatically: " + msg) if o else msg
            except Exception as e:  # noqa: BLE001
                note = "Multi-supplier order — auto-split failed: " + str(e)[:150]
        elif route_ == "WDL":
            try:
                ds.move_order_to_group(item_id, ds.WDL_GROUP)
                applied = True
                suggestion["applied_stage"] = "Windows, Doors & Lanterns"
                note = "Door order — moved to the Windows, Doors & Lanterns group."
            except Exception as e:  # noqa: BLE001
                raise HTTPException(status_code=502, detail=f"Couldn't move to Windows, Doors & Lanterns: {e}")
        elif route_ == "PICK" or (not sup and not in_house):
            note = "Couldn't identify a single supplier — assign it manually."
        else:
            stage = res.get("stage") or "Needs Review"
            if stage == "SEND PO":            # never auto-send from here — no PO attached yet
                stage = "Needs Review"
            try:
                if sup:
                    ds.op_set_supplier(item_id, sup)
                    if res.get("branch") or res.get("branch_email") or res.get("branch_phone"):
                        ds.op_set_branch(item_id, branch=res.get("branch"),
                                         email=res.get("branch_email"), phone=res.get("branch_phone"))
                else:                         # SAMPLES / CLEARANCE — in-house, post from Head Office
                    import order_processing as op
                    ds.op_set_branch(item_id, branch=route_)
                    op._mark_del_method(item_id, route_)   # Del Method → "To Post"
                ds.op_set_status(item_id, stage)
                applied = True
                suggestion["applied_stage"] = stage
            except Exception as e:  # noqa: BLE001
                raise HTTPException(status_code=502, detail=f"Routed, but couldn't write to Monday: {e}")
    return {"ok": True, "suggestion": suggestion, "applied": applied, "note": note}


import datetime as _dt   # noqa: E402


def _fetch_one_order(item_id: str) -> dict | None:
    """One Monday order as fetch_new_orders shapes it (so _build_doc gets the exact same dict),
    fetched by item_id — avoids scanning the whole group per PO/process call."""
    ids = ",".join(f'"{c}"' for c in ds.OP_COLS.values())
    q = ("query($i:[ID!]){items(ids:$i){ id name assets{id name url public_url file_size} "
         "column_values(ids:[%s]){id text} }}" % ids)
    data = ds._monday_gql(q, {"i": [str(item_id)]}, ds.get_token())
    items = data.get("items") or []
    if not items:
        return None
    it = items[0]
    inv = {v: k for k, v in ds.OP_COLS.items()}
    row = {"item_id": it["id"], "name": it.get("name") or "",
           "po_assets": [{"id": a.get("id"), "name": a.get("name"), "url": a.get("url"),
                          "public_url": a.get("public_url"), "size": a.get("file_size")}
                         for a in (it.get("assets") or [])]}
    for cv in (it.get("column_values") or []):
        key = inv.get(cv.get("id"))
        if key:
            row[key] = cv.get("text") or ""
    return row


def _doc_kwargs(ov) -> dict:
    """Turn Adjust-panel overrides into _build_doc kwargs (address_override / delivery_override /
    notes_extra / items_override). Address may be a newline string or a list; blank fields ignored."""
    if not ov:
        return {}
    kw = {}
    addr = ov.get("address")
    if isinstance(addr, str):
        addr = [ln.strip() for ln in addr.splitlines() if ln.strip()]
    if addr:
        kw["address_override"] = list(addr)
    if ov.get("delivery") not in (None, ""):
        try:
            kw["delivery_override"] = float(ov["delivery"])
        except (TypeError, ValueError):
            pass
    notes = ov.get("notes")
    if isinstance(notes, str):
        notes = [notes.strip()] if notes.strip() else None
    if notes:
        kw["notes_extra"] = list(notes)
    items = ov.get("items")
    if items:
        rows = []
        for r in items:
            desc = (r.get("item") or "").strip()
            sku = (r.get("sku") or "").strip()
            if not (desc or sku):
                continue
            c = r.get("cost")
            try:
                cost = float(c) if c not in (None, "") else None
            except (TypeError, ValueError):
                cost = None
            rows.append({"SKU": sku, "Item": desc, "Qty": str(r.get("qty") or "1"), "Cost": cost})
        if rows:
            kw["items_override"] = rows
    return kw


def _editable_lines(op, o) -> list:
    """Current order lines as editable rows [{sku, item, qty, cost}] to pre-fill the PO editor —
    built ONLY from the live Shopify order (never Monday's summary), with the routed supplier's own
    cost (None if unpriced). One row per Shopify line, so two sizes sharing a SKU stay separate."""
    sup = o.get("supplier") or ""
    sid = (o.get("shopify_id") or "").strip()
    out = []
    if not sid:
        return out
    for l in (ds.fetch_order_line_items(sid) or []):
        item = (l.get("base_title") or l.get("title") or "").strip()
        sku = (l.get("sku") or "").strip()
        out.append({"sku": sku, "item": item, "qty": str(l.get("qty") or 1),
                    "cost": op._line_cost(sku, sup, item, l.get("variant"))})
    return out


def _deliv_of(doc) -> float | None:
    """Recover the ex-VAT delivery £ from a PO doc (total = (goods+deliv)*1.2)."""
    t, g = doc.get("total"), doc.get("goods")
    if isinstance(t, (int, float)) and isinstance(g, (int, float)):
        return round(t / 1.2 - g, 2)
    return None


def _attach_doc(op, order_docs, item_id: str, o: dict, overrides=None) -> dict:
    """Build the PO/slip for order `o` (with any Adjust overrides) and attach it to Monday. Blocks
    (no attach) if validate_doc finds a problem (e.g. no Shopify shipping address)."""
    kind, doc = op._build_doc(o, **_doc_kwargs(overrides))
    errs = order_docs.validate_doc(doc, kind)
    if errs:
        return {"ok": False, "blocked": True, "kind": kind, "errors": errs}
    date_str = _dt.date.today().strftime("%d %B %Y")
    builder = order_docs.build_po_pdf if kind == "po" else order_docs.build_slip_pdf
    pdf = builder(doc, date_str=date_str)
    name = f"{'PO' if kind == 'po' else 'PackingSlip'}_{doc['order']}_Trade_Superstore_Online.pdf"
    r = ds.op_upload_po(item_id, pdf, name)
    ok = bool(r.get("ok"))
    try:
        op._write_po_total(item_id, kind, doc)   # numbers6 = £ supplier (PO inc-VAT total); POs only
    except Exception:  # noqa: BLE001 — best effort, never break the attach
        pass
    return {"ok": ok, "attached": ok, "blocked": False, "kind": kind, "name": name,
            "total": doc.get("total"), "detail": None if ok else "upload didn't verify — try again"}


class PoIn(BaseModel):
    address: str | None = None      # newline-separated delivery address override
    delivery: float | None = None   # delivery £ (ex VAT) override
    notes: str | None = None        # an extra note line for the PO
    items: list[dict] | None = None  # edited line rows [{sku, item, qty, cost}] — overrides the lines


@app.post("/orders/{item_id}/po", dependencies=[Depends(require_key)])
def generate_po(item_id: str, body: PoIn | None = None):
    """Generate the PO (or packing slip) and attach it — reuses order_processing._build_doc (Shopify-
    shipping-only address rule + never-cross pricing). Blocks (never attaches) on any missing field.
    Optional Adjust overrides (address / delivery / notes) are applied via _build_doc."""
    import order_processing as op
    import order_docs
    try:
        o = _fetch_one_order(item_id)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "attached": False, "order": item_id, "result": f"couldn't read the order: {str(e)[:150]}"}
    if not o:
        return {"ok": False, "attached": False, "order": item_id, "result": "order not found on Monday"}
    tag = o.get("name") or o.get("order_no") or item_id
    try:
        res = _attach_doc(op, order_docs, item_id, o, overrides=(body.dict() if body else None))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "attached": False, "order": tag, "result": f"couldn't generate/attach the PO: {str(e)[:150]}"}
    res["supplier"] = (o.get("supplier") or "") or None
    return res


@app.post("/orders/{item_id}/po-preview", dependencies=[Depends(require_key)])
def preview_po(item_id: str, body: PoIn | None = None):
    """Build the PO/slip WITHOUT attaching — for the Adjust panel. Returns the delivery address used,
    the priced lines, delivery £, total, any unpriced lines, and validation problems (e.g. missing
    address) so the user can fix them before generating."""
    import order_processing as op
    import order_docs
    o = _fetch_one_order(item_id)
    if not o:
        raise HTTPException(status_code=404, detail="Order not found")
    try:
        kind, doc = op._build_doc(o, **_doc_kwargs(body.dict() if body else None))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't build preview: {e}")
    errs = order_docs.validate_doc(doc, kind)
    # Editable rows to pre-fill the editor: echo the user's edits if they sent any, else the current
    # Monday lines with the routed supplier's own cost.
    editable = (body.items if (body and body.items) else _editable_lines(op, o))
    return {
        "kind": kind, "supplier": doc.get("supplier") or None, "dl": doc.get("dl") or [],
        "lines": doc.get("lines") or [], "unpriced": doc.get("unpriced") or [],
        "goods": doc.get("goods"), "delivery": _deliv_of(doc), "total": doc.get("total"),
        "errors": errs, "editable": editable,
    }


@app.post("/orders/auto-split", dependencies=[Depends(require_key)])
def orders_auto_split():
    """Scan the NEW ORDERS group and AUTO-SPLIT every order that routes to 2+ suppliers (a part per
    supplier, each with its own priced PO). Skips orders that are already split parts (name '...-N')
    and single-supplier orders. Never emails a supplier. Returns a per-order summary."""
    import re as _re
    import order_processing as op
    try:
        rows = ds.fetch_new_orders()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read the orders board: {e}")
    done, single, errors = [], 0, []
    for row in rows:
        item_id = row.get("item_id")
        name = str(row.get("name") or row.get("order_no") or "").strip()
        if not item_id or _re.search(r"-\d+$", name):   # skip existing split parts
            continue
        sid = (row.get("shopify_id") or "").strip()
        if not sid:
            continue
        try:
            lines = ds.fetch_order_lines_with_vendor(sid)
            pc = (ds.fetch_order_shipping(sid) or {}).get("postcode")
            res = routing.route_order(lines, postcode=pc, sku_supplier=_api_sole_feed_supplier)
        except Exception as e:  # noqa: BLE001
            errors.append({"order": name, "error": str(e)[:120]})
            continue
        if not res.get("split"):
            single += 1
            continue
        try:
            o = _fetch_one_order(item_id)
            msg = op._process_split(o, res) if o else "couldn't load the order"
            done.append({"order": name, "result": msg})
        except Exception as e:  # noqa: BLE001
            errors.append({"order": name, "error": str(e)[:120]})
    return {"ok": True, "split": len(done), "single": single, "errors": errors, "done": done}


@app.post("/orders/{item_id}/split", dependencies=[Depends(require_key)])
def split_order(item_id: str):
    """Execute a split on Monday for an order that routes to 2+ suppliers (reuses
    order_processing._process_split: makes a part per supplier, prices + attaches each part's PO)."""
    import order_processing as op
    o = _fetch_one_order(item_id)
    if not o:
        raise HTTPException(status_code=404, detail="Order not found")
    sid = (o.get("shopify_id") or "").strip()
    if not sid:
        return {"ok": False, "result": "no Shopify ID — can't split"}
    try:
        lines = ds.fetch_order_lines_with_vendor(sid)
        pc = (ds.fetch_order_shipping(sid) or {}).get("postcode")
        res = routing.route_order(lines, postcode=pc, sku_supplier=_api_sole_feed_supplier)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't route for split: {e}")
    if not res.get("split"):
        return {"ok": False, "result": "this order routes to a single supplier — no split needed",
                "summary": routing.summary(res)}
    try:
        msg = op._process_split(o, res)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Split failed: {e}")
    return {"ok": True, "result": msg, "summary": routing.summary(res)}


@app.get("/orders/{item_id}/split-lines", dependencies=[Depends(require_key)])
def split_lines(item_id: str):
    """The order's lines with a SUGGESTED supplier per line (from routing) — pre-fills the manual
    split picker. The user can reassign, then POST /split-manual."""
    o = _fetch_one_order(item_id)
    if not o:
        raise HTTPException(status_code=404, detail="Order not found")
    sid = (o.get("shopify_id") or "").strip()
    if not sid:
        raise HTTPException(status_code=400, detail="No Shopify ID — can't read lines")
    try:
        lines = ds.fetch_order_lines_with_vendor(sid)
        pc = (ds.fetch_order_shipping(sid) or {}).get("postcode")
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read order lines: {e}")
    out = []
    for ln in lines:
        try:
            r = routing.route_line(ln, area_pc=pc, sku_supplier=_api_sole_feed_supplier)
        except Exception:  # noqa: BLE001
            r = {}
        out.append({"sku": ln.get("sku"), "title": ln.get("title"), "qty": ln.get("qty"),
                    "line_subtotal": ln.get("line_subtotal"), "supplier": (r.get("supplier") or "")})
    return {"lines": out}


class SplitManualIn(BaseModel):
    lines: list[dict]   # [{sku, title, qty, line_subtotal, supplier}] — supplier chosen per line


@app.post("/orders/{item_id}/split-manual", dependencies=[Depends(require_key)])
def split_manual_do(item_id: str, body: SplitManualIn):
    """Create a split from the user's manual line→supplier assignment (reuses _process_split):
    groups the lines by chosen supplier and makes a Monday part per supplier with its own PO."""
    import order_processing as op
    o = _fetch_one_order(item_id)
    if not o:
        raise HTTPException(status_code=404, detail="Order not found")
    routed = []
    for L in (body.lines or []):
        sup = (L.get("supplier") or "").strip()
        if not sup:
            raise HTTPException(status_code=400, detail="Every line needs a supplier assigned")
        qty = L.get("qty")
        try:
            qty = float(qty)
        except (TypeError, ValueError):
            qty = qty
        routed.append({"sku": L.get("sku"), "title": L.get("title"), "qty": qty,
                       "line_subtotal": L.get("line_subtotal"), "supplier": sup, "route": sup,
                       "quote": False, "portal": sup in routing.PORTAL,
                       "branch": None, "branch_email": None})
    groups = {}
    for l in routed:
        groups.setdefault(l["route"], []).append(l)
    if len(groups) < 2:
        return {"ok": False, "result": "assign lines to at least TWO different suppliers to split"}
    res = {"split": True, "groups": groups, "lines": routed, "overall_supplier": None}
    try:
        msg = op._process_split(o, res)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Split failed: {e}")
    return {"ok": True, "result": msg}


def _part_out(p: dict) -> dict:
    items = p.get("items") or ""
    summary = "; ".join(ln.split("|")[0].strip() for ln in items.splitlines() if ln.strip())
    return {"item_id": p.get("item_id"), "name": p.get("name"),
            "supplier": (p.get("supplier") or "") or None, "items": summary[:160]}


@app.get("/orders/{item_id}/siblings", dependencies=[Depends(require_key)])
def order_siblings(item_id: str):
    """The split-part siblings of an order (31824-1, -2, …) for the Merge panel. Empty if not split."""
    import order_processing as op
    try:
        rows = ds.fetch_new_orders()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read orders: {e}")
    o = next((r for r in rows if str(r.get("item_id")) == str(item_id)), None)
    if not o:
        return {"siblings": []}
    sibs = op._split_parts(o, rows)
    return {"siblings": [_part_out(p) for p in sibs]}


class MergeIn(BaseModel):
    part_item_ids: list[str]
    target_supplier: str


@app.post("/orders/merge", dependencies=[Depends(require_key)])
def merge_parts(body: MergeIn):
    """Merge selected split parts into one part fulfilled by target_supplier (reuses
    order_processing._merge_parts: combines lines, regenerates the PO, archives absorbed parts)."""
    import order_processing as op
    if not body.part_item_ids or len(body.part_item_ids) < 2:
        raise HTTPException(status_code=400, detail="Pick at least two parts to merge")
    try:
        rows = ds.fetch_new_orders()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read orders: {e}")
    by_id = {str(r.get("item_id")): r for r in rows}
    selected = [by_id[i] for i in body.part_item_ids if i in by_id]
    if len(selected) < 2:
        raise HTTPException(status_code=404, detail="Couldn't find the selected parts")
    all_sibs = op._split_parts(selected[0], rows)
    try:
        msg = op._merge_parts(selected, body.target_supplier, all_sibs)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Merge failed: {e}")
    return {"ok": True, "result": msg}


# ---- Statement reconciliation (Phase A: upload a statement → match against QuickBooks) -----------
@app.get("/recon/status", dependencies=[Depends(require_statements_key)])
def recon_status():
    """Is QuickBooks connected, and which company — shown at the top of the recon screen."""
    try:
        connected = bool(ds.qbo_is_connected())
    except Exception:  # noqa: BLE001
        connected = False
    company = None
    if connected:
        try:
            company = ds.qbo_company_name()
        except Exception:  # noqa: BLE001
            company = None
    return {"qbo_connected": connected, "company": company}


@app.get("/recon/qbo-connect-url", dependencies=[Depends(require_statements_key)])
def recon_qbo_connect_url():
    """The QuickBooks OAuth URL so the user can (re)connect QuickBooks straight from the hub. The
    OAuth completes on the registered redirect (the Streamlit app) and the token is stored in the
    SHARED store (Monday), so the hub sees it connected right after. Read-only consent."""
    import secrets as _secrets
    try:
        url = ds.qbo_auth_url(_secrets.token_urlsafe(24))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't build the QuickBooks connect link: {e}")
    return {"url": url}


def _enrich_num(v):
    if v in (None, ""):
        return None
    t = _re.sub(r"[^0-9.\-]", "", str(v))
    try:
        return float(t) if t not in ("", "-", ".", "-.") else None
    except ValueError:
        return None


def _inv_core(s) -> str:
    """Digit core of an invoice number for loose matching within one supplier: a leading branch
    prefix like '01/' (LPD stores '01/1875624', the statement shows '1875624') is dropped FIRST, then
    the remaining digits with leading zeros dropped — so '019780', 'PSI-019780', '19780' all key to
    '19780', and '01/1875624' keys to '1875624' (not '11875624')."""
    s = _re.sub(r"^\s*\d{1,3}\s*/\s*", "", str(s or ""))   # strip an 'NN/' branch prefix
    d = _re.sub(r"\D", "", s)
    return d.lstrip("0") or d


def _inv_name_candidates(num) -> list:
    """Exact-name forms to look up on Monday for a statement invoice number. Covers leading zeros and
    the 'PSI-' prefix Carron stores on Monday but omits from its statement."""
    s = str(num).strip()
    base = {s, s.lstrip("0")}
    digits = _re.sub(r"\D", "", s)
    if digits:
        base.update({digits, digits.lstrip("0")})
    out = set()
    for b in base:
        if not b:
            continue
        out.update({b, "PSI-" + b, "PSI" + b})
    return [x for x in out if x]


def _statement_monday_enrich(invoice_numbers: list) -> dict:
    """For each statement invoice number, look up its subitem on the Monday invoices board (batched)
    → {invoice_no: {monday_status, order_no (incl. -1/-2 split suffix), is_split, margin}}. order_no
    comes from the PARENT order item name; margin from the parent's sell/cost. Matching is by the
    invoice's DIGIT CORE, so a Monday name that carries a supplier prefix/leading zeros the statement
    omits (e.g. Carron 'PSI-019780' vs statement '019780') still matches — otherwise an invoice that
    IS on Monday was wrongly treated as missing and chased from the supplier."""
    nums = [str(n).strip() for n in (invoice_numbers or []) if str(n).strip()]
    if not nums:
        return {}
    # core → the original statement number (unique per supplier), plus every name form to look up.
    core_to_num, all_cands = {}, []
    for n in nums:
        core_to_num.setdefault(_inv_core(n), n)
        all_cands.extend(_inv_name_candidates(n))
    all_cands = list(dict.fromkeys(all_cands))
    _ITEM_F = ('items{id name column_values(ids:["status7__1"]){id text} '
               'parent_item{id name column_values(ids:["text_mkv6z0nt","numbers48","numbers6","formula_mkn9918j"])'
               '{id text ... on FormulaValue { display_value }}}}')
    q = ('query($b:ID!,$vals:[String]!){items_page_by_column_values(board_id:$b,limit:500,'
         'columns:[{column_id:"name",column_values:$vals}]){' + _ITEM_F + '}}')
    out = {}
    tok = ds.get_token()
    for i in range(0, len(all_cands), 100):
        chunk = all_cands[i:i + 100]
        try:
            data = ds._monday_gql(q, {"b": str(ds.SUBITEMS_BOARD_ID), "vals": chunk}, tok)
        except Exception:  # noqa: BLE001
            continue
        for it in (((data.get("items_page_by_column_values") or {}).get("items")) or []):
            stmt_num = core_to_num.get(_inv_core(it.get("name")))
            if stmt_num and stmt_num not in out:
                out[stmt_num] = _enrich_row(it)
    # Fallback for invoices whose Monday name carries a branch PREFIX the statement omits (LPD stores
    # '01/1875624', the statement shows '1875624'): the exact-name batch can't guess the prefix, so look
    # each still-missing one up by name CONTAINS its digit core, then verify the core matches.
    missing = [n for n in nums if n not in out]
    if missing:
        cq = ('query($b:[ID!],$v:CompareValue!){boards(ids:$b){items_page(limit:50,query_params:{rules:['
              '{column_id:"name",compare_value:$v,operator:contains_text}]}){' + _ITEM_F + '}}}')
        for n in missing[:80]:
            core = _inv_core(n)
            if len(core) < 5:                 # too short → a 'contains' match would be unreliable
                continue
            try:
                data = ds._monday_gql(cq, {"b": [str(ds.SUBITEMS_BOARD_ID)], "v": core}, tok)
            except Exception:  # noqa: BLE001
                continue
            page = (((data.get("boards") or [{}])[0]).get("items_page")) or {}
            for it in (page.get("items") or []):
                if _inv_core(it.get("name")) == core:
                    out[n] = _enrich_row(it)
                    break
    return out


def _enrich_row(it) -> dict:
    """Parse one Monday invoice subitem into the recon enrichment shape {monday_status, order_no,
    is_split, margin, sub_id, order_item_id}. Live margin uses the SAME formula column (formula_mkn9918j)
    the invoice checker reads, falling back to the £-to-us / £-to-supplier calc."""
    cvs = {c["id"]: (c.get("text") or "") for c in (it.get("column_values") or [])}
    parent = it.get("parent_item") or {}
    pcols = parent.get("column_values") or []
    pcv = {c["id"]: (c.get("text") or "") for c in pcols}
    margin = None
    for c in pcols:
        if c.get("id") == "formula_mkn9918j":
            mm = _re.search(r"-?\d+(?:\.\d+)?", c.get("display_value") or "")
            margin = float(mm.group()) if mm else None
    if margin is None:
        sell, cost = _enrich_num(pcv.get("numbers48")), _enrich_num(pcv.get("numbers6"))
        margin = round((sell - cost) / sell * 100, 1) if (sell and cost is not None and sell > 0) else None
    pname = (parent.get("name") or "").strip()
    return {"monday_status": cvs.get("status7__1") or "",
            "order_no": pname or (pcv.get("text_mkv6z0nt") or ""),
            "is_split": bool(_re.search(r"-\d+$", pname)),
            "margin": margin, "sub_id": it.get("id"), "order_item_id": parent.get("id")}


def _recon_from_bytes(by: bytes, filename: str, supplier: str = "") -> dict:
    """Parse an uploaded statement, reconcile it against QuickBooks, enrich with Monday and save the
    snapshot. The synchronous core of the upload flow — run in a BACKGROUND thread, because a big
    statement (e.g. a 130-line Travis Perkins one) takes longer than a request can wait, so doing it
    inline made the browser time out with 'Failed to fetch'. Returns the recon result dict."""
    import recon_core
    name = (filename or "").lower()
    try:
        if name.endswith(".pdf"):
            stmt = ds.read_statement_pdf(pdf_bytes=by)
        elif name.endswith((".xlsx", ".xlsm", ".xls")):
            stmt = ds.read_statement_pdf(text=ds.statement_xlsx_to_text(by))
        else:
            stmt = ds.read_statement_pdf(text=by.decode("utf-8", "ignore"))
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Couldn't read the statement: {e}")
    sup = (supplier or "").strip() or (stmt.get("supplier") or "")
    # Resolve the QuickBooks vendor: learned mapping first, then auto-match by name.
    vid = vname = None
    try:
        mp = (ds.qbo_vendor_map_load() or {}).get(recon_core.norm_code(sup))
    except Exception:  # noqa: BLE001
        mp = None
    if mp:
        vid, vname = mp.get("id"), mp.get("name")
    if not vid:
        try:
            auto = ds.qbo_find_vendor(sup)
        except Exception:  # noqa: BLE001
            auto = None
        if auto:
            vid, vname = auto.get("id"), auto.get("name")
    if not vid:
        # A disconnected QuickBooks makes the vendor lookup fail for EVERY supplier — so don't blame the
        # supplier name. Check the connection and give the real, actionable message.
        try:
            connected = bool(ds.qbo_is_connected())
        except Exception:  # noqa: BLE001
            connected = False
        if not connected:
            return {"ok": False, "qb_disconnected": True, "supplier": sup,
                    "statement_date": stmt.get("statement_date"), "balance": stmt.get("balance"),
                    "detail": "QuickBooks is disconnected — reconnect it (top of this page), then try again."}
        return {"ok": False, "need_vendor": True, "supplier": sup,
                "statement_date": stmt.get("statement_date"), "balance": stmt.get("balance"),
                "detail": f"No QuickBooks vendor match for “{sup}”. Map it in the live app for now "
                          "(we'll add vendor-picking here in Phase B)."}
    if vname:
        sup = vname                         # the QuickBooks vendor name is the authoritative payee
    try:
        bills = ds.qbo_vendor_bills(vid)
        try:
            paymap = ds.qbo_vendor_payments(vid)
        except Exception:  # noqa: BLE001
            paymap = {}
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Couldn't read QuickBooks bills: {e}")
    rec = recon_core.reconcile(stmt, bills, paymap, sup)
    # Enrich each row with Monday: stage, the parent order no (with any -1/-2 split), and margin.
    try:
        enrich = _statement_monday_enrich([r.get("invoice") for r in (rec.get("rows") or [])])
        for r in (rec.get("rows") or []):
            e = enrich.get(str(r.get("invoice") or "").strip())
            if e:
                r.update(monday_status=e.get("monday_status"), order_no=e.get("order_no"),
                         is_split=e.get("is_split"), margin=e.get("margin"),
                         sub_id=e.get("sub_id"), order_item_id=e.get("order_item_id"))
    except Exception:  # noqa: BLE001
        pass
    rec.update(ok=True, supplier=sup, vendor_id=vid, vendor_name=vname,
               statement_date=stmt.get("statement_date"), balance=stmt.get("balance"),
               filename=filename)
    # Flag any credit notes already used on a previous remittance so they aren't double-applied.
    try:
        rec["credits"] = ds.applied_credits_annotate(vid, rec.get("credits") or [])
    except Exception:  # noqa: BLE001
        pass
    # Persist the latest reconciliation for this supplier (one per vendor; Supabase + Monday blob) —
    # but NEVER save an empty parse (no rows/pay lines/credits): that's an unreadable statement, and
    # clobbering a good snapshot loses data (how a bad Travis Perkins .xlsx wiped the Eurocell one).
    if rec.get("rows") or rec.get("pay_lines") or rec.get("credits"):
        try:
            snap = dict(rec)
            snap["vid"] = vid
            snap["saved_at"] = _dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M")
            ds.recon_save(f"v{vid}", snap)
        except Exception:  # noqa: BLE001
            pass
    return rec


@app.post("/recon", dependencies=[Depends(require_statements_key)])
async def recon(file: UploadFile = File(...), supplier: str = Form(default="")):
    """Upload a supplier statement and reconcile it IN THE BACKGROUND, returning a job id straight away
    so the browser never waits (a big statement finished inline would time out → 'Failed to fetch').
    Poll /recon/upload-status?job=<id> for the result."""
    import threading
    import uuid
    by = await file.read()
    fname = file.filename or "statement"
    sup = supplier or ""
    job = uuid.uuid4().hex[:12]
    _save_status(f"recon_upload_{job}", {"pending": True, "filename": fname})

    def _work():
        try:
            rec = _recon_from_bytes(by, fname, sup)
            _save_status(f"recon_upload_{job}", {"pending": False, "ok": bool(rec.get("ok", True)),
                                                 "result": rec, "filename": fname})
        except Exception as e:  # noqa: BLE001
            _save_status(f"recon_upload_{job}", {"pending": False, "ok": False,
                                                 "error": f"Couldn't reconcile: {str(e)[:300]}",
                                                 "filename": fname})

    threading.Thread(target=_work, name=f"recon-upload-{job}", daemon=True).start()
    return {"ok": True, "pending": True, "job": job}


@app.get("/recon/upload-status", dependencies=[Depends(require_statements_key)])
def recon_upload_status(job: str):
    """Poll a background upload-reconcile job (POST /recon). {pending:true} while running; then
    {pending:false, ok, result} on success or {pending:false, ok:false, error} on failure."""
    return _get_status(f"recon_upload_{(job or '').strip()}") or {"pending": True}


def _stmt_from_snap(snap: dict) -> dict:
    """Rebuild the parsed-statement shape recon_core.reconcile() expects from a SAVED snapshot's
    rows + credits, so a refresh can re-match the whole statement against live QuickBooks (and pick
    up invoices approved SINCE the statement was saved) instead of only pruning the old pay-list."""
    lines = []
    for r in (snap.get("rows") or []):
        inv = str(r.get("invoice") or "").strip()
        if not inv:
            continue
        lines.append({"type": "invoice", "invoice_no": inv, "amount": r.get("amount"),
                      "unpaid": r.get("unpaid"), "date": r.get("inv_date"),
                      "due_date": r.get("due_date"), "order_ref": r.get("order")})
    for c in (snap.get("credits") or []):
        lines.append({"type": "credit", "invoice_no": c.get("ref"), "amount": c.get("amount"),
                      "date": c.get("date")})
    return {"lines": lines, "balance": snap.get("stmt_total")}


def _refresh_recon(snap: dict, vid: str, supplier: str, with_paymap: bool = False) -> dict | None:
    """Re-reconcile a saved snapshot against LIVE QuickBooks bills. Returns recon_core.reconcile()'s
    result (rows, pay_lines, to_pay, n_pay/n_paid/n_missing, credits) or None if QB can't be read or
    the snapshot has no usable rows."""
    import recon_core
    if not vid or not (snap.get("rows")):
        return None
    # Vendor-recovery: if this snapshot's vendor id doesn't actually hold the statement's bills (a
    # DUPLICATE QuickBooks vendor — e.g. two "MB Decor", bills under one, the recon reading the other,
    # so everything shows "not in QuickBooks"), find the vendor the invoice numbers really live under
    # and use it. Only switches on a DIFFERENT vendor that confidently (2+ hits) holds them.
    fix = None
    try:
        docs = [r.get("invoice") for r in (snap.get("rows") or []) if r.get("invoice")]
        probe = ds.qbo_vendor_for_docnumbers(docs) if docs else None
        if probe and probe.get("vid") and str(probe["vid"]) != str(vid) and probe.get("hits", 0) >= 2:
            vid, fix = str(probe["vid"]), probe
    except Exception:  # noqa: BLE001
        pass
    try:
        bills = ds.qbo_vendor_bills(vid)
    except Exception:  # noqa: BLE001
        return None
    paymap = {}
    if with_paymap:
        try:
            paymap = ds.qbo_vendor_payments(vid)
        except Exception:  # noqa: BLE001
            paymap = {}
    res = recon_core.reconcile(_stmt_from_snap(snap), bills, paymap, supplier)
    if fix:
        res["vid_fix"] = {"vid": fix["vid"], "name": fix.get("name")}
    return res


@app.get("/recon/saved", dependencies=[Depends(require_statements_key)])
def recon_saved(live: int = 0):
    """The latest saved reconciliation per supplier. FAST by default — reads the stored summaries and
    does NOT call QuickBooks (so the list loads instantly however many suppliers there are). Pass
    live=1 to re-check each against QuickBooks for the current unpaid total (slower). Open one with
    /recon/open."""
    try:
        allsnaps = ds.recon_load_all() or {}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't load saved reconciliations: {e}")
    out = []
    for key, snap in allsnaps.items():
        vid = str(snap.get("vid") or "")
        pay_lines = snap.get("pay_lines") or []
        to_pay = snap.get("to_pay") or 0
        n_out = snap.get("n_pay") or 0
        settled = False
        if live:
            try:
                # Full re-reconcile against live QB (not just pruning the saved pay-list) so invoices
                # approved SINCE the statement was saved join the to-pay total — the old prune could
                # only ever shrink it, which is why a supplier stayed "stuck" on its original count.
                sup = snap.get("vendor_name") or snap.get("supplier") or ""
                res = _refresh_recon(snap, vid, sup)
                if res is not None:
                    to_pay = res.get("to_pay") or 0
                    n_out = res.get("n_pay") or 0
                    settled = n_out == 0                 # all paid now — but KEEP it (don't auto-delete)
                elif pay_lines:                          # no rows to re-reconcile → fall back to prune
                    bills = ds.qbo_vendor_bills(vid)
                    open_ids = {str(b["id"]) for b in bills if not b.get("paid")}
                    outstanding = [pl for pl in pay_lines if str(pl.get("bill_id")) in open_ids]
                    to_pay = round(sum(float(pl.get("amt") or 0) for pl in outstanding), 2)
                    n_out = len(outstanding)
                    settled = not outstanding
            except Exception:  # noqa: BLE001 — if QB can't be read, keep the snapshot as-is
                pass
        if not pay_lines and (snap.get("n_pay") or 0) == 0:
            settled = True                               # nothing outstanding — still KEEP it, just flag it
        # NB: we no longer auto-delete saved reconciliations on load (that was making them "disappear").
        # They stay until Daniela removes one with the Remove button (POST /recon/dismiss).
        out.append({"key": key, "vid": vid,
                    "supplier": snap.get("vendor_name") or snap.get("supplier"),
                    "statement_date": snap.get("statement_date"), "saved_at": snap.get("saved_at"),
                    "to_pay": to_pay, "n_pay": n_out, "n_missing": snap.get("n_missing") or 0,
                    "settled": settled})
    # Newest first, then push settled ones to the bottom (stable sort keeps the date order within each).
    out.sort(key=lambda s: str(s.get("saved_at") or ""), reverse=True)
    out.sort(key=lambda s: 1 if s.get("settled") else 0)
    return {"saved": out}


class DismissIn(BaseModel):
    key: str
    vid: str | None = None


@app.post("/recon/dismiss", dependencies=[Depends(require_statements_key)])
def recon_dismiss(body: DismissIn):
    """Manually remove a saved reconciliation from the list (replaces the old auto-delete-on-load)."""
    try:
        ds.recon_delete(body.key, vid=body.vid)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't remove it: {e}")
    return {"ok": True}


def _norm_recon_row(r: dict) -> dict:
    """Bring a stored reconciliation row up to the current shape. Older snapshots stored rows under
    legacy keys (inv/amt/date/order_ref), which render as empty in the new table — map them here so
    reopened statements always show real data."""
    if not isinstance(r, dict):
        return {}
    if r.get("invoice"):
        return r                                             # already current shape
    amt = r.get("amount") if r.get("amount") is not None else r.get("amt")
    unpaid = r.get("unpaid")
    if unpaid is None:
        unpaid = r.get("balance") if r.get("balance") is not None else amt
    return {
        "invoice": r.get("invoice") or r.get("inv") or "",
        "order": r.get("order") or r.get("order_ref") or "",
        "order_no": r.get("order_no"),
        "inv_date": r.get("inv_date") or r.get("date") or "",
        "amount": amt,
        "unpaid": unpaid,
        "due_date": r.get("due_date") or r.get("stmt_due") or "",
        "paid_ref": r.get("paid_ref") or "",
        "status": r.get("status") or "",
        "overdue": r.get("overdue", False),
        "monday_status": r.get("monday_status"),
        "is_split": r.get("is_split"),
        "margin": r.get("margin"),
    }


@app.get("/recon/open", dependencies=[Depends(require_statements_key)])
def recon_open(key: str, refresh: int = 0):
    """Return a saved reconciliation's full snapshot (rows etc.) so it can be reopened without
    re-uploading the statement. Legacy snapshots are normalised; if their rows are unrecoverable the
    table is rebuilt from the still-valid pay_lines so a reopened statement never shows empty rows."""
    try:
        snap = (ds.recon_load_all() or {}).get(key)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't load the reconciliation: {e}")
    if not snap:
        raise HTTPException(status_code=404, detail="Saved reconciliation not found")
    snap = dict(snap)
    rows = [_norm_recon_row(r) for r in (snap.get("rows") or [])]
    rows = [r for r in rows if r]
    pay_lines = snap.get("pay_lines") or []
    if pay_lines and not any((r.get("invoice") or "").strip() for r in rows):
        # Rows are old/blank but the pay list is good → rebuild the outstanding rows from it.
        rebuilt = []
        for pl in pay_lines:
            inv = str(pl.get("inv") or "").strip()
            if not inv:
                continue
            rebuilt.append({
                "invoice": inv, "order": pl.get("order") or "",
                "inv_date": pl.get("inv_date") or "", "amount": pl.get("amt"),
                "unpaid": pl.get("amt"), "due_date": pl.get("due_date") or "",
                "paid_ref": "", "status": "ready", "overdue": pl.get("overdue", False),
            })
        try:                                                  # re-enrich with Monday stage/order/margin
            enrich = _statement_monday_enrich([r["invoice"] for r in rebuilt])
            for r in rebuilt:
                e = enrich.get(r["invoice"])
                if e:
                    r.update(monday_status=e.get("monday_status"), order_no=e.get("order_no"),
                             is_split=e.get("is_split"), margin=e.get("margin"),
                             sub_id=e.get("sub_id"), order_item_id=e.get("order_item_id"))
        except Exception:  # noqa: BLE001
            pass
        rows = rebuilt
    # Recompute overdue live from the invoice date — a stored flag goes stale as months pass, and
    # older snapshots never had it, which is why the overdue tag was missing on reopen.
    import recon_core
    for r in rows:
        r["overdue"] = recon_core.is_overdue(r.get("inv_date"))
    for pl in pay_lines:
        pl["overdue"] = recon_core.is_overdue(pl.get("inv_date"))
    vid = str(snap.get("vid") or "")
    supplier = snap.get("vendor_name") or snap.get("supplier") or ""
    # Opening is INSTANT by default — it shows the saved snapshot as-is (keeping its ready-to-pay
    # list). The live QuickBooks re-check + Monday re-enrich (slow, and it filters the pay list down
    # to still-open QB bills) only runs on an explicit Refresh (?refresh=1), via the ↻ Refresh button.
    if refresh and vid:
        # Reflect LIVE QuickBooks by RE-RECONCILING the whole statement against current bills — not
        # just pruning the saved pay-list. This is what lets invoices approved SINCE the statement was
        # saved (they were 'missing' then, now they're QB bills) move to 'ready' and JOIN the to-pay
        # list. The old code only ever removed now-paid lines, so newly-approved ones never appeared
        # and a supplier stayed "stuck" on its original to-pay count.
        try:
            res = _refresh_recon(dict(snap, rows=rows), vid, supplier, with_paymap=True)
            if res is not None:
                rows = res.get("rows") or rows
                pay_lines = res.get("pay_lines") or []
                snap["to_pay"] = res.get("to_pay")
                snap["n_pay"] = res.get("n_pay")
                snap["n_paid"] = res.get("n_paid")
                snap["n_missing"] = res.get("n_missing")
                # Vendor-recovery kicked in: the bills actually live under a different QB vendor, so
                # re-point this statement to it (fixes the display AND lets the pay flow use the right
                # vendor). vid is used below for credits + the save.
                fix = res.get("vid_fix")
                if fix and fix.get("vid"):
                    vid = str(fix["vid"])
                    snap["vid"] = vid
                    if fix.get("name"):
                        snap["vendor_name"] = fix["name"]
        except Exception:  # noqa: BLE001 — if QB can't be read, keep the snapshot as-is
            pass
    if refresh:
        # Re-enrich Monday stage/order/margin so older snapshots pick up matching fixes. Runs on ANY
        # refresh — NOT gated on a QuickBooks vendor id — because Monday matching needs only the invoice
        # numbers. LPD has no QB vendor, so the old `and vid` gate meant Refresh never re-matched its
        # statement to Monday and it stayed stuck showing every invoice as 'not on Monday'.
        try:
            enrich = _statement_monday_enrich([r.get("invoice") for r in rows])
            for r in rows:
                e = enrich.get(str(r.get("invoice") or "").strip())
                if e:
                    r.update(monday_status=e.get("monday_status"), order_no=e.get("order_no"),
                             is_split=e.get("is_split"), margin=e.get("margin"),
                             sub_id=e.get("sub_id"), order_item_id=e.get("order_item_id"))
        except Exception:  # noqa: BLE001
            pass
    snap["rows"] = rows
    snap["pay_lines"] = pay_lines
    # Flag credit notes that have already been used on a remittance so they aren't offered again.
    try:
        snap["credits"] = ds.applied_credits_annotate(vid, snap.get("credits") or [])
    except Exception:  # noqa: BLE001
        pass
    if refresh:
        # PERSIST the refreshed snapshot so navigating away and reopening shows the re-matched result.
        # A plain open is instant and reads the saved snapshot — without saving here, every refresh was
        # thrown away and the stale 'nothing on Monday' came straight back on reopen.
        try:
            ds.recon_save(key, snap)
        except Exception:  # noqa: BLE001
            pass
    return snap


# ---- Phase B: pay the bills in QuickBooks + draft the remittance -------------------------------
_ACCOUNTS_MAILBOX = "accounts@tradesuperstoreonline.co.uk"
_TSO_ORANGE_API = "#ED6A1C"


def _esc(s) -> str:
    import html as _html
    return _html.escape(str(s if s is not None else ""))


def _clean_reason(reason) -> str:
    """Strip any internal tool name from a discrepancy reason — the supplier must never see it."""
    r = str(reason or "").strip()
    r = _re.sub(r"(?im)^\s*tradehub\b\s*[:\-–]?\s*", "", r)   # leading "TradeHub:" prefix
    r = _re.sub(r"(?i)\btradehub\b\s*[:\-–]?\s*", "", r)       # any stray mention
    return r.strip()


def _reason_box(reason) -> str:
    """Highlighted box showing the (cleaned) discrepancy detail, line breaks preserved."""
    txt = _esc(_clean_reason(reason)).replace("\n", "<br>") or "(see the attached/original invoice)"
    return (f'<div style="margin:12px 0;padding:12px 14px;background:#fff6ef;border-left:4px solid '
            f'{_TSO_ORANGE_API};border-radius:4px">{txt}</div>')


def _p(text: str) -> str:
    return f'<p style="margin:0 0 12px">{text}</p>'


@app.get("/recon/bank-accounts", dependencies=[Depends(require_statements_key)])
def recon_bank_accounts():
    """QuickBooks bank accounts for the 'pay from' picker."""
    try:
        return {"accounts": ds.qbo_bank_accounts()}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read QuickBooks bank accounts: {e}")


@app.get("/recon/vendors", dependencies=[Depends(require_statements_key)])
def recon_vendors():
    """Active QuickBooks vendors for the statement-recon supplier picker — so the supplier is SELECTED
    (and matches QB exactly) instead of typed into a free-text box."""
    try:
        return {"vendors": ds.qbo_list_vendors()}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read QuickBooks vendors: {e}")


class AutoCfgIn(BaseModel):
    auto_enabled: bool | None = None
    interval_min: int | None = None
    folder: str | None = None


class ExcludeIn(BaseModel):
    vid: str = ""
    supplier: str = ""


def _statement_cfg():
    import supabase_db
    import statement_recon
    if not supabase_db.configured():
        return None, None, None
    return supabase_db, statement_recon, (supabase_db.config_get(statement_recon.CONFIG_KEY) or {})


@app.post("/recon/exclude", dependencies=[Depends(require_statements_key)])
def recon_exclude(body: ExcludeIn):
    """Add a supplier to the never-reconcile skip-list (by QuickBooks vendor id) AND remove its saved
    reconciliation now. The auto-reconcile then skips any statement from this vendor."""
    vid = str(body.vid or "").strip()
    if not vid:
        return {"ok": False, "detail": "vendor id required"}
    sdb, sr, cfg = _statement_cfg()
    if not sdb:
        raise HTTPException(status_code=503, detail="Config store not available.")
    excl = [e for e in (cfg.get("excluded") or []) if str(e.get("vid")) != vid]
    excl.append({"vid": vid, "name": (body.supplier or "").strip()})
    cfg["excluded"] = excl
    sdb.config_set(sr.CONFIG_KEY, cfg)
    try:
        ds.recon_delete(f"v{vid}", vid=vid)      # drop its saved reconciliation from the list now
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "excluded": excl}


class ChaseIn(BaseModel):
    supplier: str = ""
    email: str = ""
    reason: str = "missing"      # "missing" (no statement) | "stale" (last one too old)
    last_date: str = ""


@app.post("/recon/chase-statement", dependencies=[Depends(require_statements_key)])
def recon_chase_statement(body: ChaseIn):
    """Email a supplier asking for their latest statement of account — for suppliers we have no
    statement from, or whose last statement is too old. SENT DIRECT from Accounts and saved to Sent
    (Mail.Send, Daniela 2026-11-11); falls back to a Drafts copy only if the send fails. Looks up the
    supplier's accounts email if one isn't passed."""
    import recon_core
    sup = (body.supplier or "").strip()
    email = (body.email or "").strip()
    if not email and sup:
        try:
            email = (ds.list_supplier_emails() or {}).get(recon_core.norm_code(sup)) or ""
        except Exception:  # noqa: BLE001
            email = ""
    if body.reason == "stale" and (body.last_date or "").strip():
        ask = (f"Our most recent statement of account from you is dated {body.last_date}. Please could "
               "you send us your latest statement so we can reconcile it and schedule payment?")
    else:
        ask = ("Please could you send us your latest statement of account? We don't have a recent one "
               "on file, and we reconcile supplier statements before scheduling payment.")
    body_txt = f"Hi,\n\n{ask}\n\nMany thanks,\nDaniela Ivanova\nTrade Superstore Online"
    body_html = _p("Hi,") + _p(_esc(ask)) + _p("Many thanks.")
    subject = "Statement of account request — Trade Superstore Online"
    sent, draft_link = False, None
    if email:
        try:
            # Mail.Send: statement chase-ups SEND DIRECT (house style + signature) + save to Sent —
            # fall back to a Drafts copy only if the send fails.
            ds.send_supplier_message(_ACCOUNTS_MAILBOX, email, subject, body_html)
            sent = True
        except Exception:  # noqa: BLE001
            try:
                draft_link = ds.send_supplier_message(_ACCOUNTS_MAILBOX, email, subject, body_html, draft=True)
            except Exception:  # noqa: BLE001
                draft_link = None
    return {"ok": True, "sent": sent, "draft_link": draft_link, "email": email, "supplier": sup,
            "subject": subject, "body": body_txt}


@app.post("/recon/unexclude", dependencies=[Depends(require_statements_key)])
def recon_unexclude(body: ExcludeIn):
    """Remove a supplier from the never-reconcile skip-list (allow it again)."""
    vid = str(body.vid or "").strip()
    sdb, sr, cfg = _statement_cfg()
    if not sdb:
        raise HTTPException(status_code=503, detail="Config store not available.")
    cfg["excluded"] = [e for e in (cfg.get("excluded") or []) if str(e.get("vid")) != vid]
    sdb.config_set(sr.CONFIG_KEY, cfg)
    return {"ok": True, "excluded": cfg["excluded"]}


@app.post("/recon/auto-run", dependencies=[Depends(require_statements_key)])
def recon_auto_run(dry_run: bool = False, force: bool = False):
    """Reconcile ALL statements sitting in the Outlook statements folder now, in the background (so the
    request returns straight away). Saves each as its vendor's latest snapshot and archives the email.
    Poll /recon/auto-status for progress/result."""
    import threading
    import statement_recon

    def _work():
        try:
            import supabase_db
            if supabase_db.configured():
                supabase_db.config_set(statement_recon.STATUS_KEY, {
                    "running": True, "reason": "manual",
                    "at": _dt.datetime.now(_dt.timezone.utc).isoformat()})
        except Exception:  # noqa: BLE001
            pass
        try:
            statement_recon.run_auto(dry_run=dry_run, force=force)   # writes its own final status
        except Exception as e:  # noqa: BLE001 — guarantee a terminal status so the UI never hangs
            try:
                import supabase_db
                if supabase_db.configured():
                    supabase_db.config_set(statement_recon.STATUS_KEY, {
                        "running": False, "ok": False, "error": str(e)[:200], "reason": "manual",
                        "at": _dt.datetime.now(_dt.timezone.utc).isoformat()})
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=_work, daemon=True).start()
    return {"ok": True, "started": True}


@app.get("/recon/coverage", dependencies=[Depends(require_statements_key)])
def recon_coverage():
    """Statement coverage: the saved reconciliations (one per supplier) + the full supplier list from
    the Suppliers board, so the UI can show who's been reconciled recently and who's missing a
    statement. Also flags snapshots older than ~35 days as stale (statement overdue)."""
    import recon_core
    try:
        snaps = ds.recon_load_all() or {}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't load saved reconciliations: {e}")
    today = _dt.date.today()
    saved = []
    for k, s in snaps.items():
        sa = (s.get("saved_at") or "")[:10]
        stale = False
        try:
            if sa:
                stale = (today - _dt.date.fromisoformat(sa)).days > 35
        except Exception:  # noqa: BLE001
            stale = False
        saved.append({"supplier": s.get("vendor_name") or s.get("supplier") or k, "vid": s.get("vid"),
                      "saved_at": s.get("saved_at"), "statement_date": s.get("statement_date"),
                      "n_pay": s.get("n_pay"), "to_pay": s.get("to_pay"),
                      "n_missing": s.get("n_missing"), "stale": stale})
    saved.sort(key=lambda x: str(x.get("saved_at") or ""), reverse=True)
    try:
        suppliers = ds.list_supplier_names()
    except Exception:  # noqa: BLE001
        suppliers = []
    # How many statements are sitting in the folder waiting to be reconciled (new/unprocessed) — a
    # prompt to hit "Reconcile all now". Reconciled ones are archived out, so this = what's new.
    waiting = None
    try:
        import statement_recon
        import supabase_db
        cfg = (supabase_db.config_get(statement_recon.CONFIG_KEY) if supabase_db.configured() else None) or {}
        mailbox = cfg.get("mailbox") or statement_recon.STATEMENTS_MAILBOX
        folder = cfg.get("folder") or statement_recon.STATEMENTS_FOLDER
        fid = ds.find_or_create_mail_folder(mailbox, folder, create=False)
        if fid:
            waiting = len(ds.list_folder_invoice_messages(mailbox, fid, limit=50))
    except Exception:  # noqa: BLE001
        waiting = None
    excluded = []
    try:
        import statement_recon
        import supabase_db
        cfg2 = (supabase_db.config_get(statement_recon.CONFIG_KEY) if supabase_db.configured() else None) or {}
        excluded = cfg2.get("excluded") or []
    except Exception:  # noqa: BLE001
        excluded = []
    try:
        emails = ds.list_supplier_emails()
    except Exception:  # noqa: BLE001
        emails = {}
    return {"saved": saved, "suppliers": suppliers, "folder_waiting": waiting,
            "excluded": excluded, "emails": emails}


@app.get("/recon/auto-status", dependencies=[Depends(require_statements_key)])
def recon_auto_status():
    """Latest statement auto-reconcile result (manual or the daily auto run) + the auto config."""
    import statement_recon
    try:
        import supabase_db
        ok = supabase_db.configured()
        st = (supabase_db.config_get(statement_recon.STATUS_KEY) if ok else None) or {}
        cfg = (supabase_db.config_get(statement_recon.CONFIG_KEY) if ok else None) or {}
    except Exception:  # noqa: BLE001
        st, cfg = {}, {}
    return {"status": st, "auto_enabled": cfg.get("auto_enabled", True),
            "interval_min": int(cfg.get("interval_min") or 1440),
            "folder": cfg.get("folder") or statement_recon.STATEMENTS_FOLDER}


@app.post("/recon/auto-config", dependencies=[Depends(require_statements_key)])
def recon_auto_config(body: AutoCfgIn):
    """Turn the daily statement auto-reconcile on/off, set its interval (1440 = once a day) and the
    Outlook folder it scans."""
    import statement_recon
    try:
        import supabase_db
        if not supabase_db.configured():
            raise HTTPException(status_code=503, detail="Config store not available.")
        cur = supabase_db.config_get(statement_recon.CONFIG_KEY) or {}
        if body.auto_enabled is not None:
            cur["auto_enabled"] = bool(body.auto_enabled)
        if body.interval_min is not None:
            cur["interval_min"] = max(60, int(body.interval_min))
        if body.folder is not None and body.folder.strip():
            cur["folder"] = body.folder.strip()
        supabase_db.config_set(statement_recon.CONFIG_KEY, cur)
        return {"ok": True, "auto_enabled": cur.get("auto_enabled", True),
                "interval_min": int(cur.get("interval_min") or 1440),
                "folder": cur.get("folder") or statement_recon.STATEMENTS_FOLDER}
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't save: {e}")


class PayIn(BaseModel):
    vendor_id: str
    bank_id: str
    ref: str = ""
    lines: list[dict]   # [{bill_id, amount}]
    supplier: str = ""  # vendor name, for the payments log (QB vendor_id is kept too)
    credits: list[dict] = []  # credit notes netted off this payment — marked used only now (on pay)


@app.post("/recon/pay", dependencies=[Depends(require_statements_key)])
def recon_pay(body: PayIn):
    """Record a QuickBooks bill payment that settles the selected bills (marks them paid). FINANCIAL
    WRITE — the front-end confirms first. The money is still moved via the bank separately; this only
    records it in QuickBooks. Credit notes can't be applied via the API — handled in QB by hand."""
    lines = [{"bill_id": str(l.get("bill_id")), "amount": float(l.get("amount") or 0)}
             for l in (body.lines or []) if l.get("bill_id")]
    if not lines:
        return {"ok": False, "detail": "no bills selected to pay"}
    # Re-check every bill against LIVE QuickBooks before paying. A reopened/old statement can carry
    # bills that are already paid or whose balance has changed — QuickBooks rejects a BillPayment
    # that links a closed bill or over-pays one, which would fail the WHOLE payment. So drop bills
    # that no longer exist or are already paid, and clamp each amount to its current open balance.
    try:
        live = {str(b["id"]): b for b in (ds.qbo_vendor_bills(body.vendor_id) or [])}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "detail": f"Couldn't re-check QuickBooks bills: {str(e)[:180]}"}
    clean, skipped_paid, missing = [], 0, 0
    for l in lines:
        b = live.get(l["bill_id"])
        if not b:
            missing += 1
            continue
        if b.get("paid"):
            skipped_paid += 1
            continue
        bal = b.get("balance")
        # Pay the lesser of what the statement said and the bill's current open balance.
        if isinstance(bal, (int, float)) and bal > 0:
            amt = round(min(l["amount"], float(bal)), 2)
        else:
            amt = round(l["amount"], 2)
        if amt > 0:
            clean.append({"bill_id": l["bill_id"], "amount": amt, "inv": l.get("inv")})
    if not clean:
        note = []
        if skipped_paid:
            note.append(f"{skipped_paid} already paid in QuickBooks")
        if missing:
            note.append(f"{missing} no longer in QuickBooks")
        return {"ok": False, "detail": "Nothing to pay — " + (", ".join(note) or "no open bills") +
                ". Reopen the statement to refresh it."}
    ref = (body.ref or "").strip() or "REM"
    total = round(sum(l["amount"] for l in clean), 2)
    try:
        ds.qbo_pay_bills(body.vendor_id, body.bank_id,
                         [{"bill_id": l["bill_id"], "amount": l["amount"]} for l in clean],
                         memo=ref, doc_no=ref, date=_dt.date.today().strftime("%Y-%m-%d"))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "detail": str(e)[:220]}
    # Payments log — record this payment in the audit log (actor = supplier) so the Statements
    # "Payments made" list can show date · supplier · how much · which invoices · reference.
    try:
        import supabase_db
        if supabase_db.configured():
            _invs = [str(l.get("inv")).strip() for l in clean if l.get("inv")]
            invs_str = (", ".join(_invs[:12]) + ("…" if len(_invs) > 12 else "")) if _invs else ""
            detail = f"{len(clean)} invoice(s) · £{total:,.2f}" + (f" · {invs_str}" if invs_str else "")
            supabase_db.audit((body.supplier or body.vendor_id or "").strip(), "bill_payment", detail, ref)
    except Exception:  # noqa: BLE001
        pass
    # Now that the bills are paid, sync the two sides so the invoices don't keep re-appearing:
    #  (1) mark each paid invoice done on Monday (out of 'Needs Review' → 'Approved (To QB)'), and
    #  (2) drop them from the SAVED recon snapshot so the to-pay list clears without a manual refresh.
    paid_bill_ids = {str(l["bill_id"]) for l in clean}
    invs = [str(l.get("inv")).strip() for l in clean if l.get("inv")]
    marked = 0
    if invs:
        try:
            det = ds.subitems_bill_details(invs) or {}
            for _no, d in det.items():
                sid = (d or {}).get("sub_id")
                if sid:
                    try:
                        ds.set_invoice_status(sid, "Approved (To QB)", create_missing=False)
                        marked += 1
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            pass
    try:
        snap = (ds.recon_load_all() or {}).get(f"v{body.vendor_id}")
        if snap:
            snap = dict(snap)
            snap["pay_lines"] = [pl for pl in (snap.get("pay_lines") or [])
                                 if str(pl.get("bill_id")) not in paid_bill_ids]
            snap["to_pay"] = round(sum(float(pl.get("amt") or 0) for pl in snap["pay_lines"]), 2)
            snap["n_pay"] = len(snap["pay_lines"])
            paid_invs = {s for s in invs}
            for r in (snap.get("rows") or []):
                if str(r.get("invoice") or "").strip() in paid_invs:
                    r["status"] = "paid"
            ds.recon_save(f"v{body.vendor_id}", snap)
    except Exception:  # noqa: BLE001
        pass
    # Now — and ONLY now that the bills are actually paid in QuickBooks — record the credit notes
    # netted off this payment as used, so they aren't offered again on the next statement. (Drafting
    # a remittance no longer consumes credits.) QuickBooks has no vendor-credit API, so this ledger
    # is the only guard against double-counting; undo with /recon/credit-unapply.
    credits_applied = 0
    if body.vendor_id and (body.credits or []):
        try:
            credits_applied = ds.applied_credits_mark(body.vendor_id, body.credits, remit_ref=ref)
        except Exception:  # noqa: BLE001
            credits_applied = 0
    return {"ok": True, "paid": len(clean), "total": total, "ref": ref,
            "marked_on_monday": marked, "skipped_paid": skipped_paid, "missing": missing,
            "credits_applied": credits_applied}


@app.get("/recon/payments", dependencies=[Depends(require_key_or_statements)])
def recon_payments(limit: int = 200):
    """Log of every payment recorded through TradeHub (newest first): date, supplier, how much /
    which invoices, and the reference. Reads the 'bill_payment' audit rows written by /recon/pay."""
    try:
        import supabase_db
        rows = supabase_db.payments_recent(limit=max(1, min(int(limit or 200), 1000)))
    except Exception:  # noqa: BLE001
        rows = []
    payments = [{
        "at": (r.get("at") or ""),
        "supplier": (r.get("actor") or "").strip() or "—",
        "detail": (r.get("detail") or ""),
        "ref": (r.get("ref") or ""),
    } for r in (rows or [])]
    return {"ok": True, "payments": payments}


# Payment-plan config. Threshold = how much to clear per supplier in a routine run; cadence = how
# often we pay them (weekly pays down to the threshold each run; monthly only covers what's actually
# overdue/due-this-week, no routine top-up). Daniela's seed figures (2026-10): default £5k/wk, UPB
# £10k, Decor8 £3k, Rexel monthly. Editable in the Statements "Payment plan settings" box, stored in
# the Supabase `payment_plan` config. A credit-limit breach always overrides the threshold.
_PAY_PLAN_KEY = "payment_plan"
_PAY_PLAN_DEFAULT = {
    "default_threshold": 5000.0,
    "suppliers": {
        "upb": {"name": "UPB", "threshold": 10000.0, "cadence": "weekly"},
        "decor8": {"name": "Decor8", "threshold": 3000.0, "cadence": "weekly"},
        "rexel": {"name": "Rexel", "threshold": 5000.0, "cadence": "monthly"},
    },
}


def _pay_plan_config() -> dict:
    """The payment-plan settings (default threshold + per-supplier threshold/cadence). Reads the saved
    Supabase config, falling back to the seed defaults when nothing's saved / no store. Supplier keys
    are normalised vendor names."""
    import invoice_core as core
    cfg = None
    try:
        import supabase_db
        if supabase_db.configured():
            cfg = supabase_db.config_get(_PAY_PLAN_KEY)
    except Exception:  # noqa: BLE001
        cfg = None
    if not cfg:
        return {k: (dict(v) if isinstance(v, dict) else v) for k, v in _PAY_PLAN_DEFAULT.items()}
    out = {"default_threshold": float(cfg.get("default_threshold") or 5000.0), "suppliers": {}}
    for k, v in (cfg.get("suppliers") or {}).items():
        if not isinstance(v, dict):
            continue
        nk = core.norm_code(k) or core.norm_code(v.get("name"))
        if not nk:
            continue
        try:
            thr = float(v.get("threshold"))
        except (TypeError, ValueError):
            thr = out["default_threshold"]
        out["suppliers"][nk] = {"name": v.get("name") or k,
                                "threshold": thr,
                                "cadence": "monthly" if str(v.get("cadence")).lower() == "monthly" else "weekly"}
    return out


def _month_overdue(date_str: str) -> bool:
    """Daniela's overdue rule: the INVOICE date is 2+ whole calendar months before this month
    (pay-by-end-of-the-following-month terms). Used when a bill has no explicit due date."""
    s = (date_str or "")[:10]
    try:
        d = _dt.date.fromisoformat(s)
    except (ValueError, TypeError):
        return False
    today = _dt.date.today()
    return (today.year - d.year) * 12 + (today.month - d.month) >= 2


@app.get("/recon/upcoming", dependencies=[Depends(require_key_or_statements)])
def recon_upcoming(due_window: int = 14):
    """Upcoming-payments planner. Reads every UNPAID QuickBooks bill, groups by supplier, and against
    each supplier's credit limit (Monday Suppliers board) works out: what's overdue, what's due within
    `due_window` days, the credit headroom left, and an oldest-first suggested pay plan (all overdue
    first, then topped up to the weekly threshold — or enough to get back under the credit limit,
    whichever is more). Also nudges: invoices sitting un-approved on Monday that are already due.
    Read-only — it prepares the plan; paying still goes through the normal, confirmed pay flow."""
    import invoice_core as core
    today = _dt.date.today()
    plan_cfg = _pay_plan_config()

    def _days_to(due):
        try:
            return (_dt.date.fromisoformat((due or "")[:10]) - today).days
        except (ValueError, TypeError):
            return None

    # 1) Every open bill from QuickBooks (one query), grouped by vendor.
    try:
        bills = ds.qbo_open_bills()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read bills from QuickBooks: {e}")
    # 2) Credit limits (Monday Suppliers board), normalised for name matching.
    try:
        lim_raw = ds.fetch_supplier_credit_limits() or {}
    except Exception:  # noqa: BLE001
        lim_raw = {}
    lim_by_norm = {}
    for nm, lim in lim_raw.items():
        nk = core.norm_code(nm)
        if nk:
            lim_by_norm.setdefault(nk, lim)
    # Manual ("on account") payments awaiting a remittance — reduce what each supplier is shown as owed.
    onacct_by_vid, onacct_by_name = {}, {}
    manual_open_total = 0.0
    for r in _manual_payments_load():
        if (r.get("status") or "open") != "open":
            continue
        amt = float(r.get("amount") or 0)
        manual_open_total += amt
        vid_ = str(r.get("vendor_id") or "")
        if vid_:
            onacct_by_vid[vid_] = onacct_by_vid.get(vid_, 0.0) + amt
        nk_ = core.norm_code(r.get("vendor_name"))
        if nk_:
            onacct_by_name[nk_] = onacct_by_name.get(nk_, 0.0) + amt
    manual_open_total = round(manual_open_total, 2)
    # Suppliers Daniela has hidden (X'd) from the planner.
    try:
        import supabase_db
        hidden_ids = set(str(v) for v in ((supabase_db.config_get(_UPCOMING_HIDDEN_KEY) or {}).get("ids") or [])) if supabase_db.configured() else set()
    except Exception:  # noqa: BLE001
        hidden_ids = set()
    # When each supplier's statement was last reconciled (+ the statement's own date), from the saved
    # reconciliations — so the planner can show how current our picture of this supplier is.
    import recon_core as rc
    recon_by_vid, recon_by_name = {}, {}
    paid_inv_by_vid: dict[str, set] = {}      # invoices a USED statement has already paid (to hide)
    try:
        for s in (ds.recon_load_all() or {}).values():
            sup_name = s.get("vendor_name") or s.get("supplier")
            info = {"reconciled_at": (s.get("saved_at") or "")[:10] or None,
                    "statement_date": (s.get("statement_date") or "")[:10] or None,
                    "statement_total": s.get("stmt_total"),
                    "credit_notes": round(sum(abs(float(c.get("amount") or 0))
                                              for c in (s.get("credits") or [])), 2) or 0.0}
            vidk = str(s.get("vid") or "")
            if vidk:
                recon_by_vid[vidk] = info
                paid = {rc.norm_inv_no(r.get("invoice"), sup_name) for r in (s.get("rows") or [])
                        if (r.get("status") or "") == "paid"}
                paid_inv_by_vid[vidk] = {x for x in paid if x}
            nkey = core.norm_code(sup_name)
            if nkey:
                recon_by_name.setdefault(nkey, info)
    except Exception:  # noqa: BLE001
        pass
    # Last time we actually paid each supplier (one QuickBooks query).
    try:
        last_pay = ds.qbo_last_payment_dates()
    except Exception:  # noqa: BLE001
        last_pay = {}

    def _credit_limit(vendor_name):
        nk = core.norm_code(vendor_name)
        if not nk:
            return None
        if nk in lim_by_norm:
            return lim_by_norm[nk]
        # fall back to first-word / substring match (QB name vs Monday name differ slightly)
        for k, v in lim_by_norm.items():
            if k and (nk.startswith(k) or k.startswith(nk)):
                return v
        return None

    groups: dict[str, dict] = {}
    for b in bills:
        vid = b.get("vendor_id") or ""
        g = groups.setdefault(vid, {"vendor_id": vid, "vendor_name": b.get("vendor_name") or "",
                                    "bills": [], "hidden_paid": 0})
        # Hide invoices a USED/reconciled statement has already paid, even if QB still shows the bill
        # open (paid on-account / not yet applied per-bill). Daniela 2026-12-02: don't plan to re-pay them.
        paidset = paid_inv_by_vid.get(vid)
        if paidset:
            bk = rc.norm_inv_no(b.get("doc_no"), g["vendor_name"] or b.get("vendor_name"))
            if bk and bk in paidset:
                g["hidden_paid"] = g.get("hidden_paid", 0) + 1
                continue
        bal = float(b.get("balance") or 0)
        due = b.get("due")
        d2 = _days_to(due)
        overdue = (d2 is not None and d2 < 0) or (d2 is None and _month_overdue(b.get("date")))
        bucket = "overdue" if overdue else ("due7" if (d2 is not None and d2 <= 7) else (
            "due_window" if (d2 is not None and d2 <= due_window) else "later"))
        g["bills"].append({"id": str(b.get("id")), "doc_no": b.get("doc_no"),
                           "date": b.get("date"), "due": due, "balance": round(bal, 2),
                           "overdue": overdue, "days_to_due": d2, "bucket": bucket})

    # STATEMENT-FIRST (Daniela 2026-12-20): a reconciled supplier statement is the most up-to-date
    # record of what's owed up to its date, so trust it over the raw QB bills for that period. For any
    # supplier with a reconciled statement carrying a positive stated balance, drop the QB bills dated
    # on/before the statement date (superseded by the statement) and replace them with a single line
    # for the statement's outstanding balance; keep only QB bills dated AFTER the statement date (newer
    # invoices the statement can't include). Fixes stale QB bills settled on a statement but never
    # marked paid in QB (e.g. GAP's September bills showing ~£5-6k that's already cleared). The
    # synthetic statement line is display/plan-only — it carries no QB bill id, so the pay plan below
    # skips it (you settle it against the posted bills, which may need tidying in QB).
    for vid, g in groups.items():
        info = recon_by_vid.get(str(vid)) or recon_by_name.get(core.norm_code(g["vendor_name"])) or {}
        sdate = (info.get("statement_date") or "")[:10]
        stot = info.get("statement_total")
        if not sdate or not isinstance(stot, (int, float)) or stot <= 0:
            continue
        older = [b for b in g["bills"] if (b.get("date") or "")[:10] <= sdate]
        newer = [b for b in g["bills"] if (b.get("date") or "")[:10] > sdate]
        if not older:
            continue                       # nothing pre-statement to supersede — leave the bills as-is
        st_overdue = _month_overdue(sdate)   # the statement date is in the past (pay-by end of next month)
        stmt_line = {"id": f"stmt:{vid}", "doc_no": f"Statement to {sdate}",
                     "date": sdate, "due": None, "balance": round(float(stot), 2),
                     "overdue": st_overdue, "days_to_due": None,
                     "bucket": "overdue" if st_overdue else "later", "is_statement": True,
                     "superseded_bills": len(older),
                     "superseded_value": round(sum(x["balance"] for x in older), 2)}
        g["bills"] = [stmt_line] + newer
        g["statement_based"] = True
        g["superseded_bills"] = len(older)
        g["superseded_value"] = stmt_line["superseded_value"]

    suppliers = []
    tot_overdue = tot_due7 = tot_duewin = tot_open = 0.0
    n_bills = 0
    for vid, g in groups.items():
        gb = g["bills"]
        if not gb:
            continue              # every bill hidden as already paid on a used statement
        gb.sort(key=lambda x: (0 if x["overdue"] else 1,
                               x["due"] or x["date"] or "9999"))   # overdue first, then earliest due
        gross_outstanding = round(sum(x["balance"] for x in gb), 2)
        # Subtract any ad-hoc payments logged against this supplier (paid but not yet remitted) — the
        # account is really down by that much even though the QB bills are still open.
        on_account = round(onacct_by_vid.get(vid, 0.0) or onacct_by_name.get(core.norm_code(g["vendor_name"]), 0.0), 2)
        outstanding = round(max(0.0, gross_outstanding - on_account), 2)
        limit = _credit_limit(g["vendor_name"])
        available = round(limit - outstanding, 2) if isinstance(limit, (int, float)) else None
        over_limit = bool(available is not None and available < 0)
        near_limit = bool(available is not None and 0 <= available <= (limit * 0.1 if limit else 0))
        overdue_total = round(sum(x["balance"] for x in gb if x["overdue"]), 2)
        due7_total = round(sum(x["balance"] for x in gb if x["bucket"] == "due7"), 2)
        duewin_total = round(sum(x["balance"] for x in gb if x["bucket"] in ("due7", "due_window")), 2)
        # Suggested plan: always cover everything overdue + anything due this week; for a WEEKLY
        # supplier also top up to its threshold; a MONTHLY supplier gets no routine top-up (just the
        # due/overdue). A credit-limit breach overrides — clear enough to get back under the limit.
        nk = core.norm_code(g["vendor_name"])
        sup_cfg = plan_cfg["suppliers"].get(nk)
        threshold = float(sup_cfg["threshold"]) if sup_cfg else plan_cfg["default_threshold"]
        cadence = sup_cfg["cadence"] if sup_cfg else "weekly"
        need_under_limit = round(max(0.0, outstanding - limit), 2) if isinstance(limit, (int, float)) else 0.0
        routine = threshold if cadence == "weekly" else 0.0
        target = max(routine, need_under_limit)
        plan_ids, plan_total = [], 0.0
        for x in gb:
            if x.get("is_statement"):
                continue                     # not a payable QB bill — settle against the posted bills
            if x["overdue"] or x["bucket"] == "due7" or plan_total < target:
                plan_ids.append(x["id"])
                plan_total += x["balance"]
        plan_total = round(plan_total, 2)
        rec = recon_by_vid.get(str(vid)) or recon_by_name.get(nk) or {}
        suppliers.append({
            "vendor_id": vid, "vendor_name": g["vendor_name"],
            "outstanding": outstanding, "gross_outstanding": gross_outstanding,
            "paid_on_account": on_account, "credit_limit": limit, "available": available,
            "over_limit": over_limit, "near_limit": near_limit,
            "reconciled_at": rec.get("reconciled_at"), "statement_date": rec.get("statement_date"),
            "statement_total": rec.get("statement_total"), "credit_notes": rec.get("credit_notes"),
            "statement_based": bool(g.get("statement_based")),
            "superseded_bills": g.get("superseded_bills", 0),
            "superseded_value": g.get("superseded_value", 0.0),
            "already_paid_hidden": g.get("hidden_paid", 0),
            "last_payment_date": last_pay.get(str(vid)) or None,
            "overdue_total": overdue_total, "due7_total": due7_total, "due_window_total": duewin_total,
            "n_bills": len(gb), "bills": gb, "cadence": cadence,
            "plan": {"threshold": threshold, "cadence": cadence, "need_under_limit": need_under_limit,
                     "suggested_total": plan_total, "suggested_ids": plan_ids,
                     "clears_limit_breach": need_under_limit > 0 and plan_total + 0.005 >= need_under_limit},
        })

    # Rank suppliers: over-limit first, then most overdue £, then soonest due.
    def _soonest(s):
        ds_ = [b["days_to_due"] for b in s["bills"] if b["days_to_due"] is not None]
        return min(ds_) if ds_ else 9999
    suppliers.sort(key=lambda s: (0 if s["over_limit"] else 1, -s["overdue_total"], _soonest(s)))
    # Pull out the hidden ones; totals are over the VISIBLE suppliers only.
    hidden_rows = [{"vendor_id": s["vendor_id"], "vendor_name": s["vendor_name"], "outstanding": s["outstanding"]}
                   for s in suppliers if s["vendor_id"] in hidden_ids]
    suppliers = [s for s in suppliers if s["vendor_id"] not in hidden_ids]
    tot_overdue = sum(s["overdue_total"] for s in suppliers)
    tot_due7 = sum(s["due7_total"] for s in suppliers)
    tot_duewin = sum(s["due_window_total"] for s in suppliers)
    tot_open = sum(s["outstanding"] for s in suppliers)
    n_bills = sum(s["n_bills"] for s in suppliers)

    # 3) Approve-nudge: invoices still on Monday (Needs Review / Matched) that are NOT yet QB bills but
    # are already overdue — approve them so they join the pay run. Oldest first; capped for display.
    to_approve, to_approve_total = [], 0.0
    try:
        nr = ds.fetch_invoices_by_status([_NEEDS_REVIEW_LABEL, _MATCHED_LABEL], limit=500)
        for i in (nr.get("invoices") or []):
            if core.is_excluded_supplier(i.get("supplier")):
                continue
            idate = (i.get("invoice_date") or "")[:10] or (i.get("created") or "")[:10]
            if not _month_overdue(idate):
                continue
            amt = i.get("total")
            to_approve.append({"sub_id": str(i.get("sub_id")), "invoice_no": i.get("invoice_no"),
                               "supplier": i.get("supplier"), "order_no": i.get("order_part") or i.get("order_no"),
                               "total": amt, "invoice_date": i.get("invoice_date") or None,
                               "logged": i.get("created") or None})
            if isinstance(amt, (int, float)):
                to_approve_total += amt
    except Exception:  # noqa: BLE001
        to_approve = []
    to_approve.sort(key=lambda r: (r.get("invoice_date") or r.get("logged") or "9999"))

    # 4) Month breakdown — how much is owed per INVOICE month across the VISIBLE suppliers, and how
    # much of each month is overdue. "Overdue" comes from the per-bill overdue flag (its due date has
    # passed — or, when QB has no due date, its invoice month is already past), never from assuming a
    # past month is overdue. A month is shown red on the page when any of it is overdue.
    import calendar as _cal
    this_month = today.strftime("%Y-%m")
    _mon: dict[str, dict] = {}
    for s in suppliers:
        for b in s["bills"]:
            key = (b.get("date") or b.get("due") or "")[:7]
            if len(key) != 7:
                key = "unknown"
            m = _mon.setdefault(key, {"month": key, "total": 0.0, "overdue_total": 0.0,
                                      "n_bills": 0, "_sup": {}})
            od = bool(b.get("overdue"))
            m["total"] += b["balance"]
            if od:
                m["overdue_total"] += b["balance"]
            m["n_bills"] += 1
            sm = m["_sup"].setdefault(s["vendor_id"], {
                "vendor_id": s["vendor_id"], "vendor_name": s["vendor_name"],
                "total": 0.0, "overdue_total": 0.0, "n_bills": 0})
            sm["total"] += b["balance"]
            if od:
                sm["overdue_total"] += b["balance"]
            sm["n_bills"] += 1

    def _mlabel(k):
        if k == "unknown":
            return "No date"
        y, mn = k.split("-")
        return f"{_cal.month_name[int(mn)]} {y}"

    by_month = []
    for k in sorted(_mon):
        m = _mon[k]
        m["label"] = _mlabel(k)
        m["total"] = round(m["total"], 2)
        m["overdue_total"] = round(m["overdue_total"], 2)
        m["is_current"] = (k == this_month)
        m["overdue"] = bool(m["overdue_total"] > 0.005)              # any of the month past its due date
        m["fully_overdue"] = bool(m["total"] > 0 and m["overdue_total"] >= m["total"] - 0.005)
        sups = []
        for sm in m.pop("_sup", {}).values():
            sm["total"] = round(sm["total"], 2)
            sm["overdue_total"] = round(sm["overdue_total"], 2)
            sups.append(sm)
        sups.sort(key=lambda x: -x["total"])          # biggest supplier first
        m["suppliers"] = sups
        by_month.append(m)

    return {
        "ok": True, "generated_at": _dt.datetime.now().isoformat(timespec="seconds"),
        "due_window": due_window, "by_month": by_month,
        "totals": {
            "open_total": round(tot_open, 2), "overdue_total": round(tot_overdue, 2),
            "due7_total": round(tot_due7, 2), "due_window_total": round(tot_duewin, 2),
            "n_bills": n_bills, "n_suppliers": len(suppliers),
            "n_over_limit": sum(1 for s in suppliers if s["over_limit"]),
            "n_near_limit": sum(1 for s in suppliers if s["near_limit"]),
            "to_approve_total": round(to_approve_total, 2), "n_to_approve": len(to_approve),
            "manual_open_total": manual_open_total, "n_hidden": len(hidden_rows),
            "n_paid_hidden": sum(g.get("hidden_paid", 0) for g in groups.values()),
            "n_statement_based": sum(1 for s in suppliers if s.get("statement_based")),
        },
        "suppliers": suppliers,
        "hidden": hidden_rows,
        "to_approve": to_approve[:60],
    }


@app.get("/recon/ticksheet", dependencies=[Depends(require_key_or_statements)])
def recon_ticksheet():
    """Concise per-supplier payments ticksheet: who needs paying, their last payment, and the last
    reconciled statement TOTAL vs CREDIT (credit notes held + credit limit/headroom). Read-only.
    Covers suppliers with open bills PLUS any with a saved reconciliation (even if nothing's owed)."""
    import invoice_core as core
    up = recon_upcoming()
    rows, seen = [], set()

    def _row(s):
        return {
            "vendor_id": s.get("vendor_id"), "supplier": s.get("vendor_name"),
            "outstanding": s.get("outstanding", 0.0), "overdue": s.get("overdue_total", 0.0),
            "need_paying": bool((s.get("outstanding") or 0) > 0.005),
            "last_payment_date": s.get("last_payment_date"),
            "reconciled_at": s.get("reconciled_at"), "statement_date": s.get("statement_date"),
            "statement_total": s.get("statement_total"), "credit_notes": s.get("credit_notes"),
            "credit_limit": s.get("credit_limit"), "available": s.get("available"),
        }
    for s in up.get("suppliers", []):
        seen.add(str(s.get("vendor_id")))
        rows.append(_row(s))

    # Reconciled suppliers with NO open bills (nothing owed) — still list them with their last statement.
    try:
        last_pay = ds.qbo_last_payment_dates()
    except Exception:  # noqa: BLE001
        last_pay = {}
    try:
        lim_raw = ds.fetch_supplier_credit_limits() or {}
    except Exception:  # noqa: BLE001
        lim_raw = {}
    lim_by_norm = {core.norm_code(nm): lim for nm, lim in lim_raw.items() if core.norm_code(nm)}
    try:
        for s in (ds.recon_load_all() or {}).values():
            vid = str(s.get("vid") or "")
            if not vid or vid in seen:
                continue
            seen.add(vid)
            name = s.get("vendor_name") or s.get("supplier") or ""
            lim = lim_by_norm.get(core.norm_code(name))
            rows.append({
                "vendor_id": vid, "supplier": name,
                "outstanding": 0.0, "overdue": 0.0, "need_paying": False,
                "last_payment_date": last_pay.get(vid) or None,
                "reconciled_at": (s.get("saved_at") or "")[:10] or None,
                "statement_date": (s.get("statement_date") or "")[:10] or None,
                "statement_total": s.get("stmt_total"),
                "credit_notes": round(sum(abs(float(c.get("amount") or 0))
                                          for c in (s.get("credits") or [])), 2) or 0.0,
                "credit_limit": lim,
                "available": (round(lim, 2) if isinstance(lim, (int, float)) else None),
            })
    except Exception:  # noqa: BLE001
        pass

    rows.sort(key=lambda r: (0 if r["need_paying"] else 1, -(r["outstanding"] or 0),
                             (r["supplier"] or "").lower()))
    return {"ok": True, "generated_at": _dt.datetime.now().isoformat(timespec="seconds"),
            "rows": rows, "n": len(rows), "n_need_paying": sum(1 for r in rows if r["need_paying"])}


_UPCOMING_HIDDEN_KEY = "upcoming_hidden"


class UpcomingHideIn(BaseModel):
    vendor_id: str
    hidden: bool = True


@app.post("/recon/upcoming-hide", dependencies=[Depends(require_key_or_statements)])
def recon_upcoming_hide(body: UpcomingHideIn):
    """Hide (X) or un-hide a supplier tile on the Upcoming Payments planner. Stored shared so it sticks
    across devices and the whole team sees the same view."""
    vid = str(body.vendor_id or "").strip()
    if not vid:
        raise HTTPException(status_code=400, detail="vendor_id required")
    try:
        import supabase_db
        if not supabase_db.configured():
            raise HTTPException(status_code=503, detail="Store not available.")
        cur = supabase_db.config_get(_UPCOMING_HIDDEN_KEY) or {}
        ids = set(str(v) for v in (cur.get("ids") or []))
        if body.hidden:
            ids.add(vid)
        else:
            ids.discard(vid)
        supabase_db.config_set(_UPCOMING_HIDDEN_KEY, {"ids": sorted(ids)})
        return {"ok": True, "n_hidden": len(ids)}
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't update: {e}")


_NOETA_MAILBOX = "hello@tradesuperstoreonline.co.uk"
_NOETA_FOLDER = "Natasha - Supplier - No ETA"
_NOETA_ORDERS_BOARD = "1786542990"
_NOETA_CUST_ETA_COL = "date"               # Orders board "Customer ETA" date column
_NOETA_AUDIT_KEY = "noeta_audit"           # Supabase log of every LIVE action taken
_NOETA_FOLDER_IDS = {}                     # {folder name: id} cache for the live moves


def _noeta_is_noreply(addr):
    a = (addr or "").lower()
    return any(x in a for x in ("noreply", "no-reply", "donotreply", "do-not-reply", "no_reply"))


def _noeta_senders(emails):
    return {e.get("id"): e.get("sender") for e in (emails or []) if e.get("id")}


def _noeta_live_enabled():
    """Live moves/ETA writes are ON by default; set env NOETA_LIVE to 0/off/false/no to kill-switch
    them (the dry-run previews keep working either way)."""
    return str(os.environ.get("NOETA_LIVE", "")).strip().lower() not in {"0", "off", "false", "no"}


def _noeta_folder_id(name):
    """Resolve (and cache) a destination folder id in the hello@ mailbox. None if it doesn't exist."""
    if name not in _NOETA_FOLDER_IDS:
        try:
            _NOETA_FOLDER_IDS[name] = ds.find_or_create_mail_folder(_NOETA_MAILBOX, name, create=False)
        except Exception:  # noqa: BLE001
            _NOETA_FOLDER_IDS[name] = None
    return _NOETA_FOLDER_IDS[name]


def _noeta_update(item_id, body):
    """Post a short Monday update, but skip if an identical body is already on the item (idempotent —
    a re-run after a failed email move won't double-post)."""
    try:
        d = ds._monday_gql("query($i:[ID!]){items(ids:$i){updates(limit:15){body}}}", {"i": [str(item_id)]})
        for u in (((d.get("items") or [{}])[0]).get("updates") or []):
            if (u.get("body") or "").strip() == body.strip() or body.strip() in (u.get("body") or ""):
                return True
    except Exception:  # noqa: BLE001
        pass
    ds._monday_gql("mutation($i:ID!,$b:String!){create_update(item_id:$i,body:$b){id}}",
                   {"i": str(item_id), "b": body})
    return True


_NOETA_STAGE_COL = "color_mktyje8e"        # Orders board "Order Process Stage" status column


def _noeta_set_stage(item_id, label="SO Approved"):
    """Set the Order Process Stage (e.g. 'SO Approved' once a supplier's sales order is found +
    validated/booked). The label already exists on the column."""
    import json as _json
    ds._monday_gql("mutation($b:ID!,$i:ID!,$c:String!,$v:JSON!){change_column_value(board_id:$b,"
                   "item_id:$i,column_id:$c,value:$v){id}}",
                   {"b": _NOETA_ORDERS_BOARD, "i": str(item_id), "c": _NOETA_STAGE_COL,
                    "v": _json.dumps({"label": label})})
    return True


def _noeta_set_eta(item_id, iso_date):
    """Write the Customer ETA date on an Orders item."""
    import json as _json
    ds._monday_gql("mutation($b:ID!,$i:ID!,$c:String!,$v:JSON!){change_column_value(board_id:$b,"
                   "item_id:$i,column_id:$c,value:$v){id}}",
                   {"b": _NOETA_ORDERS_BOARD, "i": str(item_id), "c": _NOETA_CUST_ETA_COL,
                    "v": _json.dumps({"date": str(iso_date)[:10]})})
    return True


def _noeta_audit_done_ids():
    """Message ids already fully processed by a prior live run (so we never touch them twice)."""
    try:
        import supabase_db
        if not supabase_db.configured():
            return set()
        rows = (supabase_db.config_get(_NOETA_AUDIT_KEY) or {}).get("rows") or []
        return {r.get("message_id") for r in rows if r.get("status") == "done" and r.get("message_id")}
    except Exception:  # noqa: BLE001
        return set()


def _noeta_audit_add(entries):
    try:
        import supabase_db
        if not supabase_db.configured() or not entries:
            return
        cur = (supabase_db.config_get(_NOETA_AUDIT_KEY) or {}).get("rows") or []
        supabase_db.config_set(_NOETA_AUDIT_KEY, {"rows": (entries + cur)[:4000]})
    except Exception:  # noqa: BLE001
        pass


def _noeta_execute(plan, deps, supplier, senders=None):
    """Carry out the LIVE directive (`do`) on each planned email: attach the confirmation PDF to the
    Job column, set the Customer ETA, post a short update, then MOVE the email to its destination
    folder (move last, so a mid-way failure leaves the email in place to retry). Idempotent — skips
    message ids a prior run already finished, and each sub-step is individually safe to repeat.
    Returns per-email outcomes + an audit trail. Honors the NOETA_LIVE kill switch."""
    import supplier_confirm as scf
    senders = senders or {}
    results, audit = [], []
    done = _noeta_audit_done_ids()
    for p in plan:
        do = p.get("do") or {}
        mid = p.get("email_id")
        # Flagged-for-review emails: raise the Outlook follow-up flag and park them in the No-ETA
        # folder so a human works them in one place (Daniela 2026-11-11). The flag also makes the next
        # run skip them (so they're not re-processed/re-parsed). When the flag is a price/line
        # discrepancy, ALSO draft a supplier query email for staff to review + send.
        if (p.get("plan") or "").startswith("FLAG"):
            if not mid:
                continue
            steps, ok = [], True
            try:
                ds.set_message_flag(_NOETA_MAILBOX, mid)
                steps.append("flagged")
                q = scf.build_query_email(p)
                frm = (senders.get(mid) or "").strip()
                if q and frm and not _noeta_is_noreply(frm):
                    try:
                        ds.create_supplier_draft(_NOETA_MAILBOX, frm, q["subject"], q["body"])
                        steps.append(f"drafted query → {frm}")
                    except Exception as e:  # noqa: BLE001
                        steps.append(f"draft failed: {str(e)[:60]}")
                elif q:
                    steps.append("query not drafted (no reply-to address)")
                fid = _noeta_folder_id(_NOETA_FOLDER)
                if fid:
                    ds.move_message_to_folder(_NOETA_MAILBOX, mid, fid)
                    steps.append("→ No-ETA folder")
            except Exception as e:  # noqa: BLE001
                ok = False
                steps.append(f"error: {str(e)[:80]}")
            results.append({"order_no": p.get("order_no"), "subject": p.get("subject"),
                            "status": "flagged" if ok else "partial", "steps": steps})
            continue
        if not do:                          # LEAVE — nothing to do live
            continue
        if mid in done:
            results.append({"order_no": p.get("order_no"), "status": "skipped", "note": "already processed"})
            continue
        steps, ok = [], True
        try:
            if do.get("attach") and p.get("monday"):
                att = deps.attachment(mid) if hasattr(deps, "attachment") else None
                if att:
                    res = ds.add_pdf_to_item_file(p["monday"], att[1], att[0], column_id=ds.ORDERS_JOB_COL)
                    steps.append("attached" if (res.get("ok") and not res.get("skipped"))
                                 else "already attached" if res.get("ok") else "attach failed")
                    ok = ok and res.get("ok", False)
                else:
                    steps.append("no PDF to attach")
            if do.get("set_eta") and p.get("monday"):
                _noeta_set_eta(p["monday"], do["set_eta"])
                steps.append(f"ETA {do['set_eta']}")
            if do.get("update") and p.get("monday"):
                _noeta_update(p["monday"], do["update"])
                steps.append("noted")
            # Once a sales order is found + validated/booked, mark the Order Process Stage SO Approved
            # (Daniela 2026-11-11). Only on genuine successes — the planner sets p["so_approved"].
            if p.get("so_approved") and p.get("monday"):
                _noeta_set_stage(p["monday"], "SO Approved")
                steps.append("SO Approved")
            dest = do.get("move_to")
            if dest:
                fid = _noeta_folder_id(dest)
                if not fid:
                    steps.append(f"move FAILED — '{dest}' folder not found")
                    ok = False
                else:
                    ds.move_message_to_folder(_NOETA_MAILBOX, mid, fid)
                    steps.append(f"→ {dest}")
        except Exception as e:  # noqa: BLE001
            ok = False
            steps.append(f"error: {str(e)[:100]}")
        status = "done" if ok else "partial"
        results.append({"order_no": p.get("order_no"), "subject": p.get("subject"),
                        "status": status, "steps": steps})
        audit.append({"at": _dt.datetime.now().isoformat(timespec="seconds"), "supplier": supplier,
                      "order_no": p.get("order_no"), "message_id": mid, "status": status, "steps": steps})
    _noeta_audit_add(audit)
    return {"results": results,
            "n_done": sum(1 for r in results if r["status"] == "done"),
            "n_partial": sum(1 for r in results if r["status"] == "partial"),
            "n_flagged": sum(1 for r in results if r["status"] == "flagged"),
            "n_skipped": sum(1 for r in results if r["status"] == "skipped")}


def _noeta_base_order_no(s):
    """'33047-1' / '33047 (1 of 2)' → '33047' — a split-order suffix stripped to the base."""
    import re as _re
    m = _re.match(r"^\s*([A-Za-z]*\d+)", str(s or ""))
    return (m.group(1) if m else str(s or "")).strip()


def _noeta_monday_map(order_nos):
    """{order_no: monday_item_id}. Handles SPLIT orders: a supplier ref like '33047-1' is the Monday
    item NAME, but the order-no column holds the base '33047' (shared by 33047-1/33047-2). So we match
    by item name first (picks the exact split line), then the order-no column, then — for a suffixed
    ref — the base column value if it's unique. Empty on error."""
    nos = [str(n).strip() for n in order_nos if str(n).strip()]
    if not nos:
        return {}
    vals = sorted(set(nos) | {_noeta_base_order_no(n) for n in nos})
    try:
        q = ('query($b:ID!,$vals:[String]!){items_page_by_column_values(limit:300,board_id:$b,'
             'columns:[{column_id:"text_mkv6z0nt",column_values:$vals}]){items{id name '
             'column_values(ids:["text_mkv6z0nt"]){text}}}}')
        data = ds._monday_gql(q, {"b": "1786542990", "vals": vals})
    except Exception:  # noqa: BLE001
        return {}
    items = []
    for it in ((data.get("items_page_by_column_values") or {}).get("items") or []):
        name = (it.get("name") or "").strip()
        ono = ((it.get("column_values") or [{}])[0].get("text") or "").strip()
        items.append((str(it.get("id")), name, ono))
    out = {}
    for ref in nos:
        if ref in out:
            continue
        m = [iid for iid, name, ono in items if name == ref]          # 1) exact item name (split line)
        if len(m) != 1:
            m = [iid for iid, name, ono in items if ono == ref]       # 2) exact order-no column
        if len(m) != 1 and _noeta_base_order_no(ref) != ref:          # 3) suffixed ref → unique base
            m = [iid for iid, name, ono in items if ono == _noeta_base_order_no(ref)]
        if len(m) == 1:
            out[ref] = m[0]
    return out


class _CarronDryRunDeps:
    """Injected I/O for the Carron dry-run. Booked-in needs only find_monday (+ the thread ETA). An
    order confirmation gets the full money-check: parse the PDF, pull the Shopify order + our Carron
    costs + the expected zone carriage, then validate. Every fetcher is best-effort — a failure makes
    that order confirmation route to 'validate by hand', never auto-archived."""
    def __init__(self, monday_map):
        self._m = monday_map
        self._pidx = None
        self._att = {}      # email id -> (filename, bytes) of the confirmation PDF, for live attach

    def find_monday(self, no):
        return self._m.get(str(no))

    def attachment(self, email_id):
        return self._att.get(email_id)

    def fetch_confirmation(self, email):
        """Download the attached confirmation PDF → (product_lines, carriage£)."""
        try:
            atts = ds.fetch_message_pdf_attachments(_NOETA_MAILBOX, email.get("id"), max_items=2)
            if not atts:
                return None
            parsed = ds.read_invoice_pdf_bytes(atts[0]["bytes"])
        except Exception:  # noqa: BLE001
            return None
        self._att[email.get("id")] = (atts[0].get("name") or "Carron confirmation.pdf", atts[0]["bytes"])
        return _noeta_split_pdf(parsed)

    def fetch_order(self, order_no):
        try:
            return ds.fetch_order_by_name_for_check(order_no)
        except Exception:  # noqa: BLE001
            return None

    def our_costs(self, order):
        """{sku: our per-unit Carron cost} for the order's lines (for the overcharge check)."""
        import invoice_core as core
        try:
            if self._pidx is None:
                self._pidx = _inv_indexes()[0]
            out = {}
            for l in (order.get("lines") or []):
                sku = l.get("sku")
                if sku:
                    c = core.order_sku_cost(sku, "carron", self._pidx)
                    if c is not None:
                        out[sku] = c
            return out or None
        except Exception:  # noqa: BLE001
            return None

    def expected_carriage(self, order):
        """Expected Carron zone carriage (free over £250 on our goods cost)."""
        import invoice_core as core
        try:
            costs = self.our_costs(order) or {}
            by_sku = {l.get("sku"): l for l in (order.get("lines") or [])}
            goods = round(sum(costs[s] * float((by_sku.get(s) or {}).get("qty") or 1) for s in costs), 2)
            pc = (order or {}).get("postcode") or ""
            return core.expected_delivery("carron", goods, {"postcode": pc, "zip": pc})
        except Exception:  # noqa: BLE001
            return None


# Order confirmations land in EITHER the main No-ETA folder OR its 'Sales Orders' subfolder, so every
# supplier's preview/run scans BOTH (Daniela 2026-11-11). Read once, dedupe by message id.
_NOETA_SUBFOLDER = "Sales Orders"


def _noeta_messages(limit=300):
    """All messages across the No-ETA folder + its 'Sales Orders' subfolder, deduped by id."""
    out, seen = [], set()
    for fname in (_NOETA_FOLDER, _NOETA_SUBFOLDER):
        try:
            fid = ds.find_or_create_mail_folder(_NOETA_MAILBOX, fname, create=False)
        except Exception:  # noqa: BLE001
            fid = None
        if not fid:
            continue
        try:
            for m in ds.list_folder_messages_full(_NOETA_MAILBOX, fid, limit=min(int(limit), 300)):
                mid = m.get("id")
                if mid and mid not in seen:
                    seen.add(mid)
                    out.append(m)
        except Exception:  # noqa: BLE001
            continue
    return out


def _noeta_emails_for(senders, limit=300, with_date=False):
    """Email dicts (across both folders) from any of the given senders. Already-flagged messages are
    skipped — a flag means a human has it (and it stops flagged-for-review emails being re-processed)."""
    emails = []
    for m in _noeta_messages(limit):
        if m.get("flagged"):
            continue
        frm = (m.get("from") or "")
        if not any(s in frm for s in senders):
            continue
        rec = m.get("received") or ""
        e = {"id": m.get("id"), "subject": m.get("subject"), "body": m.get("body"),
             "sender": frm, "received": rec}
        if with_date:
            try:
                e["date"] = _dt.date.fromisoformat(rec[:10])
            except ValueError:
                e["date"] = _dt.date.today()
        emails.append(e)
    return emails


def _carron_plan(limit=300):
    """(emails, deps, plan) for Carron — scans both folders."""
    import supplier_confirm as scf
    emails = _noeta_emails_for(("carronheating",), limit, with_date=True)
    nos = {scf.extract_order_no(e["subject"], e["body"]) for e in emails}
    deps = _CarronDryRunDeps(_noeta_monday_map(nos))
    return emails, deps, scf.plan_folder(emails, deps)


def _carron_slim(plan):
    slim = [{"order_no": p.get("order_no"), "action": p.get("action"), "plan": p.get("plan"),
             "subject": p.get("subject"), "eta": p.get("eta"), "dest": p.get("dest"),
             "superseded": p.get("superseded", False),
             "validation": ({"verdict": p["validation"]["verdict"], "margin_pct": p["validation"].get("margin_pct"),
                             "issues": p["validation"].get("issues")} if p.get("validation") else None)}
            for p in plan]
    counts = {"archive": sum(1 for p in slim if "ARCHIVE" in (p["plan"] or "") and not p["superseded"]),
              "to_etas": sum(1 for p in slim if "Supplier - ETAs" in (p["plan"] or "")),
              "flag": sum(1 for p in slim if "FLAG" in (p["plan"] or "")),
              "leave": sum(1 for p in slim if (p["plan"] or "").startswith("LEAVE")),
              "superseded": sum(1 for p in slim if p["superseded"])}
    return slim, counts


@app.get("/noeta/carron/dry-run", dependencies=[Depends(require_key_or_statements)])
def noeta_carron_dry_run(limit: int = 200):
    """PREVIEW — the planned action for every Carron email in the 'Natasha - Supplier - No ETA'
    folder. Reads only; moves/writes NOTHING. Booked-in → set Customer ETA + archive; order
    confirmation → validate + move to Supplier - ETAs (or flag); problems → leave."""
    try:
        emails, _deps, plan = _carron_plan(limit)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read the folder: {e}")
    slim, counts = _carron_slim(plan)
    return {"ok": True, "supplier": "Carron", "folder": _NOETA_FOLDER, "dry_run": True,
            "live_enabled": _noeta_live_enabled(), "n_emails": len(emails), "counts": counts, "plan": slim}


@app.post("/noeta/carron/run", dependencies=[Depends(require_key_or_statements)])
def noeta_carron_run(limit: int = 200):
    """LIVE — execute the Carron plan: set ETAs, attach confirmations to the Job column, post the
    short notes, and MOVE emails to NV Resolved / Supplier - ETAs. Idempotent + audited. Flagged/
    problem emails are left in the folder untouched."""
    if not _noeta_live_enabled():
        raise HTTPException(status_code=403, detail="Live processing is switched off (NOETA_LIVE).")
    try:
        emails, deps, plan = _carron_plan(limit)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read the folder: {e}")
    out = _noeta_execute(plan, deps, "Carron", _noeta_senders(emails))
    return {"ok": True, "supplier": "Carron", "live": True, **out}


def _noeta_split_pdf(parsed):
    """Parsed supplier confirmation PDF → (product_lines, carriage£). Shared by the Carron/LPD deps."""
    import re as _re
    prod, line_carr = [], 0.0
    for l in (parsed.get("lines") or []):
        sku, desc = (l.get("sku") or "").strip(), (l.get("description") or "")
        if _re.search(r"carriage|deliver|pallet|freight|postage|shipping", f"{sku} {desc}", _re.I):
            try:
                line_carr += float(l["line_total"]) if l.get("line_total") is not None \
                    else float(l.get("unit_price") or 0) * float(l.get("qty") or 1)
            except (TypeError, ValueError):
                pass
            continue
        prod.append({"sku": sku, "desc": desc, "qty": l.get("qty") or 1, "unit_price": l.get("unit_price")})
    c = parsed.get("carriage")
    try:
        carriage = float(c) if c is not None else round(line_carr, 2)
    except (TypeError, ValueError):
        carriage = round(line_carr, 2)
    return prod, carriage


class _LpdDryRunDeps:
    """Injected I/O for the LPD dry-run. Our order ref lives INSIDE the PDF, so fetch_confirmation
    returns (lines, carriage, order_ref). Best-effort — any failure → the email is flagged, never
    auto-archived. LPD carriage is by door count (not wired) so expected_carriage is None for now:
    lines + prices + margin still validate; carriage just isn't cross-checked."""
    def __init__(self, cost_key="lpd"):
        self._pidx = None
        self._mon = {}
        self._att = {}      # email id -> (filename, bytes) of the confirmation PDF, cached so the
                            # endpoint can attach it to Monday without re-downloading.
        self._cost_key = cost_key

    def find_monday(self, no):
        no = str(no)
        if no not in self._mon:
            self._mon[no] = _noeta_monday_map([no]).get(no)
        return self._mon[no]

    def fetch_confirmation(self, email):
        try:
            atts = ds.fetch_message_pdf_attachments(_NOETA_MAILBOX, email.get("id"), max_items=2)
            if not atts:
                return None
            parsed = ds.read_invoice_pdf_bytes(atts[0]["bytes"])
        except Exception:  # noqa: BLE001
            return None
        self._att[email.get("id")] = (atts[0].get("name") or "LPD confirmation.pdf", atts[0]["bytes"])
        prod, carriage = _noeta_split_pdf(parsed)
        order_ref = (str(parsed.get("customer_ref") or "").strip() or None)
        stock = (str(parsed.get("stock_warning") or "").strip() or None)
        return (prod, carriage, order_ref, stock)

    def attachment(self, email_id):
        return self._att.get(email_id)

    def fetch_order(self, order_no):
        try:
            return ds.fetch_order_by_name_for_check(order_no)
        except Exception:  # noqa: BLE001
            return None

    def _costs(self, order, supplier):
        import invoice_core as core
        try:
            if self._pidx is None:
                self._pidx = _inv_indexes()[0]
            out = {}
            for l in (order.get("lines") or []):
                sku = l.get("sku")
                if sku:
                    c = core.order_sku_cost(sku, supplier, self._pidx)
                    if c is not None:
                        out[sku] = c
            return out or None
        except Exception:  # noqa: BLE001
            return None

    def our_costs(self, order):
        return self._costs(order, self._cost_key)

    def expected_carriage(self, order):
        return None


_LPD_SENDERS = ("lpddoors", "lpdhome", "lpdgroup", "leeds")
_SS_SENDERS = ("southernsheeting",)


def _lpd_plan(limit=300):
    """(emails, deps, plan) for LPD — scans both folders."""
    import supplier_confirm as scf
    emails = _noeta_emails_for(_LPD_SENDERS, limit)
    deps = _LpdDryRunDeps()
    return emails, deps, scf.plan_lpd_folder(emails, deps)


def _lpd_slim(plan):
    slim = [{"order_no": p.get("order_no"), "action": p.get("action"), "plan": p.get("plan"),
             "subject": p.get("subject"), "reason": p.get("reason"),
             "validation": ({"verdict": p["validation"]["verdict"], "margin_pct": p["validation"].get("margin_pct"),
                             "issues": p["validation"].get("issues")} if p.get("validation") else None)}
            for p in plan]
    counts = {"archive": sum(1 for p in slim if (p["plan"] or "").startswith("ARCHIVE")),
              "flag": sum(1 for p in slim if (p["plan"] or "").startswith("FLAG"))}
    return slim, counts


@app.get("/noeta/lpd/dry-run", dependencies=[Depends(require_key_or_statements)])
def noeta_lpd_dry_run(limit: int = 40):
    """PREVIEW — the planned action for every LPD sales-order email in the 'Sales Orders' subfolder.
    Reads the PDF for our order ref + lines, validates vs Shopify + margin. Reads/parses only; moves
    and writes NOTHING (the attach + archive happen in /noeta/lpd/run)."""
    try:
        emails, _deps, plan = _lpd_plan(limit)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read the folder: {e}")
    slim, counts = _lpd_slim(plan)
    return {"ok": True, "supplier": "LPD", "folder": "Sales Orders", "dry_run": True,
            "live_enabled": _noeta_live_enabled(), "n_emails": len(emails), "counts": counts, "plan": slim}


@app.post("/noeta/lpd/run", dependencies=[Depends(require_key_or_statements)])
def noeta_lpd_run(limit: int = 40):
    """LIVE — execute the LPD plan: attach each validated confirmation to the Job column, post the
    short note, and MOVE the email to NV Resolved. Backorder / amended / unmatched → left in place.
    Idempotent + audited."""
    if not _noeta_live_enabled():
        raise HTTPException(status_code=403, detail="Live processing is switched off (NOETA_LIVE).")
    try:
        emails, deps, plan = _lpd_plan(limit)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read the folder: {e}")
    out = _noeta_execute(plan, deps, "LPD", _noeta_senders(emails))
    return {"ok": True, "supplier": "LPD", "live": True, **out}


def _ss_plan(limit=300):
    """(emails, deps, plan) for Southern Sheeting — scans both folders."""
    import supplier_confirm as scf
    emails = _noeta_emails_for(_SS_SENDERS, limit)
    deps = _LpdDryRunDeps(cost_key="southernsheeting")
    return emails, deps, scf.plan_ss_folder(emails, deps)


def _ss_slim(plan):
    slim = [{"order_no": p.get("order_no"), "action": p.get("action"), "plan": p.get("plan"),
             "subject": p.get("subject"), "reason": p.get("reason"), "eta": p.get("eta"),
             "validation": ({"verdict": p["validation"]["verdict"], "margin_pct": p["validation"].get("margin_pct"),
                             "issues": p["validation"].get("issues")} if p.get("validation") else None)}
            for p in plan]
    counts = {"archive": sum(1 for p in slim if (p["plan"] or "").startswith(("ARCHIVE", "SET Customer ETA"))),
              "flag": sum(1 for p in slim if (p["plan"] or "").startswith("FLAG"))}
    return slim, counts


@app.get("/noeta/ss/dry-run", dependencies=[Depends(require_key_or_statements)])
def noeta_ss_dry_run(limit: int = 40):
    """PREVIEW — the planned action for every Southern Sheeting email in the 'Sales Orders' subfolder.
    Confirmation → money-check (8% floor). 'Delivery Date Booked' → read the date. Any out-of-stock /
    back-order / delay wording on the email or PDF → flag. Reads/parses only."""
    try:
        emails, _deps, plan = _ss_plan(limit)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read the folder: {e}")
    slim, counts = _ss_slim(plan)
    return {"ok": True, "supplier": "Southern Sheeting", "folder": "Sales Orders", "dry_run": True,
            "live_enabled": _noeta_live_enabled(), "n_emails": len(emails), "counts": counts, "plan": slim}


@app.post("/noeta/ss/run", dependencies=[Depends(require_key_or_statements)])
def noeta_ss_run(limit: int = 40):
    """LIVE — execute the Southern Sheeting plan: set ETAs (booked), attach confirmations to the Job
    column, post the short note, and MOVE emails to NV Resolved. Delay/stock mentions, amendments and
    unmatched orders are left in place. Idempotent + audited."""
    if not _noeta_live_enabled():
        raise HTTPException(status_code=403, detail="Live processing is switched off (NOETA_LIVE).")
    try:
        emails, deps, plan = _ss_plan(limit)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read the folder: {e}")
    out = _noeta_execute(plan, deps, "Southern Sheeting", _noeta_senders(emails))
    return {"ok": True, "supplier": "Southern Sheeting", "live": True, **out}


# Generic confirmation suppliers (JB Kind, Vista, MB DIY, Roxor) — same PDF→validate→attach+archive
# shape, config-driven. Sender match + cost key per supplier; order ref from subject/body/PDF.
_SIMPLE_SENDERS = {
    "jbkind": ("jbkind.com",),
    "vista": ("vistaeng.co.uk",),
    "mbdiy": ("mbdiy.co.uk",),
    "roxor": ("roxorgroup.com",),
    "storm": ("sales@stormbuildingproducts.com",),   # sales@ only (accounts@/quotes@ aren't acks)
}
_SIMPLE_COST_KEY = {"jbkind": "jbkind", "vista": "vista", "mbdiy": "mbdecor", "roxor": "nuie", "storm": "storm"}


def _simple_plan(key, limit=300):
    import supplier_confirm as scf
    cfg = scf.SIMPLE_CONFIRM[key]
    emails = _noeta_emails_for(_SIMPLE_SENDERS[key], limit)
    deps = _LpdDryRunDeps(cost_key=_SIMPLE_COST_KEY[key])
    return emails, deps, scf.plan_simple_folder(emails, deps, cfg)


@app.get("/noeta/simple/{key}/dry-run", dependencies=[Depends(require_key_or_statements)])
def noeta_simple_dry_run(key: str, limit: int = 300):
    """PREVIEW for a generic confirmation supplier (jbkind/vista/mbdiy/roxor). Reads/parses only."""
    import supplier_confirm as scf
    if key not in _SIMPLE_SENDERS:
        raise HTTPException(status_code=404, detail=f"Unknown supplier '{key}'")
    try:
        emails, _deps, plan = _simple_plan(key, limit)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read the folder: {e}")
    slim, counts = _lpd_slim(plan)
    return {"ok": True, "supplier": scf.SIMPLE_CONFIRM[key]["name"], "key": key, "dry_run": True,
            "live_enabled": _noeta_live_enabled(), "n_emails": len(emails), "counts": counts, "plan": slim}


@app.post("/noeta/simple/{key}/run", dependencies=[Depends(require_key_or_statements)])
def noeta_simple_run(key: str, limit: int = 300):
    """LIVE for a generic confirmation supplier: validated → attach to Job + archive to NV Resolved."""
    import supplier_confirm as scf
    if key not in _SIMPLE_SENDERS:
        raise HTTPException(status_code=404, detail=f"Unknown supplier '{key}'")
    if not _noeta_live_enabled():
        raise HTTPException(status_code=403, detail="Live processing is switched off (NOETA_LIVE).")
    try:
        emails, deps, plan = _simple_plan(key, limit)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read the folder: {e}")
    out = _noeta_execute(plan, deps, scf.SIMPLE_CONFIRM[key]["name"], _noeta_senders(emails))
    return {"ok": True, "supplier": scf.SIMPLE_CONFIRM[key]["name"], "key": key, "live": True, **out}


def _deanta_plan(limit=300):
    """(emails, deps, plan) for Deanta dispatch confirmations — scans both folders."""
    import supplier_confirm as scf
    emails = _noeta_emails_for(("deanta.co.uk",), limit)
    deps = _LpdDryRunDeps(cost_key="deanta")
    return emails, deps, scf.plan_deanta_folder(emails, deps)


@app.get("/noeta/deanta/dry-run", dependencies=[Depends(require_key_or_statements)])
def noeta_deanta_dry_run(limit: int = 300):
    """PREVIEW — Deanta dispatch confirmations: read the delivery date → set Customer ETA + archive.
    Out-of-stock / questions / already-delivered / loss → flag. Reads/parses only."""
    try:
        emails, _deps, plan = _deanta_plan(limit)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read the folder: {e}")
    slim, counts = _ss_slim(plan)   # same shape (eta + archive/flag counts)
    return {"ok": True, "supplier": "Deanta", "folder": "No ETA + Sales Orders", "dry_run": True,
            "live_enabled": _noeta_live_enabled(), "n_emails": len(emails), "counts": counts, "plan": slim}


@app.post("/noeta/deanta/run", dependencies=[Depends(require_key_or_statements)])
def noeta_deanta_run(limit: int = 300):
    """LIVE — Deanta: set the Customer ETA (auto-emails the customer), attach the PDF to Job, archive."""
    if not _noeta_live_enabled():
        raise HTTPException(status_code=403, detail="Live processing is switched off (NOETA_LIVE).")
    try:
        emails, deps, plan = _deanta_plan(limit)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read the folder: {e}")
    out = _noeta_execute(plan, deps, "Deanta", _noeta_senders(emails))
    return {"ok": True, "supplier": "Deanta", "live": True, **out}


import re as _re_tp
_TP_PC_RE = _re_tp.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2})\b")


def _tp_norm_pc(pc):
    return _re_tp.sub(r"\s+", "", (pc or "").upper())


class _TpDeps:
    """Travis Perkins: build a {delivery-postcode: [TP orders]} map from the board once, so the
    planner can match an acknowledgement (which has no TSO order ref) by postcode + products."""
    def __init__(self):
        self._by_pc = None

    def _load(self):
        if self._by_pc is not None:
            return
        self._by_pc = {}
        q1 = ('query($b:ID!,$vals:[String!]!){items_page_by_column_values(limit:200,board_id:$b,'
              'columns:[{column_id:"dropdown_mkyqdeqd",column_values:$vals}]){cursor items{id '
              'column_values(ids:["text_mkv6z0nt","customer_address8"]){id text}}}}')
        qn = ('query($c:String!){next_items_page(cursor:$c,limit:200){cursor items{id '
              'column_values(ids:["text_mkv6z0nt","customer_address8"]){id text}}}}')
        try:
            data = ds._monday_gql(q1, {"b": _NOETA_ORDERS_BOARD, "vals": ["Travis Perkins"]})
        except Exception:  # noqa: BLE001
            return
        page = data.get("items_page_by_column_values") or {}
        items = list(page.get("items") or [])
        cursor, pages = page.get("cursor"), 1
        while cursor and pages < 4:                 # up to ~800 TP orders (covers the active ones)
            try:
                d2 = ds._monday_gql(qn, {"c": cursor})
            except Exception:  # noqa: BLE001
                break
            np = d2.get("next_items_page") or {}
            items += list(np.get("items") or [])
            cursor, pages = np.get("cursor"), pages + 1
        for it in items:
            cv = {c["id"]: (c.get("text") or "") for c in (it.get("column_values") or [])}
            m = _TP_PC_RE.search(cv.get("customer_address8") or "")
            if not m:
                continue
            self._by_pc.setdefault(_tp_norm_pc(m.group(1)), []).append(
                {"item_id": it.get("id"), "order_no": cv.get("text_mkv6z0nt")})

    def candidates(self, postcode):
        self._load()
        return self._by_pc.get(_tp_norm_pc(postcode), [])

    def order_lines(self, order_no):
        try:
            return ds.fetch_order_by_name_for_check(order_no)
        except Exception:  # noqa: BLE001
            return None


def _tp_plan(limit=300):
    """(emails, deps, plan) for Travis Perkins acknowledgements — scans both folders."""
    import supplier_confirm as scf
    emails = _noeta_emails_for(("travisperkins.co.uk",), limit)
    deps = _TpDeps()
    return emails, deps, scf.plan_tp_folder(emails, deps)


@app.get("/noeta/tp/dry-run", dependencies=[Depends(require_key_or_statements)])
def noeta_tp_dry_run(limit: int = 300):
    """PREVIEW — Travis Perkins acknowledgements: match by delivery postcode + products → set the
    Customer ETA from the delivery date (margin-checked). Ambiguous / non-stock / loss → flag."""
    try:
        emails, _deps, plan = _tp_plan(limit)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read the folder: {e}")
    slim, counts = _ss_slim(plan)
    return {"ok": True, "supplier": "Travis Perkins", "folder": "No ETA + Sales Orders", "dry_run": True,
            "live_enabled": _noeta_live_enabled(), "n_emails": len(emails), "counts": counts, "plan": slim}


@app.post("/noeta/tp/run", dependencies=[Depends(require_key_or_statements)])
def noeta_tp_run(limit: int = 300):
    """LIVE — Travis Perkins: set the Customer ETA (auto-emails the customer), SO Approved, archive.
    Only single, product-matched orders are actioned; everything else was flagged."""
    if not _noeta_live_enabled():
        raise HTTPException(status_code=403, detail="Live processing is switched off (NOETA_LIVE).")
    try:
        emails, deps, plan = _tp_plan(limit)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read the folder: {e}")
    out = _noeta_execute(plan, deps, "Travis Perkins", _noeta_senders(emails))
    return {"ok": True, "supplier": "Travis Perkins", "live": True, **out}


@app.get("/recon/pay-plan-config", dependencies=[Depends(require_key_or_statements)])
def recon_pay_plan_config_get():
    """The payment-plan settings for the editor: the default weekly threshold + the per-supplier
    overrides (threshold + weekly/monthly cadence)."""
    cfg = _pay_plan_config()
    sup = [{"name": v.get("name"), "threshold": v.get("threshold"), "cadence": v.get("cadence")}
           for v in cfg["suppliers"].values()]
    sup.sort(key=lambda s: str(s.get("name") or "").lower())
    return {"ok": True, "default_threshold": cfg["default_threshold"], "suppliers": sup}


class PayPlanCfgIn(BaseModel):
    default_threshold: float = 5000.0
    suppliers: list[dict] = []   # [{name, threshold, cadence}]


@app.post("/recon/pay-plan-config", dependencies=[Depends(require_statements_key)])
def recon_pay_plan_config_set(body: PayPlanCfgIn):
    """Save the payment-plan settings. Replaces the whole supplier list (each {name, threshold,
    cadence}); blank-named or non-numeric rows are dropped. Needs the Supabase config store."""
    import invoice_core as core
    try:
        import supabase_db
        if not supabase_db.configured():
            raise HTTPException(status_code=503, detail="Settings store not available.")
        default_threshold = max(0.0, float(body.default_threshold or 5000.0))
        suppliers = {}
        for row in (body.suppliers or []):
            name = (row.get("name") or "").strip()
            nk = core.norm_code(name)
            if not nk:
                continue
            try:
                thr = max(0.0, float(row.get("threshold")))
            except (TypeError, ValueError):
                continue
            cadence = "monthly" if str(row.get("cadence")).lower() == "monthly" else "weekly"
            suppliers[nk] = {"name": name, "threshold": thr, "cadence": cadence}
        supabase_db.config_set(_PAY_PLAN_KEY, {"default_threshold": default_threshold, "suppliers": suppliers})
        return {"ok": True, "default_threshold": default_threshold, "n_suppliers": len(suppliers)}
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't save the settings: {e}")


# ---- Manual ("on account") payments ----------------------------------------------------------
# Quick payments Daniela makes to a supplier on the go WITHOUT a remittance. They bring the supplier's
# balance down in the planner straight away, and sit on a "to remit" list until she's sent accounts the
# remittance for them (then she clears them). Stored as a Supabase config blob (small, cleared often).
_MANUAL_PAY_KEY = "manual_payments"


def _manual_payments_load() -> list:
    try:
        import supabase_db
        cfg = supabase_db.config_get(_MANUAL_PAY_KEY) if supabase_db.configured() else None
    except Exception:  # noqa: BLE001
        cfg = None
    return list((cfg or {}).get("rows") or [])


def _manual_payments_save(rows) -> None:
    import supabase_db
    supabase_db.config_set(_MANUAL_PAY_KEY, {"rows": rows})


class ManualPayIn(BaseModel):
    vendor_id: str = ""
    vendor_name: str = ""
    amount: float = 0.0
    date: str = ""
    reference: str = ""
    note: str = ""


@app.get("/recon/manual-payments", dependencies=[Depends(require_key_or_statements)])
def manual_payments_list(status: str = "open"):
    """Ad-hoc payments logged by hand. status=open (awaiting a remittance), remitted, or all."""
    rows = _manual_payments_load()
    if status in ("open", "remitted"):
        rows = [r for r in rows if (r.get("status") or "open") == status]
    rows.sort(key=lambda r: str(r.get("date") or r.get("created_at") or ""), reverse=True)
    total_open = round(sum(float(r.get("amount") or 0) for r in _manual_payments_load()
                           if (r.get("status") or "open") == "open"), 2)
    return {"ok": True, "payments": rows, "total_open": total_open}


@app.post("/recon/manual-payment", dependencies=[Depends(require_statements_key)])
def manual_payment_add(body: ManualPayIn):
    """Log a quick payment made outside the remittance flow. It immediately reduces what the planner
    shows as owed to that supplier, and lands on the 'to remit' list."""
    import uuid
    try:
        import supabase_db
        if not supabase_db.configured():
            raise HTTPException(status_code=503, detail="Store not available.")
        amt = round(float(body.amount or 0), 2)
        if amt <= 0:
            raise HTTPException(status_code=400, detail="Enter an amount greater than £0.")
        name = (body.vendor_name or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="Pick a supplier.")
        row = {"id": uuid.uuid4().hex[:12], "vendor_id": str(body.vendor_id or "").strip(),
               "vendor_name": name, "amount": amt,
               "date": (body.date or _dt.date.today().isoformat())[:10],
               "reference": (body.reference or "").strip(), "note": (body.note or "").strip(),
               "status": "open", "created_at": _dt.datetime.now().isoformat(timespec="seconds")}
        rows = _manual_payments_load()
        rows.append(row)
        _manual_payments_save(rows)
        return {"ok": True, "payment": row}
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't log the payment: {e}")


class ManualPayIdIn(BaseModel):
    id: str


@app.post("/recon/manual-payment/clear", dependencies=[Depends(require_statements_key)])
def manual_payment_clear(body: ManualPayIdIn):
    """Mark a logged payment as remitted (remittance sent to accounts) — removes it from the owed/to-remit
    figures but keeps it in history."""
    rows = _manual_payments_load()
    hit = False
    for r in rows:
        if r.get("id") == body.id:
            r["status"] = "remitted"
            r["cleared_at"] = _dt.datetime.now().isoformat(timespec="seconds")
            hit = True
    if not hit:
        raise HTTPException(status_code=404, detail="Payment not found.")
    _manual_payments_save(rows)
    return {"ok": True}


@app.post("/recon/manual-payment/delete", dependencies=[Depends(require_statements_key)])
def manual_payment_delete(body: ManualPayIdIn):
    """Delete a logged payment (entered by mistake)."""
    rows = _manual_payments_load()
    new = [r for r in rows if r.get("id") != body.id]
    if len(new) == len(rows):
        raise HTTPException(status_code=404, detail="Payment not found.")
    _manual_payments_save(new)
    return {"ok": True}


# ---- Aftersales booklet ----------------------------------------------------------------------
# A training reference for aftersales: every active supplier (from the Suppliers & Contacts board)
# with its account/contact details (read-only) PLUS editable aftersales fields the team fills in
# (return period, restocking fee, how to raise a return, who to contact…), and general training
# sections. Editable content is stored in the Supabase config `aftersales_booklet`.
_AFTERSALES_KEY = "aftersales_booklet"

# Pre-filled starting values for suppliers whose terms we already know (from their emails / terms).
# These SEED the editable fields — the team can overwrite and save; saved values always win. Keyed by
# norm_code(supplier group title).
_AFTERSALES_SEED = {
    "gap": {
        "return_period": "14 days from delivery",
        "restocking_fee": "10% restocking",
        "returns_carriage": "£45 redelivery / £35 collection; carriage £20.83 on orders under £150 net",
        "returns_process": "Arrange with GAP accounts / account manager; goods must be unused & resaleable.",
        "notes": "Online-reseller SLA — around 5 working day delivery.",
    },
    "squaredeal": {
        "return_period": "Report damages / shortages within 72 hours of delivery.",
        "restocking_fee": "10% handling / restocking fee on returns",
        "returns_carriage": "Unsellable items must be collected at our convenience / cost.",
        "returns_process": "Contact the branch to arrange (e.g. Swindon 01793 953551). Collections for James Hardie must be arranged before 4:00pm.",
        "condition": "SPECIAL ORDERS and JAMES HARDIE fibre-cement products are NON-REFUNDABLE.",
        "damaged_process": "Report any damages or shortages within 72 hours of delivery.",
        "returns_contact": "info@squaredealupvc.co.uk (or the processing branch)",
    },
    "nuieroxor": {
        "restocking_fee": "15% restocking fee",
        "returns_contact": "sales@roxorgroup.com",
        "notes": "Nuie / Ultra Finishing / Roxor Group.",
    },
}


def _aftersales_load() -> dict:
    try:
        import supabase_db
        return (supabase_db.config_get(_AFTERSALES_KEY) if supabase_db.configured() else None) or {}
    except Exception:  # noqa: BLE001
        return {}


@app.get("/aftersales", dependencies=[Depends(require_key)])
def aftersales_get():
    """The aftersales booklet: active suppliers (live from the Suppliers board) merged with the saved
    editable fields, plus the general training sections."""
    import invoice_core as core
    try:
        directory = ds.fetch_supplier_directory()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read the suppliers board: {e}")
    saved = _aftersales_load()
    sfields = saved.get("suppliers") or {}
    for d in directory:
        nk = core.norm_code(d.get("supplier"))
        d["fields"] = {**_AFTERSALES_SEED.get(nk, {}), **(sfields.get(nk) or {})}   # saved overrides seed
    return {"ok": True, "suppliers": directory, "general": saved.get("general") or {},
            "updated_at": saved.get("updated_at")}


class AftersalesSupplierIn(BaseModel):
    supplier: str
    fields: dict = {}


@app.post("/aftersales/supplier", dependencies=[Depends(require_key)])
def aftersales_save_supplier(body: AftersalesSupplierIn):
    """Save the editable aftersales fields for one supplier."""
    import invoice_core as core
    nk = core.norm_code(body.supplier)
    if not nk:
        raise HTTPException(status_code=400, detail="supplier required")
    try:
        import supabase_db
        if not supabase_db.configured():
            raise HTTPException(status_code=503, detail="Store not available.")
        cfg = _aftersales_load()
        cfg.setdefault("suppliers", {})[nk] = {k: str(v) for k, v in (body.fields or {}).items()}
        cfg["updated_at"] = _dt.datetime.now().isoformat(timespec="seconds")
        supabase_db.config_set(_AFTERSALES_KEY, cfg)
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't save: {e}")


class AftersalesGeneralIn(BaseModel):
    general: dict = {}


@app.post("/aftersales/general", dependencies=[Depends(require_key)])
def aftersales_save_general(body: AftersalesGeneralIn):
    """Save the general aftersales training sections."""
    try:
        import supabase_db
        if not supabase_db.configured():
            raise HTTPException(status_code=503, detail="Store not available.")
        cfg = _aftersales_load()
        cfg["general"] = {k: str(v) for k, v in (body.general or {}).items()}
        cfg["updated_at"] = _dt.datetime.now().isoformat(timespec="seconds")
        supabase_db.config_set(_AFTERSALES_KEY, cfg)
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't save: {e}")


# ---- Claims (Aftersales) Module — Phase 1 -----------------------------------------------------
# System of record for aftersales claims + returns. Record, lifecycle and money live here
# (Supabase, see docs/SUPABASE_CLAIMS.md); Monday only shows the case. No email is ever sent from
# here. The intake skill POSTs with a Bearer intake token; the hub UI uses the shared access key.
_INTAKE_KEY = (os.environ.get("TRADEHUB_INTAKE_KEY") or "").strip()


def require_claims(request: Request, authorization: str | None = Header(default=None),
                   x_tradehub_key: str | None = Header(default=None)):
    """Intake skill (Authorization: Bearer <TRADEHUB_INTAKE_KEY>) OR the normal hub auth."""
    if _INTAKE_KEY and authorization:
        tok = authorization[7:].strip() if authorization[:7].lower() == "bearer " else authorization.strip()
        if hmac.compare_digest(tok, _INTAKE_KEY):
            return
    return require_key(request, x_tradehub_key)


class ClaimIn(BaseModel):
    order_no: str
    type: str
    sub_order: str | None = None
    customer_name: str | None = None
    customer_email: str | None = None
    supplier: str | None = None
    reported_at: str | None = None
    reported_at_delivery: bool = False
    delivered_at: str | None = None
    photos: str | None = None
    source_message_ids: list[str] | None = None
    lines: list[dict] | None = None


class ClaimEventIn(BaseModel):
    kind: str
    summary: str
    actor: str = "skill"
    ref: str | None = None


class CreditLinkIn(BaseModel):
    credit_note_no: str
    amount_gbp: float
    supplier: str | None = None
    matched_by: str = "manual"
    invoice_match_id: str | None = None


class BackfillIn(BaseModel):
    order_nos: list[str]
    type: str | None = None


class CreditMatchIn(BaseModel):
    order_no: str
    amount_gbp: float
    credit_note_no: str
    supplier: str | None = None
    invoice_match_id: str | None = None


class LinkPendingIn(BaseModel):
    claim_id: str


class ReturnTermsIn(BaseModel):
    supplier: str
    customer_restocking_pct: float | None = None
    supplier_restocking_pct: float | None = None
    accepts_returns: bool | None = None
    notes: str | None = None


@app.post("/api/claims", dependencies=[Depends(require_claims)])
def claims_create(body: ClaimIn):
    """Create a claim (or fold into an open duplicate); runs enrichment + Monday sync."""
    import claims_core
    payload = {
        "order_no": body.order_no, "type": body.type, "sub_order": body.sub_order,
        "customer_name": body.customer_name, "customer_email": body.customer_email,
        "supplier": body.supplier, "reported_at": body.reported_at,
        "reported_at_delivery": body.reported_at_delivery, "delivered_at": body.delivered_at,
        "photos": body.photos, "source_message_ids": body.source_message_ids, "lines": body.lines,
    }
    try:
        return claims_core.create_claim(payload, actor="skill")
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't create claim: {e}")


@app.get("/api/claims", dependencies=[Depends(require_key)])
def claims_list(stage: str | None = None, supplier: str | None = None,
                order_no: str | None = None, open: bool = False):
    import supabase_db
    if not supabase_db.configured():
        return {"ok": True, "claims": []}
    rows = supabase_db.claims_list(stage=stage, supplier=supplier, order_no=order_no, open_only=open)
    return {"ok": True, "claims": rows}


@app.get("/api/claims/dashboard", dependencies=[Depends(require_key)])
def claims_dashboard():
    """Phase 2 dashboard: 7 views + the 9 alert conditions. Empty-safe until Supabase is wired."""
    import supabase_db, claims_core
    if not supabase_db.configured():
        return {"ok": True, "configured": False, "counts": {}, "today": [], "gone_quiet": [],
                "pipeline": {"stages": [], "suppliers": [], "grid": {}, "stage_totals": {}, "total": 0},
                "money_owed": [], "credit_review": [], "not_synced": [], "monthly": [], "alerts": {}}
    data = claims_core.dashboard()
    try:
        data["digest"] = claims_core.build_digest(data)
    except Exception:  # noqa: BLE001
        pass
    data["ok"] = True
    data["configured"] = True
    return data


@app.get("/api/claims/digest", dependencies=[Depends(require_key)])
def claims_digest():
    """Preview today's claims digest (read-only)."""
    import supabase_db, claims_core
    if not supabase_db.configured():
        return {"ok": True, "configured": False, "digest": None}
    return {"ok": True, "configured": True, "digest": claims_core.build_digest()}


@app.post("/api/claims/alerts/run", dependencies=[Depends(require_claims)])
def claims_alerts_run(dry_run: bool = True):
    """Run the daily alert actions. dry_run=true (default) changes nothing; live writes require
    dry_run=false AND env CLAIMS_ALERTS_LIVE. Never sends email. Make/cron calls this at 08:30."""
    import supabase_db, claims_core
    if not supabase_db.configured():
        return {"ok": True, "configured": False, "dry_run": dry_run, "actions": {}}
    res = claims_core.run_alerts(dry_run=dry_run)
    res["ok"] = True
    res["configured"] = True
    return res


@app.post("/api/claims/credit-match", dependencies=[Depends(require_claims)])
def claims_credit_match(body: CreditMatchIn):
    """Invoice matching posts a supplier credit note here. Auto-links one open claim within ±£1,
    otherwise queues it for manual review. Returns what happened."""
    import supabase_db, claims_core
    if not supabase_db.configured():
        return {"ok": True, "configured": False, "matched": False}
    res = claims_core.match_credit_note(body.order_no, body.amount_gbp, body.credit_note_no,
                                        supplier=body.supplier, invoice_match_id=body.invoice_match_id)
    res["ok"] = True
    return res


@app.get("/api/claims/credit-pending", dependencies=[Depends(require_key)])
def claims_credit_pending():
    import supabase_db
    if not supabase_db.configured():
        return {"ok": True, "pending": []}
    return {"ok": True, "pending": supabase_db.credit_pending_list(status="open")}


@app.post("/api/claims/credit-pending/{pid}/link", dependencies=[Depends(require_key)])
def claims_credit_pending_link(pid: str, body: LinkPendingIn):
    import claims_core
    full = claims_core.resolve_pending_credit(pid, body.claim_id)
    if not full:
        raise HTTPException(status_code=404, detail="Pending credit or claim not found")
    return {"ok": True, "claim": full}


@app.post("/api/claims/credit-pending/{pid}/dismiss", dependencies=[Depends(require_key)])
def claims_credit_pending_dismiss(pid: str):
    import claims_core
    if not claims_core.dismiss_pending_credit(pid):
        raise HTTPException(status_code=404, detail="Pending credit not found")
    return {"ok": True}


@app.get("/api/claims/return-terms", dependencies=[Depends(require_key)])
def claims_return_terms():
    import supabase_db, claims_core
    if not supabase_db.configured():
        return {"ok": True, "terms": []}
    return {"ok": True, "terms": claims_core.list_return_terms()}


@app.post("/api/claims/return-terms", dependencies=[Depends(require_key)])
def claims_return_terms_set(body: ReturnTermsIn):
    import claims_core
    fields = {k: v for k, v in body.dict().items() if k != "supplier" and v is not None}
    ok = claims_core.set_return_terms(body.supplier, fields)
    return {"ok": ok}


@app.get("/api/claims/{claim_id}", dependencies=[Depends(require_key)])
def claims_get(claim_id: str):
    import claims_core
    claim = claims_core.claim_full(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail="Claim not found")
    return {"ok": True, "claim": claim}


@app.patch("/api/claims/{claim_id}", dependencies=[Depends(require_key)])
def claims_patch(claim_id: str, body: dict):
    import claims_core
    try:
        claim = claims_core.patch_claim(claim_id, body or {}, actor="tradehub")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't update claim: {e}")
    if not claim:
        raise HTTPException(status_code=404, detail="Claim not found")
    return {"ok": True, "claim": claim}


@app.post("/api/claims/{claim_id}/events", dependencies=[Depends(require_claims)])
def claims_add_event(claim_id: str, body: ClaimEventIn):
    import claims_core
    ev = claims_core.add_event(claim_id, body.kind, body.summary, actor=body.actor, ref=body.ref)
    if ev is None:
        raise HTTPException(status_code=404, detail="Claim not found")
    return {"ok": True, "event": ev}


@app.post("/api/claims/{claim_id}/credit-links", dependencies=[Depends(require_key_or_statements)])
def claims_link_credit(claim_id: str, body: CreditLinkIn):
    import claims_core
    claim = claims_core.link_credit(claim_id, body.credit_note_no, body.amount_gbp,
                                    supplier=body.supplier, matched_by=body.matched_by,
                                    invoice_match_id=body.invoice_match_id)
    if not claim:
        raise HTTPException(status_code=404, detail="Claim not found")
    return {"ok": True, "claim": claim}


@app.post("/api/claims/backfill", dependencies=[Depends(require_key)])
def claims_backfill(body: BackfillIn):
    """Mirror existing Monday aftersales items into claims (the 8-Dec backfill). No Monday writes."""
    import claims_core
    out = []
    for ono in (body.order_nos or []):
        try:
            out.append({"order_no": ono, **claims_core.backfill_from_monday(ono, body.type)})
        except Exception as e:  # noqa: BLE001
            out.append({"order_no": ono, "error": str(e)})
    return {"ok": True, "results": out}


def _verify_monday_jwt(token: str, secret: str) -> bool:
    """Minimal HS256 check of the JWT Monday sends in the Authorization header."""
    import base64
    import hashlib
    try:
        tok = token[7:].strip() if token[:7].lower() == "bearer " else token.strip()
        head, pay, sig = tok.split(".")
        signing = (head + "." + pay).encode()
        expected = base64.urlsafe_b64encode(
            hmac.new(secret.encode(), signing, hashlib.sha256).digest()).rstrip(b"=")
        return hmac.compare_digest(expected, sig.encode())
    except Exception:  # noqa: BLE001
        return False


@app.post("/api/monday/webhook")
async def monday_webhook(request: Request):
    """Monday 'column value changed' for AfterSales / Customer Stage. Echoes the setup challenge."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if isinstance(body, dict) and "challenge" in body:
        return {"challenge": body["challenge"]}
    secret = (os.environ.get("MONDAY_SIGNING_SECRET") or "").strip()
    if secret and not _verify_monday_jwt(request.headers.get("authorization") or "", secret):
        raise HTTPException(status_code=401, detail="Bad Monday signature")
    import claims_core
    try:
        return claims_core.handle_monday_webhook(body)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Webhook error: {e}")


@app.post("/api/shopify/returns-webhook")
async def shopify_returns_webhook(request: Request):
    """Shopify return request/approve -> create a return case. Verifies the Shopify HMAC when
    SHOPIFY_WEBHOOK_SECRET is set. Idempotency is handled by claim dedupe on the order."""
    raw = await request.body()
    secret = (os.environ.get("SHOPIFY_WEBHOOK_SECRET") or "").strip()
    if secret:
        import base64
        import hashlib
        digest = base64.b64encode(hmac.new(secret.encode(), raw, hashlib.sha256).digest()).decode()
        sent = request.headers.get("x-shopify-hmac-sha256") or ""
        if not hmac.compare_digest(digest, sent):
            raise HTTPException(status_code=401, detail="Bad Shopify signature")
    import json as _json
    import supabase_db, claims_core
    if not supabase_db.configured():
        return {"ok": True, "configured": False}
    try:
        body = _json.loads(raw.decode() or "{}")
    except Exception:  # noqa: BLE001
        body = {}
    try:
        return claims_core.create_return_from_shopify(body)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Return webhook error: {e}")


# ---- Review Requests -------------------------------------------------------------------------
import threading as _threading
import time as _time

_REVIEWS_KEY = "reviews_config"
_REVIEWS_SUPP_KEY = "reviews_suppression"
_REVIEWS_LOG_KEY = "reviews_sendlog"
_REVIEW_FROM_DEFAULT = "hello@tradesuperstoreonline.co.uk"
_REVIEWS_API_BASE = (os.environ.get("TRADEHUB_API_BASE") or "https://tradehub-api-dlib.onrender.com").rstrip("/")
_REVIEWS_CACHE = {"at": None, "raw": None}
_REVIEWS_SEND = {"running": False, "done": 0, "total": 0, "ok": 0, "failed": 0, "started": None, "finished": None, "last_error": None}

_REVIEWS_CFG_DEFAULT = {
    "from_mailbox": _REVIEW_FROM_DEFAULT, "reply_to": _REVIEW_FROM_DEFAULT,
    "subject": "How did we do, {{first_name}}?", "review_link": "",
    "throttle_per_min": 20, "batch_cap": 100,
    "window_days": 60, "max_gap": 5, "max_updates": 3, "include_b": True,
}

_REVIEW_EMAIL_HTML = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head><body style="margin:0;padding:0;background:#f4f5f7;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse:collapse;width:100%;background:#f4f5f7;"><tr><td style="padding:24px 12px;text-align:center;">
<table role="presentation" width="620" cellpadding="0" cellspacing="0" border="0" style="border-collapse:collapse;width:620px;max-width:620px;margin:0 auto;background:#ffffff;border:1px solid #e5e7eb;border-radius:12px;overflow:hidden;font-family:Arial,Helvetica,sans-serif;text-align:left;">
<tr><td style="height:4px;background:#ff6a00;font-size:0;line-height:4px;">&nbsp;</td></tr>
<tr><td style="background:#ffffff;padding:22px 28px 4px 28px;text-align:right;"><img src="cid:tsologo" width="130" alt="Trade Superstore Online" style="display:inline-block;width:130px;max-width:130px;height:auto;border:0;"></td></tr>
<tr><td style="padding:14px 32px 6px 32px;font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.6;color:#222222;">
<p style="margin:0 0 16px;font-size:18px;font-weight:bold;color:#111111;">Hi {{first_name}},</p>
<p style="margin:0 0 16px;">I hope everything arrived safely with order <b>{{order_no}}</b> and you're pleased with it.</p>
<p style="margin:0 0 16px;">We're a small, hands-on team here at Trade Superstore Online, and a quick review makes a <b>real</b> difference to us. It helps other customers shop with confidence &mdash; and it means a lot to the person who personally looked after your order, as our team are recognised and rewarded for the feedback they earn. So a few kind words genuinely go a long way for someone here.</p>
<p style="margin:0 0 4px;">If you've got 30 seconds, we'd be really grateful if you'd share how we did:</p>
</td></tr>
<tr><td style="padding:20px 32px 26px 32px;text-align:center;">
<a href="{{review_link}}" target="_blank" style="display:inline-block;background-color:#ff6a00;padding:14px 34px;font-family:Arial,Helvetica,sans-serif;font-size:16px;font-weight:bold;color:#ffffff;text-decoration:none;border-radius:8px;">Leave a quick review</a>
</td></tr>
<tr><td style="padding:0 32px 8px 32px;font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.6;color:#222222;">
<p style="margin:0 0 4px;">Thank you &mdash; it really does help, and it won't take long.</p>
<p style="margin:0 0 2px;">With thanks,</p>
<p style="margin:0 0 22px;font-weight:bold;">The Trade Superstore Online team</p>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse:collapse;width:100%;background:#f7f8fa;border:1px solid #e5e7eb;border-radius:8px;"><tr><td style="padding:14px 16px;font-family:Arial,Helvetica,sans-serif;font-size:14px;line-height:1.55;color:#444444;"><b style="color:#222222;">Was anything not quite right?</b> Just hit reply and tell us &mdash; we'd much rather hear from you and put it right.</td></tr></table>
</td></tr>
<tr><td style="padding:20px 0 0 0;"><img src="cid:tsoteam" width="620" alt="The Trade Superstore Online team" style="display:block;width:100%;max-width:620px;height:auto;border:0;"></td></tr>
<tr><td style="padding:20px 32px 26px 32px;border-top:1px solid #eeeeee;font-family:Arial,Helvetica,sans-serif;">
<p style="margin:0 0 8px;font-size:12px;color:#8a8a8f;line-height:1.5;">Trade Superstore Online &middot; TSO UK Ltd, Unit 8, Tomlinson Industrial Estate, Alfreton Road, Derby, DE21 4ED &middot; <a href="mailto:hello@tradesuperstoreonline.co.uk" style="color:#8a8a8f;">hello@tradesuperstoreonline.co.uk</a> &middot; 0333 090 9217</p>
<p style="margin:0;font-size:12px;color:#a7a7ac;line-height:1.5;">You're receiving this because you recently ordered from us. <a href="{{unsubscribe_link}}" style="color:#a7a7ac;text-decoration:underline;">Unsubscribe</a>.</p>
</td></tr></table></td></tr></table></body></html>"""


def _reviews_cfg():
    cfg = dict(_REVIEWS_CFG_DEFAULT)
    try:
        import supabase_db
        if supabase_db.configured():
            saved = supabase_db.config_get(_REVIEWS_KEY) or {}
            cfg.update({k: v for k, v in saved.items() if v is not None})
    except Exception:  # noqa: BLE001
        pass
    return cfg


def _reviews_suppression() -> set:
    try:
        import supabase_db
        if supabase_db.configured():
            return {str(e).strip().lower() for e in ((supabase_db.config_get(_REVIEWS_SUPP_KEY) or {}).get("emails") or [])}
    except Exception:  # noqa: BLE001
        pass
    return set()


def _reviews_suppress_add(email: str):
    import supabase_db
    cur = (supabase_db.config_get(_REVIEWS_SUPP_KEY) or {}) if supabase_db.configured() else {}
    emails = {str(e).strip().lower() for e in (cur.get("emails") or [])}
    emails.add(str(email).strip().lower())
    supabase_db.config_set(_REVIEWS_SUPP_KEY, {"emails": sorted(emails)})


def _reviews_log_add(entries: list):
    try:
        import supabase_db
        if not supabase_db.configured():
            return
        cur = (supabase_db.config_get(_REVIEWS_LOG_KEY) or {}).get("rows") or []
        supabase_db.config_set(_REVIEWS_LOG_KEY, {"rows": (entries + cur)[:2000]})
    except Exception:  # noqa: BLE001
        pass


_REVIEW_LOGO_URL = "https://www.tradesuperstoreonline.co.uk/cdn/shop/files/TSO_Logo_224x126.png?v=1767471702"
_REVIEW_TEAM_URL = "https://cdn.shopify.com/s/files/1/0444/8675/4460/files/AVI06394.jpg?v=1794232582&width=800"
_REVIEW_IMG_SOURCES = [
    {"cid": "tsologo", "name": "logo.png", "url": _REVIEW_LOGO_URL},
    {"cid": "tsoteam", "name": "team.jpg", "url": _REVIEW_TEAM_URL},
]
_REVIEW_IMAGES_CACHE = {"imgs": None}


def _review_inline_images():
    """Fetch the logo + team photo once, base64, so every review email can EMBED them inline (they
    then show on mobile without 'load remote images'). All-or-nothing: returns [] if either fetch
    fails, and the caller falls back to remote <img> URLs."""
    if _REVIEW_IMAGES_CACHE["imgs"] is not None:
        return _REVIEW_IMAGES_CACHE["imgs"]
    import base64 as _b64
    import requests as _rq
    out = []
    for s in _REVIEW_IMG_SOURCES:
        try:
            r = _rq.get(s["url"], timeout=20)
            r.raise_for_status()
            ct = (r.headers.get("Content-Type") or "image/png").split(";")[0].strip()
            out.append({"cid": s["cid"], "name": s["name"], "contentType": ct,
                        "content_b64": _b64.b64encode(r.content).decode()})
        except Exception:  # noqa: BLE001
            return []            # incomplete set — don't embed a partial lot; use remote URLs instead
    _REVIEW_IMAGES_CACHE["imgs"] = out
    return out


def _review_render(row, cfg):
    import review_requests as rr
    import urllib.parse as _up
    fn = rr.first_name(row.get("name"))
    ono = row.get("order_no") or ""
    link = cfg.get("review_link") or "#"
    unsub = f"{_REVIEWS_API_BASE}/reviews/unsubscribe?e={_up.quote((row.get('email') or '').strip())}"
    subject = (cfg.get("subject") or "How did we do, {{first_name}}?").replace("{{first_name}}", fn).replace("{{order_no}}", ono)
    html = (_REVIEW_EMAIL_HTML.replace("{{first_name}}", fn).replace("{{order_no}}", ono)
            .replace("{{review_link}}", link).replace("{{unsubscribe_link}}", unsub))
    imgs = _review_inline_images()
    if not imgs:    # embedding unavailable — point the <img>s at the remote URLs so they still resolve
        html = html.replace("cid:tsologo", _REVIEW_LOGO_URL).replace("cid:tsoteam", _REVIEW_TEAM_URL)
    return subject, html, imgs


def _reviews_raw(refresh=False):
    import review_requests as rr
    now = _dt.datetime.now()
    fresh = (_REVIEWS_CACHE["raw"] is not None and _REVIEWS_CACHE["at"]
             and (now - _REVIEWS_CACHE["at"]).total_seconds() < 1800)   # 30-min cache: fewer Monday pulls
    if refresh or not fresh:
        _REVIEWS_CACHE["raw"] = rr.fetch_raw()
        _REVIEWS_CACHE["at"] = now
    return _REVIEWS_CACHE["raw"]


def _reviews_apply_update_filter(res, max_updates):
    """Apply the manual-updates filter to the shortlist only. The bulk pull omits updates (Monday
    flakes on that field at scale), so we fetch them here for just the qualifying rows and drop any
    with >max_updates manual (human) updates. Tolerant — if Monday can't return updates, nobody is
    excluded on that basis rather than failing the whole list."""
    import review_requests as rr
    rows = res.get("rows") or []
    if not rows:
        return res
    try:
        counts = rr.fetch_updates([r["item_id"] for r in rows])
    except Exception:  # noqa: BLE001
        return res
    kept = []
    for r in rows:
        n = counts.get(str(r["item_id"]))
        if n is not None:
            r["n_updates"] = n
        if n is not None and n > max_updates:
            res["excluded"]["updates_4plus"] = res["excluded"].get("updates_4plus", 0) + 1
            continue
        kept.append(r)
    res["rows"] = kept
    res["counts"] = {"A": sum(1 for r in kept if r["tier"] == "A"),
                     "B": sum(1 for r in kept if r["tier"] == "B"), "total": len(kept)}
    return res


@app.get("/reviews", dependencies=[Depends(require_key)])
def reviews_get(window_days: int = 60, max_gap: int = 5, max_updates: int = 3,
                include_b: bool = True, refresh: int = 0, delivered: str = ""):
    """The qualifying review-request list for the given filters (Tier A/B) + exclusion-reason counts.
    The Monday pull is cached 30 minutes (pass refresh=1 to force a fresh pull). `delivered` is an
    optional comma list of Delivery-status labels that count as delivered (default 'Delivered')."""
    import review_requests as rr
    try:
        raw = _reviews_raw(refresh=bool(refresh))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read the Orders board: {e}")
    delivered_statuses = [s.strip() for s in delivered.split(",") if s.strip()] or None
    res = rr.build(window_days=window_days, max_gap=max_gap, max_updates=max_updates,
                   include_b=include_b, suppression=_reviews_suppression(), raw=raw,
                   delivered_statuses=delivered_statuses)
    res = _reviews_apply_update_filter(res, max_updates)   # manual-updates filter on the shortlist only
    # How many times each customer has ALREADY been sent a review email (from the send log) — so we
    # can show it and let her deselect anyone who's had one before (even for a different order).
    try:
        import supabase_db
        log = (supabase_db.config_get(_REVIEWS_LOG_KEY) or {}).get("rows") or [] if supabase_db.configured() else []
    except Exception:  # noqa: BLE001
        log = []
    sent_count = {}
    for e in log:
        if (e.get("status") == "sent"):
            k = (e.get("email") or "").strip().lower()
            if k:
                sent_count[k] = sent_count.get(k, 0) + 1
    for row in res["rows"]:
        row["times_emailed"] = sent_count.get((row.get("email") or "").strip().lower(), 0)
    return {"ok": True, **res, "config": _reviews_cfg(),
            "cached_at": _REVIEWS_CACHE["at"].isoformat() if _REVIEWS_CACHE["at"] else None}


class ReviewsTestIn(BaseModel):
    emails: list[str] = []


@app.post("/reviews/send-test", dependencies=[Depends(require_key)])
def reviews_send_test(body: ReviewsTestIn):
    """Send up to 3 sample review emails to the addresses you type in (never to customers)."""
    cfg = _reviews_cfg()
    if not (cfg.get("review_link") or "").strip():
        raise HTTPException(status_code=400, detail="Set the review link first.")
    addrs = [e.strip() for e in (body.emails or []) if e.strip()][:3]
    if not addrs:
        raise HTTPException(status_code=400, detail="Enter at least one test address.")
    sent, errs = [], []
    for a in addrs:
        subject, html, imgs = _review_render({"name": "Alex Sample", "order_no": "TEST-1234", "email": a}, cfg)
        # Unique subject per test so phones don't thread them together (you'd otherwise keep opening an
        # old copy at the top of the thread). Real sends keep the normal subject.
        test_subject = f"[TEST {_dt.datetime.now().strftime('%H:%M')}] {subject}"
        try:
            ds.send_html_email(cfg["from_mailbox"], a, test_subject, html, reply_to=cfg.get("reply_to"), inline_images=imgs)
            sent.append(a)
        except Exception as e:  # noqa: BLE001
            errs.append(f"{a}: {str(e)[:120]}")
    return {"ok": not errs, "sent": sent, "errors": errs}


class ReviewsSendIn(BaseModel):
    item_ids: list[str] = []
    window_days: int = 60
    max_gap: int = 5
    max_updates: int = 3
    include_b: bool = True
    delivered: list[str] = []


def _reviews_send_worker(rows, cfg):
    import review_requests as rr
    delay = 60.0 / max(1, int(cfg.get("throttle_per_min") or 20))
    log, flushed = [], 0
    _FLUSH_EVERY = 10          # persist to the send log every 10 emails (not just at the end) so the
                               # Emailed list updates live AND a mid-send instance restart can't lose
                               # a whole batch of already-sent emails.

    def _flush():
        nonlocal flushed
        if len(log) > flushed:
            _reviews_log_add(log[flushed:])   # prepends just the new delta to the stored log
            flushed = len(log)

    try:
        for row in rows:
            if not _REVIEWS_SEND["running"]:
                break
            email = (row.get("email") or "").strip()
            ts = _dt.datetime.now().isoformat(timespec="seconds")
            try:
                subject, html, imgs = _review_render(row, cfg)
                ds.send_html_email(cfg["from_mailbox"], email, subject, html, reply_to=cfg.get("reply_to"), inline_images=imgs)
                try:
                    rr.mark_sent(row.get("item_id"))
                except Exception:  # noqa: BLE001 — email sent; Monday write-back is best-effort
                    pass
                _REVIEWS_SEND["ok"] += 1
                log.append({"at": ts, "order_no": row.get("order_no"), "email": email, "status": "sent", "error": ""})
            except Exception as e:  # noqa: BLE001
                _REVIEWS_SEND["failed"] += 1
                _REVIEWS_SEND["last_error"] = str(e)[:160]
                log.append({"at": ts, "order_no": row.get("order_no"), "email": email, "status": "failed", "error": str(e)[:160]})
            _REVIEWS_SEND["done"] += 1
            if len(log) - flushed >= _FLUSH_EVERY:
                _flush()
            _time.sleep(delay)
    finally:
        _flush()
        _REVIEWS_SEND["running"] = False
        _REVIEWS_SEND["finished"] = _dt.datetime.now().isoformat(timespec="seconds")


@app.post("/reviews/send", dependencies=[Depends(require_key)])
def reviews_send(body: ReviewsSendIn):
    """Send review emails to the SELECTED orders (by Monday item id). The frontend gates this behind a
    confirm step. Re-checks every recipient against the filters AND suppression from a FRESH pull, caps
    the batch, and throttles. Runs in the background — poll /reviews/send-status."""
    import review_requests as rr
    if _REVIEWS_SEND["running"]:
        raise HTTPException(status_code=409, detail="A send is already running.")
    cfg = _reviews_cfg()
    if not (cfg.get("review_link") or "").strip():
        raise HTTPException(status_code=400, detail="Set the review link first.")
    want = {str(i) for i in (body.item_ids or [])}
    if not want:
        raise HTTPException(status_code=400, detail="No orders selected.")
    try:
        raw = _reviews_raw(refresh=True)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read the Orders board: {e}")
    res = rr.build(window_days=body.window_days, max_gap=body.max_gap, max_updates=body.max_updates,
                   include_b=body.include_b, suppression=_reviews_suppression(), raw=raw,
                   delivered_statuses=([s.strip() for s in body.delivered if s.strip()] or None))
    res = _reviews_apply_update_filter(res, body.max_updates)   # re-check manual updates on the shortlist
    rows = [r for r in res["rows"] if str(r.get("item_id")) in want]
    cap = int(cfg.get("batch_cap") or 100)
    capped = len(rows) > cap
    rows = rows[:cap]
    if not rows:
        raise HTTPException(status_code=400, detail="None of the selected orders still qualify to send.")
    _REVIEWS_SEND.update({"running": True, "done": 0, "total": len(rows), "ok": 0, "failed": 0,
                          "started": _dt.datetime.now().isoformat(timespec="seconds"), "finished": None, "last_error": None})
    _threading.Thread(target=_reviews_send_worker, args=(rows, cfg), daemon=True).start()
    return {"ok": True, "total": len(rows), "capped": capped}


@app.post("/reviews/send-stop", dependencies=[Depends(require_key)])
def reviews_send_stop():
    _REVIEWS_SEND["running"] = False
    return {"ok": True}


@app.get("/reviews/send-status", dependencies=[Depends(require_key)])
def reviews_send_status():
    return {"ok": True, **_REVIEWS_SEND}


@app.get("/reviews/log", dependencies=[Depends(require_key)])
def reviews_log(limit: int = 200):
    try:
        import supabase_db
        rows = (supabase_db.config_get(_REVIEWS_LOG_KEY) or {}).get("rows") or [] if supabase_db.configured() else []
    except Exception:  # noqa: BLE001
        rows = []
    return {"ok": True, "rows": rows[:max(1, min(int(limit or 200), 2000))]}


@app.get("/reviews/emailed", dependencies=[Depends(require_key)])
def reviews_emailed():
    """Everyone who has had a review email, grouped by how many times they've been emailed
    (Emailed 1 / Emailed 2 / Emailed 3+). Built from the send log, one row per customer email."""
    try:
        import supabase_db
        rows = (supabase_db.config_get(_REVIEWS_LOG_KEY) or {}).get("rows") or [] if supabase_db.configured() else []
    except Exception:  # noqa: BLE001
        rows = []
    agg = {}
    for r in rows:
        if (r.get("status") or "") != "sent":
            continue
        e = (r.get("email") or "").strip().lower()
        if not e:
            continue
        a = agg.setdefault(e, {"email": r.get("email") or e, "count": 0, "last_sent": None, "orders": []})
        a["count"] += 1
        at = (r.get("at") or "")
        if at and (not a["last_sent"] or at > a["last_sent"]):
            a["last_sent"] = at
        ono = r.get("order_no")
        if ono and ono not in a["orders"]:
            a["orders"].append(ono)
    people = sorted(agg.values(), key=lambda x: (-x["count"], x["last_sent"] or ""))
    b1 = [p for p in people if p["count"] == 1]
    b2 = [p for p in people if p["count"] == 2]
    b3 = [p for p in people if p["count"] >= 3]
    return {"ok": True, "total_people": len(people), "total_sends": sum(p["count"] for p in people),
            "emailed_1": b1, "emailed_2": b2, "emailed_3plus": b3}


class ReviewsCfgIn(BaseModel):
    from_mailbox: str | None = None
    reply_to: str | None = None
    subject: str | None = None
    review_link: str | None = None
    throttle_per_min: int | None = None
    batch_cap: int | None = None


@app.get("/reviews/config", dependencies=[Depends(require_key)])
def reviews_config_get():
    return {"ok": True, "config": _reviews_cfg(), "suppression_count": len(_reviews_suppression())}


@app.post("/reviews/config", dependencies=[Depends(require_key)])
def reviews_config_set(body: ReviewsCfgIn):
    try:
        import supabase_db
        if not supabase_db.configured():
            raise HTTPException(status_code=503, detail="Store not available.")
        cur = supabase_db.config_get(_REVIEWS_KEY) or {}
        for k in ("from_mailbox", "reply_to", "subject", "review_link"):
            v = getattr(body, k)
            if v is not None:
                cur[k] = v.strip()
        if body.throttle_per_min is not None:
            cur["throttle_per_min"] = max(1, min(int(body.throttle_per_min), 120))
        if body.batch_cap is not None:
            cur["batch_cap"] = max(1, min(int(body.batch_cap), 500))
        supabase_db.config_set(_REVIEWS_KEY, cur)
        return {"ok": True, "config": _reviews_cfg()}
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't save: {e}")


class ReviewsSuppIn(BaseModel):
    email: str
    remove: bool = False


@app.get("/reviews/suppression", dependencies=[Depends(require_key)])
def reviews_suppression_get():
    return {"ok": True, "emails": sorted(_reviews_suppression())}


@app.post("/reviews/suppression", dependencies=[Depends(require_key)])
def reviews_suppression_set(body: ReviewsSuppIn):
    e = (body.email or "").strip().lower()
    if not e:
        raise HTTPException(status_code=400, detail="email required")
    try:
        import supabase_db
        if not supabase_db.configured():
            raise HTTPException(status_code=503, detail="Store not available.")
        cur = supabase_db.config_get(_REVIEWS_SUPP_KEY) or {}
        emails = {str(x).strip().lower() for x in (cur.get("emails") or [])}
        emails.discard(e) if body.remove else emails.add(e)
        supabase_db.config_set(_REVIEWS_SUPP_KEY, {"emails": sorted(emails)})
        return {"ok": True, "count": len(emails)}
    except HTTPException:
        raise
    except Exception as ex:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't save: {ex}")


@app.get("/reviews/unsubscribe")
def reviews_unsubscribe(e: str = ""):
    """PUBLIC — a customer clicking Unsubscribe. Adds them to the suppression list (always checked
    before any send) and shows a small confirmation page."""
    addr = (e or "").strip()
    done = False
    if addr:
        try:
            _reviews_suppress_add(addr)
            done = True
        except Exception:  # noqa: BLE001
            done = False
    msg = ("You've been unsubscribed — we won't email you again." if done
           else "We couldn't process that automatically. Please email hello@tradesuperstoreonline.co.uk and we'll remove you.")
    html = ("<!doctype html><html><body style=\"font-family:-apple-system,Segoe UI,Arial,sans-serif;"
            "background:#f4f4f5;padding:40px;text-align:center;color:#21242b;\">"
            "<div style=\"max-width:460px;margin:0 auto;background:#fff;border-radius:14px;padding:30px;"
            "border:1px solid #e6e6e8;\"><div style=\"height:5px;background:#ff6a00;border-radius:3px;"
            "margin:-30px -30px 24px;\"></div>"
            f"<h2 style=\"margin:0 0 10px;\">Trade Superstore Online</h2><p style=\"color:#555;\">{msg}</p>"
            "</div></body></html>")
    return HTMLResponse(content=html)


class RemitIn(BaseModel):
    supplier: str = ""
    vendor_id: str = ""          # QB vendor id — so applied credits are remembered against it
    ref: str = ""
    to_email: str = ""
    total: float = 0.0
    inv_lines: list[dict] = []   # selected pay_lines
    credits: list[dict] = []     # credit notes to net off


@app.post("/recon/remittance", dependencies=[Depends(require_statements_key)])
def recon_remittance(body: RemitIn):
    """Build the branded remittance-advice PDF and EMAIL it to the supplier — sent direct from Accounts
    and saved to Sent (Mail.Send, Daniela 2026-11-11); falls back to a Drafts copy only if the send
    fails. Returns the PDF (base64) to download too."""
    import base64
    ref = (body.ref or "").strip() or "REM"
    pdf_lines = [{"bill_no": l.get("bill_no") or l.get("inv"), "bill_date": l.get("inv_date"),
                  "due_date": l.get("due_date"), "original": l.get("amt"),
                  "balance": l.get("balance") if l.get("balance") is not None else l.get("amt"),
                  "payment": l.get("amt")} for l in (body.inv_lines or [])]
    pdf_lines += [{"bill_no": "CN " + str(c.get("ref") or ""), "bill_date": c.get("date"),
                   "due_date": None, "original": c.get("amount"), "balance": c.get("amount"),
                   "payment": c.get("amount")} for c in (body.credits or [])]
    if not pdf_lines:
        return {"ok": False, "detail": "nothing selected for the remittance"}
    try:
        pdf = ds.build_remittance_pdf(body.supplier, ref, _dt.date.today().strftime("%d/%m/%Y"),
                                      pdf_lines, round(body.total, 2))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't build the remittance PDF: {e}")
    pdf_name = ("Remittance_Advice_" + _re.sub(r"[^A-Za-z0-9]+", "_", ref).strip("_")
                + "_from_Trade_Superstore_Online.pdf")
    cover = (f"Hi,\n\nPlease find attached our remittance advice ({ref}) for a total of "
             f"£{body.total:,.2f}.\n\nKind regards,\nDaniela Ivanova\nTrade Superstore Online")
    cover_html = (_p("Hi,")
                  + _p(f"Please find attached our remittance advice (<strong>{_esc(ref)}</strong>) for "
                       f"a total of <strong>£{body.total:,.2f}</strong>.")
                  + _p("If anything doesn't look right, just let us know and we'll get it sorted."))
    sent, draft_link = False, None
    if (body.to_email or "").strip():
        try:
            # Mail.Send: remittances SEND DIRECT (house style + signature) + save to Sent — fall back to
            # a Drafts copy if the send fails, so the PDF is never lost.
            ds.send_supplier_message(_ACCOUNTS_MAILBOX, body.to_email.strip(),
                                     f"Remittance Advice — {ref}", cover_html,
                                     pdf_bytes=pdf, pdf_name=pdf_name)
            sent = True
        except Exception:  # noqa: BLE001
            try:
                draft_link = ds.send_supplier_message(_ACCOUNTS_MAILBOX, body.to_email.strip(),
                                                      f"Remittance Advice — {ref}", cover_html,
                                                      pdf_bytes=pdf, pdf_name=pdf_name, draft=True)
            except Exception:  # noqa: BLE001
                draft_link = None     # still return the PDF so it can be downloaded/sent manually
    # NOTE: emailing a remittance deliberately does NOT mark credit notes as used. The PDF shows the
    # credits netted off, but they're only recorded as used when the payment is actually recorded in
    # QuickBooks (/recon/pay), so a remittance that's edited or never acted on doesn't consume a credit.
    return {"ok": True, "pdf_b64": base64.b64encode(pdf).decode(), "pdf_name": pdf_name,
            "sent": sent, "draft_link": draft_link, "to_email": (body.to_email or "").strip(),
            "credits_applied": 0}


class CreditApplyIn(BaseModel):
    vendor_id: str = ""
    credits: list[dict] = []     # [{ref, amount, date}]
    remit_ref: str = ""


@app.post("/recon/credit-apply", dependencies=[Depends(require_statements_key)])
def recon_credit_apply(body: CreditApplyIn):
    """Manually mark credit notes as applied (used) for a vendor, so they drop off future statements."""
    try:
        n = ds.applied_credits_mark(body.vendor_id, body.credits, remit_ref=body.remit_ref or "manual")
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't mark credits applied: {e}")
    return {"ok": True, "applied": n}


@app.post("/recon/credit-unapply", dependencies=[Depends(require_statements_key)])
def recon_credit_unapply(body: CreditApplyIn):
    """Undo — put credit notes back in play (remove them from the applied ledger)."""
    try:
        n = ds.applied_credits_unmark(body.vendor_id, body.credits)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't un-apply credits: {e}")
    return {"ok": True, "unapplied": n}


class QueryMissingIn(BaseModel):
    supplier: str = ""
    to_email: str = ""
    statement_date: str = ""
    lines: list[dict] = []   # [{invoice, inv_date, amount, order}] for invoices we have no record of


@app.post("/recon/query-missing", dependencies=[Depends(require_statements_key)])
def recon_query_missing(body: QueryMissingIn):
    """Draft an Outlook email to the supplier's accounts team asking them to send copies of the
    invoices that are on their statement but that we have NO record of (not in QuickBooks, not on
    Monday, not in the mailbox). Never auto-sent — lands in Drafts for review. Returns the draft link
    and the email body so it can be copied if Outlook drafting is unavailable."""
    lines = [l for l in (body.lines or []) if (l.get("invoice") or "").strip()]
    if not lines:
        return {"ok": False, "detail": "No invoices selected to query."}
    sup = (body.supplier or "the supplier").strip()
    total = round(sum(float(l.get("amount") or 0) for l in lines), 2)
    stmt = (body.statement_date or "").strip()
    rows = []
    for l in lines:
        inv = (l.get("invoice") or "").strip()
        dt = (l.get("inv_date") or "").strip()
        amt = float(l.get("amount") or 0)
        bits = [f"  • {inv}"]
        if dt:
            bits.append(dt)
        bits.append(f"£{amt:,.2f}")
        rows.append("   ".join(bits))
    subject = f"Missing invoices — {sup} statement" + (f" dated {stmt}" if stmt else "")
    body_txt = (
        "Hi,\n\n"
        f"We're reconciling your statement{f' dated {stmt}' if stmt else ''} and the "
        f"{len(lines)} invoice(s) below appear on it, but we have no record of ever receiving them. "
        "Please could your accounts team send us copies so we can get them checked and paid?\n\n"
        + "\n".join(rows)
        + f"\n\nTotal queried: £{total:,.2f}\n\n"
        "Many thanks,\nTrade Superstore Online\nAccounts"
    )
    draft_link = None
    if (body.to_email or "").strip():
        try:
            draft_link = ds.create_supplier_draft(_ACCOUNTS_MAILBOX, body.to_email.strip(),
                                                  subject, body_txt)
        except Exception:  # noqa: BLE001
            draft_link = None     # still return the text so it can be copied/sent manually
    return {"ok": True, "draft_link": draft_link, "to_email": (body.to_email or "").strip(),
            "subject": subject, "body": body_txt, "n": len(lines), "total": total}


# ---- Statement notes + paying/holding draft (Daniela 2026-12-07) --------------------------------
def _recon_notes_get(vendor_id: str) -> dict:
    """Per-invoice notes for a supplier's statement recon, kept in app_config (no new table).
    {invoice_no: {note, on_monday, at}}."""
    import supabase_db
    try:
        return supabase_db.config_get(f"recon_notes:{vendor_id}") or {}
    except Exception:  # noqa: BLE001
        return {}


class ReconNoteIn(BaseModel):
    vendor_id: str = ""
    invoice_no: str
    note: str = ""
    on_monday: str = ""        # a snapshot of what the line shows on Monday/QB (ready/paid/missing/…)


@app.get("/recon/notes", dependencies=[Depends(require_statements_key)])
def recon_notes_get(vendor_id: str = ""):
    """All saved statement notes for a supplier (keyed by invoice number)."""
    return {"ok": True, "notes": _recon_notes_get(vendor_id)}


@app.post("/recon/note", dependencies=[Depends(require_statements_key)])
def recon_note_set(body: ReconNoteIn):
    """Save (or clear, if empty) a follow-up note against one invoice on a statement — records what's
    on Monday now plus your own note. Stored shared so it sticks across sessions."""
    import supabase_db
    inv = (body.invoice_no or "").strip()
    if not inv:
        raise HTTPException(status_code=400, detail="invoice_no is required")
    cur = _recon_notes_get(body.vendor_id)
    note = (body.note or "").strip()
    if note:
        cur[inv] = {"note": note[:1000], "on_monday": (body.on_monday or "")[:160],
                    "at": _dt.datetime.now().isoformat(timespec="seconds")}
    else:
        cur.pop(inv, None)
    try:
        supabase_db.config_set(f"recon_notes:{body.vendor_id}", cur)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't save the note: {str(e)[:160]}")
    return {"ok": True, "notes": cur}


class PaymentNoteIn(BaseModel):
    supplier: str = ""
    vendor_id: str = ""
    to_email: str = ""
    statement_date: str = ""
    paying: list[dict] = []    # [{invoice, amount, date?}]
    holding: list[dict] = []   # [{invoice, amount, reason?, date?}]


@app.post("/recon/discrepancy-email", dependencies=[Depends(require_statements_key)])
def recon_discrepancy_email(body: PaymentNoteIn):
    """Draft a supplier email that sets out what we're PAYING now and what we're HOLDING (with the
    reason for each), so the supplier knows why some invoices are settled and others aren't. Never
    auto-sent — lands in accounts@ Drafts for review. Returns the draft link + the text to copy."""
    paying = [l for l in (body.paying or []) if (l.get("invoice") or "").strip()]
    holding = [l for l in (body.holding or []) if (l.get("invoice") or "").strip()]
    if not paying and not holding:
        return {"ok": False, "detail": "Nothing selected to include."}
    sup = (body.supplier or "the supplier").strip()
    stmt = (body.statement_date or "").strip()

    def _amt(l):
        try:
            return float(l.get("amount") or 0)
        except (TypeError, ValueError):
            return 0.0

    pay_total = round(sum(_amt(l) for l in paying), 2)
    hold_total = round(sum(_amt(l) for l in holding), 2)

    def _row(l, reason=False):
        inv = (l.get("invoice") or "").strip()
        dt = (l.get("date") or "").strip()
        bits = [f"  • {inv}"]
        if dt:
            bits.append(dt)
        bits.append(f"£{_amt(l):,.2f}")
        line = "   ".join(bits)
        if reason and (l.get("reason") or "").strip():
            line += f"\n      — {l['reason'].strip()}"
        return line

    parts = ["Hi,\n",
             f"We're working through your statement{f' dated {stmt}' if stmt else ''}. Here's what "
             "we're settling now and what we're holding pending a query, so you have the full "
             "picture:\n"]
    if paying:
        parts.append(f"PAYING NOW ({len(paying)} invoice(s) — £{pay_total:,.2f}):")
        parts.append("\n".join(_row(l) for l in paying) + "\n")
    if holding:
        parts.append(f"ON HOLD PENDING QUERY ({len(holding)} invoice(s) — £{hold_total:,.2f}):")
        parts.append("\n".join(_row(l, reason=True) for l in holding) + "\n")
        parts.append("We'll release the held items as soon as each query is resolved (a corrected "
                     "invoice or a credit note where applicable).\n")
    parts.append("Please let us know if anything here looks wrong at your end.\n\n"
                 "Many thanks,\nTrade Superstore Online\nAccounts")
    body_txt = "\n".join(parts)
    subject = f"Payment update — {sup} statement" + (f" dated {stmt}" if stmt else "")
    draft_link = None
    if (body.to_email or "").strip():
        try:
            draft_link = ds.create_supplier_draft(_ACCOUNTS_MAILBOX, body.to_email.strip(),
                                                  subject, body_txt)
        except Exception:  # noqa: BLE001
            draft_link = None
    return {"ok": True, "draft_link": draft_link, "to_email": (body.to_email or "").strip(),
            "subject": subject, "body": body_txt, "pay_total": pay_total, "hold_total": hold_total,
            "n_pay": len(paying), "n_hold": len(holding)}


# ---- Invoice checker (Phase A: list Needs-Review invoices → 3-way check → verdict) --------------
_NEEDS_REVIEW_LABEL = 3   # Subitems board "Payment Status" = Needs Review
_DISCREPANCY_LABEL = 4    # Subitems board "Payment Status" = Discrepancy (flagged/queried)
_MATCHED_LABEL = 9        # Subitems board "Payment Status" = Matched (TradeHub) — auto-matched, awaiting approval


@functools.lru_cache(maxsize=1)
def _inv_idx(stamp):
    import json
    import invoice_core as core
    try:
        lookup = json.load(open(Path(__file__).resolve().parent.parent / "pricing_lookup.json", encoding="utf-8"))
    except Exception:  # noqa: BLE001
        lookup = {"items": []}
    pidx = core.pricelist_index(lookup)
    tidx = core.supplier_title_index(lookup)
    cidx = core.supplier_code_index(pidx)
    return pidx, tidx, cidx


def _inv_indexes():
    try:
        stamp = os.path.getmtime(str(Path(__file__).resolve().parent.parent / "pricing_lookup.json"))
    except OSError:
        stamp = 0.0
    return _inv_idx(stamp)


# Shopify cost-per-item for SHOPIFY_COST_SUPPLIERS (Edmundson) — memoised so a bulk check doesn't
# re-hit Shopify for the same SKU. Passed into invoice_core.check_invoice as shopify_cost_fn.
_SHOP_COST_CACHE: dict = {}


def _shopify_cost(sku):
    k = (sku or "").strip().lower()
    if not k:
        return None
    if k in _SHOP_COST_CACHE:
        return _SHOP_COST_CACHE[k]
    try:
        v = ds.shopify_variant_cost(sku)
    except Exception:  # noqa: BLE001
        v = None
    _SHOP_COST_CACHE[k] = v
    return v


@app.get("/invoices", dependencies=[Depends(require_key)])
def invoices():
    """Invoices sitting in 'Needs Review' on the Monday invoices board (reuses
    fetch_invoices_by_status), excluded suppliers removed, with a same-£ possible-duplicate flag."""
    import invoice_core as core
    try:
        data = ds.fetch_invoices_by_status([_NEEDS_REVIEW_LABEL], limit=500)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read invoices from Monday: {e}")
    invs = [i for i in (data.get("invoices") or []) if not core.is_excluded_supplier(i.get("supplier"))]
    amt_dups = core.amount_dup_ids(invs)
    out = [{"sub_id": str(i.get("sub_id")), "invoice_no": i.get("invoice_no"),
            "supplier": i.get("supplier"), "order_no": i.get("order_no"), "order_part": i.get("order_part"), "total": i.get("total"),
            "margin": i.get("order_margin_live"), "has_pdf": bool(i.get("asset_id")),
            "order_url": i.get("order_url"), "order_item_id": i.get("order_item_id"),
            "invoice_date": i.get("invoice_date") or None, "logged": i.get("created") or None,
            "possible_dup": amt_dups.get(str(i.get("sub_id")))} for i in invs]
    return {"count": len(out), "invoices": out}


@app.get("/invoices/matched", dependencies=[Depends(require_key)])
def invoices_matched():
    """Invoices TradeHub auto-matched (Payment Status = 'Matched (TradeHub)') — passed the 3-way check
    but not yet pushed to QuickBooks, so they can be reviewed and approved from the hub. Same shape as
    /invoices (excluded suppliers removed, same-£ possible-duplicate flag)."""
    import invoice_core as core
    try:
        data = ds.fetch_invoices_by_status([_MATCHED_LABEL], limit=500)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read invoices from Monday: {e}")
    invs = [i for i in (data.get("invoices") or []) if not core.is_excluded_supplier(i.get("supplier"))]
    amt_dups = core.amount_dup_ids(invs)
    out = [{"sub_id": str(i.get("sub_id")), "invoice_no": i.get("invoice_no"),
            "supplier": i.get("supplier"), "order_no": i.get("order_no"), "order_part": i.get("order_part"), "total": i.get("total"),
            "margin": i.get("order_margin_live"), "has_pdf": bool(i.get("asset_id")),
            "order_url": i.get("order_url"), "order_item_id": i.get("order_item_id"),
            "invoice_date": i.get("invoice_date") or None, "logged": i.get("created") or None,
            "possible_dup": amt_dups.get(str(i.get("sub_id")))} for i in invs]
    return {"count": len(out), "invoices": out}


@app.get("/invoices/search", dependencies=[Depends(require_key)])
def invoices_search(q: str = "", limit: int = 50):
    """Find any invoice by its number across ALL Payment Statuses (not just the open tab) — powers
    the 'search all invoices' box so a matched/approved/discrepancy invoice is still findable."""
    q = (q or "").strip()
    if len(q) < 2:
        return {"count": 0, "invoices": []}
    try:
        res = ds.search_invoices(q, limit=min(max(int(limit), 1), 100))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't search invoices: {e}")
    return {"count": len(res), "invoices": res}


@app.get("/invoices/discrepancies", dependencies=[Depends(require_key)])
def invoice_discrepancies():
    """Invoices flagged 'Discrepancy' on the Monday invoices board — the ones that didn't match and
    were queried. Shows the reason that was written back to Monday (text_mm3gh2za) so the whole
    queried pile is visible in one place. Read-only."""
    try:
        data = ds.fetch_invoices_by_status([_DISCREPANCY_LABEL], limit=500)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read invoices from Monday: {e}")
    invs = data.get("invoices") or []
    out = [{"sub_id": str(i.get("sub_id")), "invoice_no": i.get("invoice_no"),
            "supplier": i.get("supplier"), "order_no": i.get("order_no"), "order_part": i.get("order_part"), "total": i.get("total"),
            "margin": i.get("order_margin_live"), "has_pdf": bool(i.get("asset_id")),
            "reason": (i.get("query_note") or "").strip(),
            "sent": (i.get("action_note") or "").strip(),
            "progress": (i.get("progress") or "").strip(),
            "invoice_date": i.get("invoice_date") or None, "logged": i.get("created") or None,
            "flagged_on": i.get("date"), "order_url": i.get("order_url")} for i in invs]
    # Most recently flagged first (status change date).
    out.sort(key=lambda r: r.get("flagged_on") or "", reverse=True)
    return {"count": len(out), "invoices": out}


class ProgressIn(BaseModel):
    note: str = ""


@app.post("/invoices/{sub_id}/progress", dependencies=[Depends(require_key)])
def invoice_progress(sub_id: str, body: ProgressIn):
    """Save the running Progress note on a discrepancy (subitem 'Progress' column, long_text_mm8jcvz3)
    — for tracking where a query's got to (chased, credit promised, received…). Empty clears it."""
    try:
        ds.set_subitem_text(sub_id, "long_text_mm8jcvz3", (body.note or "")[:4000])
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't save the progress note on Monday: {e}")
    return {"ok": True}


class ChaseDiscIn(BaseModel):
    sub_ids: list[str] = []


@app.post("/invoices/chase-discrepancies", dependencies=[Depends(require_key)])
def invoices_chase_discrepancies(body: ChaseDiscIn):
    """Email a supplier query for the selected discrepancy invoices — ONE email per supplier (grouping
    that supplier's discrepancies into a single email to their accounts address), SENT DIRECT from the
    Accounts mailbox and saved to Sent (Mail.Send, Daniela 2026-11-11); falls back to a Drafts copy
    only if the send fails. Monday isn't auto-marked 'queried' here. Returns a per-supplier result so
    the UI can show which sent, which drafted (send failed), and which had no email on file."""
    import invoice_core as core
    want = {str(s) for s in (body.sub_ids or [])}
    if not want:
        return {"ok": False, "detail": "No discrepancies selected."}
    try:
        data = ds.fetch_invoices_by_status([_DISCREPANCY_LABEL], limit=500)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read invoices from Monday: {e}")
    invs = [i for i in (data.get("invoices") or []) if str(i.get("sub_id")) in want]
    if not invs:
        return {"ok": False, "detail": "None of the selected invoices are still in Discrepancy."}
    try:
        emails = ds.list_supplier_emails() or {}
    except Exception:  # noqa: BLE001
        emails = {}
    groups: dict[str, list] = {}
    for i in invs:
        groups.setdefault((i.get("supplier") or "").strip(), []).append(i)
    results = []
    for sup, items in groups.items():
        # Prefer the Suppliers-board accounts email; fall back to the in-code map (e.g. Edmundson →
        # Steve Hallsworth) so a supplier missing from the board still routes to the right address.
        email = ((emails.get(core.norm_code(sup)) or core.SUPPLIER_EMAILS.get(core.norm_code(sup)) or "")
                 if sup else "")
        n = len(items)
        _one = n == 1
        opener = ("Hope you're well. We've been reviewing invoice "
                  f"{items[0].get('invoice_no') or 'this invoice'} and wanted to flag a discrepancy with "
                  "you:") if _one else (
                  "Hope you're well. We've been reviewing a few of your invoices and wanted to flag the "
                  "discrepancies below:")
        ask = ("Could you put this right — either credit the invoice in full and re-invoice at the "
               "corrected amount, or raise a credit note for the difference, whichever's easier your "
               "end? We'll clear the invoice alongside its credit note." if _one else
               "For each, could you either credit the invoice in full and re-invoice at the corrected "
               "amount, or raise a credit note for the difference, whichever's easier your end? We'll "
               "clear each invoice alongside its credit note.")
        tlines, hbody = ["Hi,", "", opener, ""], [_p("Hi,"), _p(_esc(opener))]
        for i in items:
            inv = i.get("invoice_no") or "?"
            on = i.get("order_no")
            reason = _clean_reason(i.get("query_note") or "")
            if not _one:
                hbody.append(_p(f"<strong>Invoice {_esc(inv)}</strong>"
                                + (f" (order {_esc(on)})" if on else "") + ":"))
                tlines.append(f"Invoice {inv}" + (f" (order {on})" if on else "") + ":")
            hbody.append(_reason_box(reason))
            tlines.append(reason if reason else "(see invoice)")
            tlines.append("")
        hbody.append(_p(_esc(ask)))
        hbody.append(_p("Thanks so much for your help."))
        tlines += [ask, "", "Many thanks,", "Daniela Ivanova", "Trade Superstore Online"]
        body_txt, body_html = "\n".join(tlines), "".join(hbody)
        subject = (f"Discrepancy on invoice {items[0].get('invoice_no') or 'invoice'}" if _one
                   else f"Discrepancy on {n} invoices")
        sent, draft_link = False, None
        if email:
            try:
                # Mail.Send: discrepancy queries SEND DIRECT (house style + signature, no tool name) and
                # save to Sent — fall back to a Drafts copy only if the send fails.
                ds.send_supplier_message(_ACCOUNTS_MAILBOX, email, subject, body_html)
                sent = True
            except Exception:  # noqa: BLE001
                try:
                    draft_link = ds.send_supplier_message(_ACCOUNTS_MAILBOX, email, subject, body_html, draft=True)
                except Exception:  # noqa: BLE001
                    draft_link = None
        results.append({"supplier": sup or "(no supplier)", "email": email, "count": n,
                        "sent": sent, "draft_link": draft_link,
                        "drafted": bool(draft_link), "no_email": not email,
                        "subject": subject, "body": body_txt,
                        "invoices": [i.get("invoice_no") for i in items]})
    results.sort(key=lambda r: r["supplier"].lower())
    return {"ok": True, "sent": sum(1 for r in results if r.get("sent")),
            "drafted": sum(1 for r in results if r["drafted"]), "suppliers": results}


@app.post("/invoices/{sub_id}/check", dependencies=[Depends(require_key_or_statements)])
def invoice_check(sub_id: str, lo: float | None = None, hi: float | None = None):
    """Run the SAME 3-way check the live app/runner uses (invoice_core.check_invoice): invoice PDF vs
    the supplier's pricelist cost vs the order's SKUs/quantities. Read-only — returns the verdict,
    line-by-line issues, margin and the suggested action. Parse is cached (Supabase) to avoid re-
    reading the PDF with Claude each time."""
    import invoice_core as core

    def _persist(out):
        # Save EVERY successful check (matched or not) so the invoices page can show this invoice's
        # result again after a reload without re-running, and so the discrepancy summary can aggregate
        # the most common reasons. Best-effort — never blocks the response.
        try:
            import supabase_db
            if supabase_db.configured() and isinstance(out, dict) and out.get("ok"):
                supabase_db.invoice_web_verdict_set(sub_id, out)
        except Exception:  # noqa: BLE001
            pass
        return out

    # Fetch THIS subitem directly by its id — status-agnostic and not capped by any list limit, so the
    # check never 404s on an invoice the user can see (older bug: the invoice fell outside the first 500
    # of a combined Needs-Review+Matched fetch, or had since moved to Discrepancy). Fall back to the list
    # scan only if the direct fetch errors.
    inv = None
    try:
        inv = ds.fetch_invoice_by_sub_id(sub_id)
    except Exception:  # noqa: BLE001
        inv = None
    if not inv:
        try:
            data = ds.fetch_invoices_by_status([_NEEDS_REVIEW_LABEL, _MATCHED_LABEL, _DISCREPANCY_LABEL], limit=500)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"Couldn't read invoices from Monday: {e}")
        inv = next((i for i in (data.get("invoices") or []) if str(i.get("sub_id")) == str(sub_id)), None)
    if not inv:
        raise HTTPException(status_code=404, detail="Invoice not found on Monday (it may have been deleted or moved)")
    if not inv.get("asset_id"):
        # No PDF: for a supplier we hold no pricelist for (e.g. MB Decor, interim), there's nothing to
        # line-check against — the ORDER MARGIN is the safeguard. Return a margin-only verdict so it's
        # still approvable (Daniela 2026-10-14: "approve 10%+ even if there is no pdf").
        sup = inv.get("supplier")
        rule = core.SUPPLIER_RULES.get(core.norm_code(sup), {})
        if rule.get("no_pricelist") or rule.get("pdf_optional"):
            margin = inv.get("order_margin_live")
            _lo = lo if lo is not None else core.MARGIN_PUSH_MIN
            _hi = hi if hi is not None else core.MARGIN_PUSH_MAX
            label, action = core.push_decision(True, False, margin, sup, _lo, _hi)
            return _persist({"ok": True, "matched": True, "n_issues": 0, "incomplete": False, "missing": [],
                    "lines": [], "verdict": {"order": True, "price": None, "incomplete": False},
                    "margin": margin, "supplier": sup, "invoice_no": inv.get("invoice_no"),
                    "order_no": inv.get("order_no"), "total": None, "no_pdf": True,
                    "suggested_action": action, "suggested_label": label,
                    "discrepancy_reason": None})
        return {"ok": False, "detail": "no PDF attached to this invoice"}
    parsed = None
    try:
        import supabase_db
        if supabase_db.configured():
            parsed = supabase_db.invoice_parse_get(f"sub:{sub_id}")
    except Exception:  # noqa: BLE001
        parsed = None
    if not parsed:
        try:
            url = ds.monday_asset_url(inv["asset_id"])
            parsed = ds.read_invoice_pdf(url) if url else {"error": "no download link"}
        except Exception as e:  # noqa: BLE001
            parsed = {"error": str(e)}
        if parsed and not parsed.get("error"):
            try:
                import supabase_db
                if supabase_db.configured():
                    supabase_db.invoice_parse_set(f"sub:{sub_id}", parsed)
            except Exception:  # noqa: BLE001
                pass
    if not parsed or parsed.get("error"):
        return {"ok": False, "detail": "couldn't read the invoice PDF: " + str((parsed or {}).get("error") or "")[:140]}
    sup = inv.get("supplier")
    sid = inv.get("shopify_order_id")
    # A SPLIT order (Monday part named like "31986-2") is shared between parts/suppliers — this invoice
    # only covers THIS supplier's lines. For a split we use the LIVE Shopify lines but FILTER to the
    # lines whose vendor maps to this supplier — so another supplier's products never leak in (order
    # 31986: planks = Squaredeal, the rest = UPB), yet re-added/edited lines ARE caught (order 32290:
    # RFLB36 removed then re-added via an order edit was being missed when we used Monday's stale part
    # text). If the vendor filter leaves nothing (vendor blank, or an odd mapping), fall back to
    # Monday's cached part list so we never check against an empty order.
    import re as _re
    _op = (inv.get("order_part") or "").strip()
    _on = (inv.get("order_no") or "").strip()
    is_split = bool(_re.search(r"-\d+$", _op)) and _op != _on
    try:
        lines = ds.fetch_order_line_items(sid) if sid else None
    except Exception:  # noqa: BLE001
        lines = None
    if is_split and lines:
        _supc = core.canon_supplier(sup)
        _kept = [l for l in lines if core.canon_supplier(l.get("vendor") or "") == _supc]
        lines = _kept or None      # empty filter → fall back to the Monday part list below
    order = core.order_candidates(lines, inv.get("order_items"))
    ship, sup_n = None, core.norm_code(sup)
    # Postcode-dependent carriage (zone or door-count + surcharge) needs the delivery address.
    if (core.is_carron(sup_n) or core.is_ctie(sup_n)
            or sup_n.startswith(("lpd", "jbkind", "deanta", "southern"))) and sid:
        try:
            ship = ds.fetch_order_shipping(sid)
        except Exception:  # noqa: BLE001
            ship = None
    pidx, tidx, cidx = _inv_indexes()
    # 'TO POST' orders are collected in to our Derby office (the supplier's local branch delivers to
    # us free) and we post them on — so the supplier should bill NO carriage. Flag any carriage then.
    _to_post = (inv.get("branch") or "").strip().upper().startswith("TO POST")
    res = core.check_invoice(parsed, sup, order, pidx, tidx, cidx, ship,
                             agreed_cost=inv.get("agreed_cost"),
                             single_invoice=(inv.get("n_invoices") == 1),
                             to_post=_to_post, shopify_cost_fn=_shopify_cost)
    is_cn = isinstance(parsed.get("total"), (int, float)) and parsed["total"] < 0
    matched = res["n_issues"] == 0 or res.get("agreed_total_match")
    _lo = lo if lo is not None else core.MARGIN_PUSH_MIN
    _hi = hi if hi is not None else core.MARGIN_PUSH_MAX
    _rule = core.SUPPLIER_RULES.get(core.norm_code(sup), {})
    _lo_eff = _rule.get("push_min", _lo)
    if res.get("agreed_total_match"):
        # Single invoice total == agreed £ to supplier → price confirmed; approve regardless of margin.
        label, action = core.APPROVED_QB_LABEL, "push"
    else:
        label, action = core.push_decision(matched, is_cn, inv.get("order_margin_live"), sup, _lo, _hi)
    # Order-level double-charge guard: even if THIS invoice matches on its own, flag it when the WHOLE
    # order has been over-invoiced across ALL its invoices/credits (order 31371) — a second invoice can
    # re-bill items a first already covered and each looks fine alone. Considers them together.
    over = None
    try:
        over = ds.order_overbilled(inv.get("order_item_id"), inv.get("to_us"), _lo_eff)
    except Exception:  # noqa: BLE001
        over = None
    over_reason = None
    dup_lines = None
    if over and not is_cn:
        matched = False
        label, action = core.DISCREPANCY_LABEL, "flag"
        over_reason = (f"Possible double-charge: the {over['n']} invoices on this order total "
                       f"£{over['billed']:,.2f} against a sell of £{over['sell']:,.2f} — only a "
                       f"{over['projected_margin']}% margin.")
        # Pinpoint WHICH items look double-charged (billed qty > ordered, or the same line on 2+ invoices)
        try:
            dup_lines = ds.order_duplicate_lines(inv.get("order_item_id"), inv.get("order_no"))
        except Exception:  # noqa: BLE001
            dup_lines = None
        if dup_lines:
            bits = []
            for d in dup_lines[:6]:
                name = d.get("sku") or d.get("description") or "item"
                invs = ", ".join(str(x) for x in (d.get("invoices") or []))
                if d.get("ordered_qty") is not None:
                    bits.append(f"{name} — ordered {d['ordered_qty']}, billed {d['billed_qty']} "
                                f"(invoices {invs})")
                else:
                    bits.append(f"{name} — on invoices {invs}")
            over_reason += " Likely charged twice: " + "; ".join(bits) + "."
        else:
            over_reason += (" Check all invoices on this order against each other; it looks like items "
                            "have been billed more than once.")

    def _line_out(l):
        o = {k: v for k, v in l.items() if k != "issues" and not k.startswith("_")}
        o["issues"] = [list(x) for x in (l.get("issues") or [])]
        return o

    return _persist({"ok": True, "matched": matched, "n_issues": res.get("n_issues"),
            "incomplete": res.get("incomplete"), "missing": res.get("missing") or [],
            "lines": [_line_out(l) for l in (res.get("lines") or [])],
            "verdict": core.verdict(res), "margin": inv.get("order_margin_live"),
            "supplier": sup, "invoice_no": inv.get("invoice_no"), "order_no": inv.get("order_no"),
            "total": parsed.get("total"), "over_invoiced": over, "duplicate_lines": dup_lines,
            "suggested_action": action, "suggested_label": label,
            "discrepancy_reason": over_reason or (None if matched else core.discrepancy_reason(res))})


class StoredChecksIn(BaseModel):
    sub_ids: list[str] = []


@app.post("/invoices/stored-checks", dependencies=[Depends(require_key_or_statements)])
def invoices_stored_checks(body: StoredChecksIn):
    """Return the LAST saved check result for each of these invoices (keyed by sub_id), so the
    invoices page shows previously-checked discrepancies after a reload WITHOUT re-running the check.
    Only invoices that have actually been checked come back."""
    try:
        import supabase_db
        if not supabase_db.configured() or not body.sub_ids:
            return {"ok": True, "verdicts": {}}
        return {"ok": True, "verdicts": supabase_db.invoice_web_verdicts_get(body.sub_ids)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "detail": str(e)[:200], "verdicts": {}}


# Human labels for the discrepancy issue keys invoice_core emits (first element of each issue tuple).
_DISC_BUCKETS = {
    "noprice":      "No pricelist cost held — add the price",
    "price":        "Charged more than our pricelist",
    "qty":          "Quantity differs / item not on the order",
    "carriage":     "Carriage / delivery charge wrong",
    "delivery":     "Carriage / delivery charge wrong",
    "delivery_any": "Carriage / delivery charge — no agreed rate on file",
}


@app.get("/invoices/discrepancy-summary", dependencies=[Depends(require_key_or_statements)])
def invoices_discrepancy_summary():
    """Aggregate every saved check result into: the most common discrepancy reasons, and the exact
    things to FILL IN — supplier+SKU with no pricelist cost, supplier+SKU charged over pricelist, and
    suppliers whose carriage rate isn't on file. Lets staff fix the data that keeps causing flags."""
    try:
        import supabase_db
        if not supabase_db.configured():
            return {"ok": False, "detail": "history store not configured", "reasons": [], "fill_in": {}}
        rows = supabase_db.invoice_web_verdicts_recent(3000)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "detail": str(e)[:200], "reasons": [], "fill_in": {}}
    from collections import Counter
    reasons, miss_price, over_price, miss_carr = Counter(), Counter(), Counter(), Counter()
    n_checked = n_disc = 0
    for r in rows:
        if not isinstance(r, dict) or not r.get("ok"):
            continue
        n_checked += 1
        sup = ((r.get("supplier") or "—").strip() or "—")
        had = False
        for l in (r.get("lines") or []):
            sku = (l.get("sku") or l.get("desc") or "line")
            for iss in (l.get("issues") or []):
                key = iss[0] if isinstance(iss, (list, tuple)) and iss else None
                if not key or key == "name":
                    continue
                had = True
                reasons[key] += 1
                if key == "noprice":
                    miss_price[(sup, sku)] += 1
                elif key == "price":
                    over_price[(sup, sku)] += 1
                elif key in ("carriage", "delivery", "delivery_any"):
                    miss_carr[sup] += 1
        if had or not r.get("matched"):
            n_disc += 1

    def _pairs(counter, n=20):
        return [{"supplier": k[0], "sku": k[1], "count": c} for k, c in counter.most_common(n)]

    reason_rows = [{"key": k, "label": _DISC_BUCKETS.get(k, k), "count": c}
                   for k, c in reasons.most_common()]
    return {"ok": True, "n_checked": n_checked, "n_discrepancies": n_disc,
            "reasons": reason_rows,
            "fill_in": {
                "missing_prices": _pairs(miss_price),
                "overcharged": _pairs(over_price),
                "missing_carriage": [{"supplier": k, "count": c} for k, c in miss_carr.most_common(20)]}}


# Human-readable delivery descriptions for suppliers whose carriage is a SPECIAL handler in
# delivery_rules (not a flat rate), keyed by canon_supplier. Flat-rate suppliers are described live
# from delivery_rules.FLAT; this fills in the rest so the Rulebook reads the same as the code behaves.
_RULEBOOK_DELIVERY_SPECIAL = {
    "carron": "Priced by delivery postcode zone (mainland / Scottish Highlands / islands).",
    "ctie": "Priced by delivery postcode zone.",
    "lpd": "By door count, plus an express/next-day uplift (+£50/£70/£90) when the customer chose express.",
    "jbkind": "By door count, plus a postcode surcharge for remote areas.",
    "deanta": "By door count + postcode; a FLAT £70+VAT for folding-door systems, pocket doors, Immerse & skirting.",
    "dolle": "Highest per-product delivery band among the ordered SKUs (staircases ship large).",
    "vista": "By goods value + number of lines.",
    "southern": "By postcode zone — except RoofArt rainwater/steel, which is £14.99+VAT small / £40+VAT for 1m+ items / free over £500 net.",
    "ajw": "Flat per-zone by delivery postcode, free over the zone's threshold.",
    "nuie": "Checked against Nuie's agreed carriage (delivery is still verified).",
}
# Display names for suppliers that have no SUPPLIER_RULES 'name' but appear via FLAT / special handlers.
_RULEBOOK_NAMES = {
    "upb": "UPB", "nbp": "NBP", "eurocell": "Eurocell", "molan": "Molan", "bricklink": "Bricklink",
    "markovitz": "Markovitz", "edmundson": "Edmundson", "storm": "Storm", "carron": "Carron",
    "ctie": "C Tie", "lpd": "LPD", "jbkind": "JB Kind", "deanta": "Deanta", "dolle": "Dolle",
    "vista": "Vista", "southern": "Southern Sheeting", "ajw": "AJW", "nuie": "Nuie", "velux": "Velux",
    "squaredeal": "Squaredeal", "chasehardware": "Chase Hardware", "nationalplastics": "National Plastics",
}
# Suppliers whose line COST comes from the Shopify product, not the supplier pricelist.
_RULEBOOK_SHOPIFY_COST = {"vista", "ctie", "chasehardware", "storm", "edmundson"}


@app.get("/invoices/rulebook", dependencies=[Depends(require_key_or_statements)])
def invoice_rulebook():
    """A live 'how is each supplier's invoice checked' reference, built straight from the rule code
    (invoice_core.SUPPLIER_RULES + SUPPLIER_SURCHARGE, delivery_rules.FLAT + the special handlers), so
    it never drifts from what the checker actually does. Powers the Rulebook tab in the checker UI."""
    import invoice_core as core
    try:
        import delivery_rules as dr
        flat = dict(getattr(dr, "FLAT", {}) or {})
    except Exception:  # noqa: BLE001
        flat = {}
    rules = dict(getattr(core, "SUPPLIER_RULES", {}) or {})
    surch = dict(getattr(core, "SUPPLIER_SURCHARGE", {}) or {})
    lo_def = float(getattr(core, "MARGIN_PUSH_MIN", 10.0))
    hi_def = float(getattr(core, "MARGIN_PUSH_MAX", 35.0))

    # General steps — the same order check_invoice runs them in.
    general = [
        "Match each invoice line to the Shopify order (by SKU, then description + quantity). A line "
        "removed from the order (currentQuantity 0) is ignored.",
        "Price-check every line against the supplier's agreed cost (its pricelist + any overrides). "
        "A line is flagged when the unit price is over the agreed cost (plus the supplier's surcharge "
        "allowance where one applies) beyond a few pence tolerance.",
        "Quantity-check: quantity invoiced vs quantity on the order.",
        "Delivery/carriage: checked against the supplier's agreed rate (see each supplier below).",
        f"Agreed-total shortcut: a SINGLE invoice whose total equals the order's £-to-supplier — "
        f"matched against the invoice's ex-VAT net OR its own (gross) total, within {getattr(core,'AGREED_TOTAL_TOL',0.05):.2f} — "
        "is price-confirmed and approved on the total, regardless of margin.",
        f"Margin gate: a matched invoice is auto-approved to QuickBooks only if the order's live margin "
        f"is inside the supplier's band (default {lo_def:.0f}%–{hi_def:.0f}%). Outside the band it is held "
        "in Needs Review for a person, not auto-approved.",
        "Guards: a possible double-invoice (same order + same £ under a different number) is never "
        "auto-approved; a whole order over-invoiced across all its invoices is held; a 'TO POST' order "
        "(brought in to our Derby office) should carry NO supplier carriage; credit notes are never "
        "auto-pushed to QuickBooks (a vendor credit is entered by hand).",
    ]

    def _delivery_text(canon):
        if rules.get(canon, {}).get("delivery_any"):
            return "Any carriage accepted — agreed at order placing, so never flagged."
        if canon in _RULEBOOK_DELIVERY_SPECIAL:
            return _RULEBOOK_DELIVERY_SPECIAL[canon]
        if canon in flat:
            fl, over = flat[canon]
            if over:
                return f"£{fl:,.2f}+VAT when the order is under £{over:,.0f} net; free at/above £{over:,.0f}."
            return f"£{fl:,.2f}+VAT per delivery (no free threshold)."
        return "No agreed rate on file — any carriage is flagged for review."

    def _cost_text(canon):
        r = rules.get(canon, {})
        if r.get("no_pricelist"):
            return "No pricelist held — the ORDER MARGIN is the safeguard (lines aren't priced individually)."
        if canon in _RULEBOOK_SHOPIFY_COST:
            return "Line cost comes from the Shopify product (not a supplier pricelist); the agreed-total shortcut usually clears it."
        return "Lines priced against the supplier's pricelist + overrides."

    def _margin_text(canon):
        r = rules.get(canon, {})
        lo = float(r.get("push_min", lo_def))
        hi = r.get("push_max", hi_def)
        flag_high = r.get("flag_high", True)
        if flag_high:
            return f"Auto-approve a matched invoice at {lo:.0f}%–{float(hi):.0f}% margin; outside → Needs Review."
        return f"Auto-approve a matched invoice at {lo:.0f}%+ margin (no upper cap); below {lo:.0f}% → Needs Review."

    canons = sorted(set(flat) | set(rules) | set(_RULEBOOK_DELIVERY_SPECIAL) | set(_RULEBOOK_NAMES))
    suppliers = []
    for c in canons:
        name = rules.get(c, {}).get("name") or _RULEBOOK_NAMES.get(c) or c.title()
        flags = []
        r = rules.get(c, {})
        if r.get("delivery_any"):
            flags.append("accepts any carriage")
        if r.get("pdf_optional"):
            flags.append("approvable with no PDF (margin safeguards it)")
        if c in surch:
            flags.append(f"+{surch[c]*100:.0f}% surcharge line expected (not an overcharge)")
        if c == "gap":
            flags.append("TO-POST orders (to our Derby office) = no carriage")
        if c == "eurocell":
            flags.append("TO-POST orders (to our Derby office) = no carriage")
        suppliers.append({
            "supplier": name, "key": c,
            "cost": _cost_text(c), "delivery": _delivery_text(c),
            "margin": _margin_text(c), "flags": flags,
        })
    # De-dup display names (e.g. huws/huwsgray, mbdecor/mbdecorltd) — keep the first of each name.
    seen_names, deduped = set(), []
    for s in suppliers:
        if s["supplier"] in seen_names:
            continue
        seen_names.add(s["supplier"])
        deduped.append(s)
    deduped.sort(key=lambda s: s["supplier"].lower())
    return {"ok": True, "defaults": {"margin_lo": lo_def, "margin_hi": hi_def},
            "general": general, "suppliers": deduped}


_APPROVED_QB_LABEL = "Approved (To QB by TradeHub)"
_CN_APPROVED_QB_LABEL = "CN Approved (To QB)"


def _invoice_date_from_pdf(det: dict) -> str | None:
    """Best-effort REAL invoice date from the attached PDF — cached parse first, else read the PDF.
    Used to date a QuickBooks bill correctly when Monday has no invoice date (older Make-era imports),
    so we don't just fall back to today."""
    sub_id = det.get("sub_id")
    try:
        import supabase_db
        if sub_id and supabase_db.configured():
            d = (supabase_db.invoice_parse_get(f"sub:{sub_id}") or {}).get("invoice_date")
            if d:
                return str(d)
    except Exception:  # noqa: BLE001
        pass
    aid = det.get("asset_id")
    if not aid:
        return None
    try:
        url = ds.monday_asset_url(aid)
        parsed = ds.read_invoice_pdf(url) if url else None
        if parsed and not parsed.get("error"):
            try:
                import supabase_db
                if sub_id and supabase_db.configured():
                    supabase_db.invoice_parse_set(f"sub:{sub_id}", parsed)
            except Exception:  # noqa: BLE001
                pass
            d = parsed.get("invoice_date")
            return str(d) if d else None
    except Exception:  # noqa: BLE001
        return None
    return None


class ApproveIn(BaseModel):
    invoice_no: str
    inv_date: str | None = None   # statement line date, used as a fallback if Monday has none


@app.post("/recon/approve", dependencies=[Depends(require_key_or_statements)])
def recon_approve(body: ApproveIn):
    """Approve an invoice → create its bill in QuickBooks and mark the Monday subitem 'Approved (To
    QB by TradeHub)'. Mirrors the live app's _approve_to_quickbooks. FINANCIAL WRITE — the front-end
    confirms first. Never double-creates (checks the DocNumber)."""
    import recon_core
    name = (body.invoice_no or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="invoice_no required")
    try:
        det = (ds.subitems_bill_details([name]) or {}).get(name)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read the invoice on Monday: {e}")
    if not det:
        return {"ok": False, "detail": "couldn't find this invoice on Monday"}
    inv_date = (det.get("invoice_date") or body.inv_date or "")[:10]
    date_source = "monday" if (det.get("invoice_date") or "").strip() else ("statement" if inv_date else "")
    if not inv_date:
        # Monday has no invoice date (usually an older Make-era import). Read the REAL date off the
        # invoice PDF so the bill is dated correctly; only fall back to today if the PDF has none.
        pdate = _invoice_date_from_pdf(det)
        if pdate:
            inv_date, date_source = pdate[:10], "pdf"
        else:
            inv_date, date_source = _dt.date.today().isoformat(), "today"
    total = det.get("total")
    if not isinstance(total, (int, float)) or total == 0:
        return {"ok": False, "detail": "no invoice total on Monday"}
    # Credit notes (negative total) are NOT created in QuickBooks via the API — there's no VendorCredit
    # endpoint here, so vendor credits are applied in QB by hand (/ by Make). Mirror the legacy app's
    # _grid_push: just mark the Monday subitem "CN Approved (To QB)" and clear it from the queue. Never
    # try to create a (negative) bill for a credit note.
    if total < 0:
        if det.get("sub_id"):
            try:
                ds.set_invoice_status(det["sub_id"], _CN_APPROVED_QB_LABEL, create_missing=True)
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "detail": f"couldn't set the credit-note status on Monday: {str(e)[:140]}"}
        return {"ok": True, "detail": f"credit note marked “{_CN_APPROVED_QB_LABEL}” "
                f"(£{abs(total):,.2f}) — apply the vendor credit in QuickBooks by hand"}
    supplier = det.get("supplier") or ""
    try:
        vinfo = (ds.qbo_vendor_map_load() or {}).get(recon_core.norm_code(supplier))
        vid = vinfo.get("id") if vinfo else None
        if not vid:
            v = ds.qbo_find_vendor(supplier)
            vid = v.get("id") if v else None
    except Exception:  # noqa: BLE001
        vid = None
    if not vid:
        return {"ok": False, "detail": f"couldn't match supplier “{supplier}” to a QuickBooks vendor"}
    # Backfill the invoice date onto Monday if it was only on the statement.
    if not det.get("invoice_date") and det.get("sub_id"):
        try:
            ds.set_subitem_text(det["sub_id"], "date_mm3d1ear", inv_date)
        except Exception:  # noqa: BLE001
            pass
    try:
        if ds.qbo_bill_exists(name):
            created = "already on QuickBooks"
        else:
            ds.qbo_create_bill(vid, name, total, txn_date=inv_date, description=name,
                               private_note=det.get("parent_name"))
            created = f"bill created in QuickBooks (£{total:,.2f})"
        if det.get("sub_id"):
            try:
                ds.set_invoice_status(det["sub_id"], _APPROVED_QB_LABEL, create_missing=True)
            except Exception:  # noqa: BLE001
                pass
        # Persist the approval into the SAVED recon snapshot so a plain reopen (or refresh) shows it
        # as approved/ready without a full statement re-upload. The invoice is now an unpaid QB bill,
        # so its row moves 'Not in QuickBooks' → 'Ready to pay'. Mirrors what /recon/pay does for paid
        # invoices; the exact to-pay/pay-lines totals re-sync on the next live ↻ Refresh.
        try:
            core = _inv_core(name)
            snap = (ds.recon_load_all() or {}).get(f"v{vid}") if (core and vid) else None
            if snap:
                snap = dict(snap)
                changed = False
                for r in (snap.get("rows") or []):
                    if _inv_core(r.get("invoice")) == core and r.get("status") == "missing":
                        r["status"] = "ready"
                        r["monday_status"] = _APPROVED_QB_LABEL
                        changed = True
                if changed:
                    snap["n_missing"] = sum(1 for r in (snap.get("rows") or [])
                                            if r.get("status") == "missing")
                    ds.recon_save(f"v{vid}", snap)
        except Exception:  # noqa: BLE001
            pass
        note = " · invoice date defaulted to today — check it" if date_source == "today" else (
            f" · dated {inv_date} from the invoice PDF" if date_source == "pdf" else "")
        return {"ok": True, "detail": created + note, "inv_date": inv_date, "date_source": date_source}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "detail": str(e)[:160]}


@app.post("/orders/{item_id}/process", dependencies=[Depends(require_key)])
def process_order(item_id: str):
    """One-click process: route the order → write supplier/branch/stage to Monday → generate + attach
    the PO/slip. Mirrors the live app's _process_one BUT never auto-advances to SEND PO (holds at
    Needs Review — emailing the supplier stays a separate, deliberate step). Splits / unidentifiable
    orders are handed back for manual handling rather than guessed."""
    import order_processing as op
    import order_docs
    try:
        o = _fetch_one_order(item_id)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "order": item_id, "result": f"couldn't read the order: {str(e)[:150]}"}
    if not o:
        return {"ok": False, "order": item_id, "result": "order not found on Monday"}
    tag = o.get("name") or o.get("order_no") or item_id
    sid = (o.get("shopify_id") or "").strip()
    if not sid:
        return {"ok": False, "order": tag, "result": "no Shopify ID — skipped"}
    try:
        lines = ds.fetch_order_lines_with_vendor(sid)
        pc = (ds.fetch_order_shipping(sid) or {}).get("postcode")
        res = routing.route_order(lines, postcode=pc, sku_supplier=_api_sole_feed_supplier)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "order": tag, "result": f"couldn't route (Shopify/routing): {str(e)[:150]}"}
    if res.get("split"):
        # Multi-supplier order → TradeHub splits it automatically (a part per supplier, each with its
        # own priced PO). Never emails a supplier. If the split can't complete, leave it for manual
        # handling with a clear reason — NEVER error the whole process run.
        try:
            msg = op._process_split(o, res)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "order": tag, "route": "SPLIT",
                    "result": f"multi-supplier — couldn't auto-split: {str(e)[:140]} — open it and split manually",
                    "summary": routing.summary(res)}
        return {"ok": True, "order": tag, "route": "SPLIT",
                "result": "multi-supplier — TradeHub split it automatically: " + msg,
                "summary": routing.summary(res)}
    sup, route_ = res.get("overall_supplier"), res.get("route")
    if route_ == "WDL":                                          # heritage/bifold/uPVC doors → Daniela's group
        try:
            ds.move_order_to_group(item_id, ds.WDL_GROUP)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "order": tag, "result": f"door order — couldn't move to Windows, Doors & Lanterns: {str(e)[:140]}"}
        return {"ok": True, "order": tag, "route": "WDL",
                "result": "→ moved to Windows, Doors & Lanterns (door order — no PO)"}
    in_house = (not sup) and route_ in ("SAMPLES", "CLEARANCE")   # samples/clearance: post in-house, no PO
    if route_ == "PICK" or (not sup and not in_house):
        return {"ok": False, "order": tag, "result": "couldn't identify a supplier — assign manually"}
    # Routing sets stage = "SEND PO" only for clear, high-confidence, non-excluded matches (its
    # _po_autosend_ok + AUTO_SEND_PO kill switch). We hold those at Needs Review until the PO is
    # attached, then advance to SEND PO — exactly like the live app's _process_one. Every other
    # routed stage (Needs Review / Needs Quote / Go To Portal) is set straight away.
    intended = res.get("stage") or "Needs Review"
    init_stage = "Needs Review" if intended == "SEND PO" else intended
    try:
        if sup:
            ds.op_set_supplier(item_id, sup)
            o["supplier"] = sup
            if res.get("branch") or res.get("branch_email") or res.get("branch_phone"):
                ds.op_set_branch(item_id, branch=res.get("branch"), email=res.get("branch_email"),
                                 phone=res.get("branch_phone"))
                o["branch"] = res.get("branch") or o.get("branch")
                o["branch_email"] = res.get("branch_email") or o.get("branch_email")
            op._fix_po_email(item_id, sup, o)                   # correct PO email (Molan/Vista/…)
            op._fix_lpd_home_email(item_id, sup, sid, o, lines=res.get("lines"))  # LPD Home → lpdhome
        else:                                                   # SAMPLES / CLEARANCE — in-house, no supplier/PO
            ds.op_set_branch(item_id, branch=route_)
        op._mark_del_method(item_id, sup or route_)             # samples → "To Post" on Del Method
        ds.op_set_status(item_id, init_stage)
        o["stage"] = init_stage
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "order": tag, "result": f"routed to {sup or route_}, but couldn't write to Monday: {str(e)[:140]}"}
    try:
        doc_res = _attach_doc(op, order_docs, item_id, o)
    except Exception as e:  # noqa: BLE001
        if in_house:                                            # a slip hiccup must not block a sample
            return {"ok": True, "order": tag, "supplier": None, "route": route_, "stage": init_stage,
                    "result": f"→ {route_} · {init_stage} · Del Method “To Post” (slip skipped)"}
        return {"ok": False, "order": tag, "result": f"supplier set to {sup}, but the PO didn't attach: {str(e)[:140]}"}
    # Safe to SEND PO? Two guards (same as _process_one): PO verified-attached AND a branch email is
    # confirmed on Monday (read back) so the automation can't fire to nowhere.
    final_stage, auto_sent = init_stage, False
    if intended == "SEND PO" and doc_res.get("ok"):
        try:
            send_email = ds.op_get_branch_email(item_id)
        except Exception:  # noqa: BLE001
            send_email = o.get("branch_email")
        if send_email:
            try:
                ds.op_set_status(item_id, "SEND PO")
                final_stage, auto_sent = "SEND PO", True
                o["stage"] = "SEND PO"
            except Exception:  # noqa: BLE001
                pass
    who = sup or route_
    doc_res.update(order=tag, supplier=sup, stage=final_stage, route=route_)
    kind_up = (doc_res.get("kind") or ("slip" if in_house else "po")).upper()
    extra = " · Del Method “To Post”" if in_house else ""
    if doc_res.get("blocked"):
        doc_res["result"] = "supplier set — PO BLOCKED: " + "; ".join(doc_res.get("errors") or [])
    elif doc_res.get("ok"):
        tail = (" · → SEND PO (auto)" if auto_sent
                else " · held at Needs Review (not auto-sent)" if intended == "SEND PO"
                else f" · {final_stage}")
        doc_res["result"] = f"→ {who} · {kind_up} attached{tail}{extra}"
    else:
        doc_res["result"] = f"→ {who} · {'slip' if in_house else 'PO'} didn't attach{extra}"
    return doc_res


@app.get("/order-totals", dependencies=[Depends(require_key)])
def order_totals():
    """Live Shopify total + subtotal per order in the NEW ORDERS group, keyed by Monday item_id —
    so the board can warn when Monday's '£ to us' doesn't match the live Shopify total. One Monday
    call (item_id -> shopify_id) + ONE batched Shopify call (all orders via `nodes`), so it stays
    fast regardless of order count."""
    col = ds.OP_COLS["shopify_id"]
    mq = ("query($b:[ID!],$g:[String!]){boards(ids:$b){groups(ids:$g){"
          "items_page(limit:200){items{ id column_values(ids:[\"%s\"]){ text } }}}}}" % col)
    try:
        md = ds._monday_gql(mq, {"b": [str(ds.ORDERS_BOARD_ID)], "g": [ds.ORDERS_NEW_GROUP]},
                            ds.get_token())
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read orders: {e}")
    boards = md.get("boards") or []
    groups = (boards[0].get("groups") if boards else []) or []
    items = ((groups[0].get("items_page") or {}).get("items") if groups else []) or []
    item_to_sid = {}
    for it in items:
        cvs = it.get("column_values") or []
        sid = (cvs[0].get("text") if cvs else "") or ""
        sid = sid.strip()
        if sid:
            item_to_sid[it["id"]] = sid
    if not item_to_sid:
        return {"totals": {}}
    gids = [f"gid://shopify/Order/{sid}" for sid in set(item_to_sid.values())]
    store = ds.get_secret("SHOPIFY_STORE")
    token = ds.shopify_products_token()
    sq = ("query($ids:[ID!]!){ nodes(ids:$ids){ ... on Order { id "
          "totalPriceSet{shopMoney{amount}} subtotalPriceSet{shopMoney{amount}} } } }")
    try:
        r = requests.post(f"https://{store}/admin/api/{_SHOPIFY_API}/graphql.json",
                          json={"query": sq, "variables": {"ids": gids}},
                          headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
                          timeout=30)
        r.raise_for_status()
        payload = r.json()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read Shopify totals: {e}")
    sid_tot = {}
    for n in ((payload.get("data") or {}).get("nodes") or []):
        if not n:
            continue
        sid = str(n.get("id") or "").rsplit("/", 1)[-1]
        if sid:
            sid_tot[sid] = {"total": _sm(n, "totalPriceSet"), "subtotal": _sm(n, "subtotalPriceSet")}
    out = {iid: sid_tot[sid] for iid, sid in item_to_sid.items() if sid in sid_tot}
    return {"totals": out}


# ---- Triage: native email triage (hello@ inbox) — same engine as the Streamlit app ------------
class TriageRunIn(BaseModel):
    dry_run: bool = True
    since_days: int | None = None
    max_total: int | None = 40


class TriageCfgIn(BaseModel):
    auto_enabled: bool = False
    interval_min: int = 10
    max_total: int = 40
    since_days: int | None = None


@app.post("/triage/run", dependencies=[Depends(require_key)])
def triage_run(body: TriageRunIn):
    """Classify + file new hello@ inbox mail into the Outlook folders (reuses email_triage.run_triage,
    the verbatim copy of the old Make scenario). dry_run=True previews without moving anything."""
    import email_triage
    try:
        res = email_triage.run_triage(dry_run=bool(body.dry_run),
                                      since_days=body.since_days,
                                      max_total=int(body.max_total or 40))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Triage failed: {e}")
    return res


@app.get("/triage/status", dependencies=[Depends(require_key)])
def triage_status():
    """Automatic-triage settings + the last scheduled/manual run summary (from Supabase config)."""
    try:
        import supabase_db
        cfg = supabase_db.config_get("email_triage") or {}
        status = supabase_db.config_get("email_triage_status") or {}
    except Exception:  # noqa: BLE001
        cfg, status = {}, {}
    return {"config": {"auto_enabled": bool(cfg.get("auto_enabled")),
                       "interval_min": int(cfg.get("interval_min") or 10),
                       "max_total": int(cfg.get("max_total") or 40),
                       "since_days": cfg.get("since_days")},
            "status": status}


@app.post("/triage/config", dependencies=[Depends(require_key)])
def triage_config(body: TriageCfgIn):
    """Turn automatic triage on/off and set the interval. The always-on worker (in the app host)
    reads this same config, so saving here controls the hands-off schedule."""
    try:
        import supabase_db
        cfg = supabase_db.config_get("email_triage") or {}
        cfg.update(auto_enabled=bool(body.auto_enabled), interval_min=int(body.interval_min),
                   max_total=int(body.max_total or 40))
        if body.since_days is not None:
            cfg["since_days"] = int(body.since_days)
        ok = supabase_db.config_set("email_triage", cfg)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't save: {e}")
    if not ok:
        raise HTTPException(status_code=502, detail="Couldn't save (Supabase not configured).")
    return {"ok": True, "config": cfg}


# ---- Daniela's personal assistant (daniela@ morning brief + drafts) -----------------------------
# Private: gated by TRADEHUB_ASSISTANT_KEY (her own passcode, NOT the shared access code). Unlike the
# Statements lock this FAILS CLOSED — with no passcode set on the host, the endpoints refuse, because
# they expose a personal mailbox.
_ASSISTANT_KEY = (os.environ.get("TRADEHUB_ASSISTANT_KEY") or "").strip()
_assistant_running = {"on": False, "started": None, "error": None}


def require_assistant_key(x_tradehub_assistant_key: str | None = Header(default=None)):
    if not _ASSISTANT_KEY:
        raise HTTPException(status_code=503, detail="Assistant not set up — add TRADEHUB_ASSISTANT_KEY on the host.")
    if not x_tradehub_assistant_key or not hmac.compare_digest(x_tradehub_assistant_key, _ASSISTANT_KEY):
        raise HTTPException(status_code=403, detail="Invalid or missing Assistant passcode")


class AssistantRunIn(BaseModel):
    dry_run: bool = False


class AssistantCfgIn(BaseModel):
    auto_enabled: bool | None = None
    run_hour: int | None = None
    drafts_enabled: bool | None = None
    chasers_enabled: bool | None = None
    tidy_enabled: bool | None = None
    chase_days: int | None = None


@app.get("/assistant/lock-status")
def assistant_lock_status():
    return {"configured": bool(_ASSISTANT_KEY)}


@app.get("/assistant/brief", dependencies=[Depends(require_assistant_key)])
def assistant_brief():
    """The latest saved brief + settings + whether a run is in progress."""
    import assistant
    try:
        import supabase_db
        status = supabase_db.config_get("assistant_status") or {}
    except Exception:  # noqa: BLE001
        status = {}
    return {"brief": assistant.get_brief(), "config": assistant.get_config(), "status": status,
            "ticked": assistant.get_ticked(), "running": _assistant_running}


class AssistantTickIn(BaseModel):
    key: str
    done: bool = True


@app.post("/assistant/tick", dependencies=[Depends(require_assistant_key)])
def assistant_tick(body: AssistantTickIn):
    """Tick an item off the brief (it stays ticked across page loads and later runs)."""
    import assistant
    try:
        return {"ok": True, "ticked": assistant.set_ticked(body.key[:500], bool(body.done))}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=str(e))


@app.post("/assistant/run", dependencies=[Depends(require_assistant_key)])
def assistant_run(body: AssistantRunIn):
    """Start a run in the background (it reads, sorts and drafts — can take a couple of minutes).
    The page polls /assistant/brief until `running.on` is false."""
    import threading
    import assistant
    if _assistant_running["on"]:
        return {"started": False, "detail": "Already running"}

    def _go():
        _assistant_running.update(on=True, started=_dt.datetime.now(_dt.timezone.utc).isoformat(), error=None)
        try:
            assistant.run_morning(dry_run=bool(body.dry_run), reason="manual")
        except Exception as e:  # noqa: BLE001
            _assistant_running["error"] = str(e)[:300]
        finally:
            _assistant_running["on"] = False

    threading.Thread(target=_go, name="assistant-run", daemon=True).start()
    return {"started": True}


@app.post("/assistant/config", dependencies=[Depends(require_assistant_key)])
def assistant_config(body: AssistantCfgIn):
    import assistant
    import supabase_db
    cfg = supabase_db.config_get(assistant.CONFIG_KEY) or {}
    for k, v in body.dict().items():
        if v is not None:
            cfg[k] = v
    if "run_hour" in cfg:
        cfg["run_hour"] = max(5, min(11, int(cfg["run_hour"])))
    if not supabase_db.config_set(assistant.CONFIG_KEY, cfg):
        raise HTTPException(status_code=502, detail="Couldn't save (Supabase not configured).")
    return {"ok": True, "config": assistant.get_config()}


class FindPdfIn(BaseModel):
    invoice_no: str
    supplier: str = ""


@app.post("/invoices/{sub_id}/find-pdf", dependencies=[Depends(require_key)])
def invoice_find_pdf(sub_id: str, body: FindPdfIn):
    """For an invoice subitem with NO PDF: hunt the accounts@ mailbox for the invoice's PDF (by
    invoice number, then supplier) and attach it to the Monday subitem so it can be checked."""
    inv = (body.invoice_no or "").strip()
    if not inv:
        return {"ok": False, "detail": "no invoice number to search for"}
    try:
        hit = ds.find_invoice_pdf_in_mail(inv, body.supplier or None)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't search Outlook: {e}")
    if not hit:
        return {"ok": True, "found": False,
                "detail": f"No PDF found in Outlook for invoice {inv}"}
    try:
        attached = ds.add_pdf_to_subitem_file(sub_id, hit["bytes"], hit.get("name") or f"{inv}.pdf")
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Found a PDF but couldn't attach it: {e}")
    return {"ok": bool(attached), "found": True, "attached": bool(attached),
            "filename": hit.get("name"), "from": hit.get("from"), "subject": hit.get("subject"),
            "detail": (f"Attached “{hit.get('name')}” from {hit.get('from')}" if attached
                       else "Found a PDF but Monday didn't confirm the attachment — try again")}


@app.post("/invoices/find-missing-pdfs", dependencies=[Depends(require_key)])
def invoices_find_missing_pdfs(limit: int = 300):
    """Native self-heal: for EVERY Needs-Review invoice with no PDF, hunt accounts@ for its PDF (by
    invoice number + supplier) and attach it — so invoices created without a file (e.g. a legacy Make
    scenario that made the Monday row but didn't attach the PDF, like the Decor8 batch) get their PDF
    from TradeHub, no Make needed. Returns a per-invoice result."""
    try:
        data = ds.fetch_invoices_by_status([_NEEDS_REVIEW_LABEL], limit=limit)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read invoices from Monday: {e}")
    no_pdf = [i for i in (data.get("invoices") or []) if not i.get("asset_id")]
    attached, results = 0, []
    for i in no_pdf:
        inv = (i.get("invoice_no") or "").strip()
        sub_id = str(i.get("sub_id") or "")
        sup = i.get("supplier") or ""
        if not inv or not sub_id:
            continue
        r = {"invoice_no": inv, "supplier": sup, "attached": False}
        try:
            hit = ds.find_invoice_pdf_in_mail(inv, sup or None)
            if hit:
                ok = ds.add_pdf_to_subitem_file(sub_id, hit["bytes"], hit.get("name") or f"{inv}.pdf")
                r["attached"] = bool(ok)
                r["filename"] = hit.get("name")
                attached += 1 if ok else 0
            else:
                r["detail"] = "no PDF found in accounts@"
        except Exception as e:  # noqa: BLE001
            r["detail"] = str(e)[:100]
        results.append(r)
    return {"ok": True, "scanned": len(no_pdf), "attached": attached,
            "not_found": sum(1 for r in results if not r["attached"]), "results": results}


@app.get("/invoices/suggest-order", dependencies=[Depends(require_key)])
def invoice_suggest_order(total: float, supplier: str = ""):
    """Confirm-first hint for a left-behind invoice: live orders whose cost/value matches the
    invoice amount (and supplier). Read-only — nothing is attached."""
    try:
        rows = ds.suggest_orders_by_amount(total, supplier or None)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't search Monday: {e}")
    return {"rows": rows}


class FlagIn(BaseModel):
    reason: str = ""
    email_accounts: bool = False     # also email the supplier's accounts the query (then record it)
    supplier: str = ""
    invoice_no: str = ""
    order_no: str = ""
    to_email: str = ""               # override the looked-up accounts email if given


@app.post("/invoices/{sub_id}/flag", dependencies=[Depends(require_key_or_statements)])
def invoice_flag(sub_id: str, body: FlagIn):
    """Flag an invoice as a Discrepancy on Monday (Payment Status → 'Discrepancy') and save the
    reason on the subitem, so it drops out of Needs Review into the discrepancy queue. If
    email_accounts is set, ALSO email the supplier's accounts team the query (sent from the Accounts
    mailbox; falls back to a Drafts item if direct send is blocked) and record 'Emailed accounts
    <date>' on the subitem so the discrepancy queue shows it's been chased."""
    import invoice_core as core
    try:
        ds.set_invoice_status(sub_id, "Discrepancy")
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't flag on Monday: {e}")
    reason = (body.reason or "").strip()
    if reason:
        try:
            ds.set_subitem_text(sub_id, "text_mm3gh2za", reason[:1500])
        except Exception:  # noqa: BLE001
            pass

    emailed = drafted = False
    email = (body.to_email or "").strip()
    out = {"ok": True}
    if body.email_accounts:
        if not email and body.supplier:
            try:
                email = (ds.list_supplier_emails() or {}).get(core.norm_code(body.supplier)) or ""
            except Exception:  # noqa: BLE001
                email = ""
        out["email"] = email
        if not email:
            out["detail"] = "flagged — but no accounts email on file for this supplier, so nothing was sent"
            return out
        inv = (body.invoice_no or "").strip() or "this invoice"
        on = (body.order_no or "").strip()
        reason_clean = _clean_reason(reason)
        subject = f"Discrepancy on invoice {body.invoice_no}" if (body.invoice_no or "").strip() else "Invoice discrepancy"
        opener = (f"Hope you're well. We've been reviewing invoice {inv}"
                  + (f" (order {on})" if on else "") + " and wanted to flag a discrepancy with you:")
        askp = ("Could you put this right — either credit the invoice in full and re-invoice at the "
                "corrected amount, or raise a credit note for the difference, whichever's easier your "
                "end? We'll clear the invoice alongside its credit note.")
        body_html = _p("Hi,") + _p(_esc(opener)) + _reason_box(reason_clean) + _p(_esc(askp)) \
            + _p("Thanks so much for your help.")
        try:
            ds.send_supplier_message(_ACCOUNTS_MAILBOX, email, subject, body_html)
            emailed = True
        except Exception:  # noqa: BLE001 — direct send blocked/failed → leave a draft to send by hand
            try:
                ds.send_supplier_message(_ACCOUNTS_MAILBOX, email, subject, body_html, draft=True)
                drafted = True
            except Exception:  # noqa: BLE001
                pass
        if emailed or drafted:
            try:
                tag = "Emailed accounts" if emailed else "Drafted to accounts"
                ds.set_subitem_text(sub_id, "text_mm3gjrap", f"{tag} {_dt.date.today().isoformat()}")
            except Exception:  # noqa: BLE001
                pass
        out.update(emailed=emailed, drafted=drafted,
                   detail=("emailed the supplier's accounts" if emailed else
                           "couldn't send directly — left a draft in Accounts to send by hand" if drafted
                           else "flagged, but the email could not be sent or drafted"))
    return out


@app.post("/invoices/{sub_id}/unflag", dependencies=[Depends(require_key)])
def invoice_unflag(sub_id: str):
    """Move a flagged invoice back from 'Discrepancy' to 'Needs Review' (query resolved), so it
    returns to the main checker queue."""
    try:
        ds.set_invoice_status(sub_id, "Needs Review")
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't move back to review on Monday: {e}")
    return {"ok": True}


class SkipIn(BaseModel):
    reason: str | None = None


@app.post("/invoices/{sub_id}/skip", dependencies=[Depends(require_key_or_statements)])
def invoice_skip(sub_id: str, body: SkipIn):
    """Take an invoice out of the checker: set Payment Status to 'No Check Needed' so it drops out of
    Needs Review / Matched / Discrepancy (those queues only fetch labels 3/9/4). It stays on Monday
    with that status (nothing deleted, no QB bill) and can be put back with 'Move back to review'
    (unflag). Any reason is saved on the subitem note. Works for any supplier's invoice."""
    try:
        ds.set_invoice_status(sub_id, "No Check Needed", create_missing=True)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't update status on Monday: {e}")
    reason = (body.reason or "").strip()
    if reason:
        try:
            ds.set_subitem_text(sub_id, "text_mm3gh2za", reason[:1500])
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True}


class FixMarginsIn(BaseModel):
    sub_ids: list[str] = []
    order_item_ids: list[str] = []   # fix by parent order id directly (recon side — any invoice status)


@app.post("/invoices/fix-margins", dependencies=[Depends(require_key_or_statements)])
def invoice_fix_margins(body: FixMarginsIn):
    """Fix the order margin for the selected invoices: add any invoice totals that never made it into
    the order's INV columns on Monday (the cause of a bogus 98%-type margin). Duplicate-safe and
    deduped by order. Returns how many orders were touched and how many totals were filled in."""
    ids = {str(s) for s in (body.sub_ids or []) if s}
    direct_oids = [str(o) for o in (body.order_item_ids or []) if o]
    if not ids and not direct_oids:
        return {"ok": False, "detail": "No invoices selected."}
    sel = []
    if ids:
        try:
            data = ds.fetch_invoices_by_status([_NEEDS_REVIEW_LABEL], limit=500)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"Couldn't read invoices from Monday: {e}")
        sel = [i for i in (data.get("invoices") or []) if str(i.get("sub_id")) in ids]
    done, filled, cleared, repriced = set(), 0, 0, 0

    def _fix(oid):
        nonlocal filled, cleared, repriced
        r = ds.fix_order_margin(oid)   # fill INV slots + clear Total Cost + set £-to-us from Shopify
        filled += r.get("filled", 0)
        cleared += 1 if r.get("cleared_total_cost") else 0
        repriced += 1 if r.get("set_sell") is not None else 0

    # Fix by parent order id directly (the recon side passes these, so it works for an invoice in ANY
    # status — approved/paid included — not just Needs Review).
    for oid in direct_oids:
        if oid in done:
            continue
        done.add(oid)
        try:
            _fix(oid)
        except Exception:  # noqa: BLE001
            pass
    for i in sel:
        oid = i.get("order_item_id")
        ono = (i.get("order_no") or "").strip()
        okey = oid or ono
        if not okey or okey in done:
            continue
        done.add(okey)
        try:
            if not oid and ono:
                o = ds.find_order_item_by_number(ono)
                oid = o.get("id") if o else None
            if oid:
                _fix(oid)
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, "orders": len(done), "filled": filled, "cleared": cleared, "repriced": repriced}


def _save_status(key: str, payload: dict):
    try:
        import supabase_db
        if supabase_db.configured():
            supabase_db.config_set(key, {**payload, "at": _dt.datetime.now(_dt.timezone.utc).isoformat()})
    except Exception:  # noqa: BLE001
        pass


def _get_status(key: str) -> dict:
    try:
        import supabase_db
        return (supabase_db.config_get(key) if supabase_db.configured() else None) or {}
    except Exception:  # noqa: BLE001
        return {}


# ---- Stop / cancel for long background jobs (invoice import, fix-margins sweep) ------------------
# Cooperative cancel: a job's inner loop calls should_cancel() each iteration and stops. The signal
# is an in-process Event (instant, for the normal single-worker case) PLUS a throttled read of the
# job's 'cancel' flag in the status store (so a Stop that lands on another worker still gets through).
import threading as _threading

_CANCEL_EVENTS: dict[str, "_threading.Event"] = {}


def _cancel_event(job_key: str):
    ev = _CANCEL_EVENTS.get(job_key)
    if ev is None:
        ev = _threading.Event()
        _CANCEL_EVENTS[job_key] = ev
    return ev


def _make_should_cancel(job_key: str):
    """A fresh should_cancel() for a job starting now (clears any previous signal)."""
    ev = _cancel_event(job_key)
    ev.clear()
    import time as _t
    state = {"next_db": 0.0}

    def _should():
        if ev.is_set():
            return True
        now = _t.time()
        if now >= state["next_db"]:          # don't hit the store more than ~once every 2.5s
            state["next_db"] = now + 2.5
            try:
                if _get_status(job_key).get("cancel"):
                    ev.set()
                    return True
            except Exception:  # noqa: BLE001
                pass
        return False

    return _should


@app.post("/invoices/cancel-run", dependencies=[Depends(require_key)])
def invoice_cancel_run(which: str = "import"):
    """Stop a running background job the hub started. which=import (invoice importer) or
    margins (fix-margins sweep). Signals the job to stop at its next step (it finishes the item it's on)."""
    key = {"import": "invoice_import_run_status", "margins": "fix_margins_status",
           "dupes": "delete_dupes_status"}.get(which)
    if not key:
        raise HTTPException(status_code=400, detail="unknown job")
    _cancel_event(key).set()
    try:
        cur = _get_status(key) or {}
        _save_status(key, {**cur, "cancel": True, "stopping": True})
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True}


@app.get("/invoices/discrepancy-watch", dependencies=[Depends(require_key)])
def invoice_discrepancy_watch():
    """Report-only (no writes): for every invoice in Discrepancy, the expected credit parsed from its
    note and whether a matching credit note is ALREADY on the order — the first slice of the
    discrepancy resolver, so you can see which ones are ready to close vs still waiting."""
    try:
        return ds.discrepancy_watch_report()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't build the watch report: {str(e)[:180]}")


@app.get("/invoices/duplicates", dependencies=[Depends(require_key)])
def invoice_duplicates():
    """Find duplicate invoices across the board (same order + same invoice number + same total logged
    more than once) — a preview of what the bulk delete would remove. Read-only."""
    try:
        return ds.find_duplicate_invoices()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't scan for duplicates: {str(e)[:180]}")


@app.post("/invoices/duplicates/delete", dependencies=[Depends(require_key)])
def invoice_duplicates_delete():
    """Delete all duplicate invoices board-wide (keeping one per group) and resync each affected
    order's INV slots. Runs in the background so it can be stopped — poll /invoices/duplicates/status,
    stop with /invoices/cancel-run?which=dupes. DESTRUCTIVE: the front-end confirms first."""
    import threading

    def _work():
        should = _make_should_cancel("delete_dupes_status")
        _save_status("delete_dupes_status", {"running": True})
        try:
            r = ds.delete_duplicate_invoices(should_cancel=should)
            _save_status("delete_dupes_status", {
                "running": False, "ok": r.get("ok"), "deleted": r.get("deleted"),
                "orders_touched": r.get("orders_touched"), "cancelled": bool(r.get("cancelled")),
                "errors": (r.get("errors") or [])[:20]})
        except Exception as e:  # noqa: BLE001
            _save_status("delete_dupes_status", {"running": False, "ok": False, "error": str(e)[:200]})

    threading.Thread(target=_work, name="delete-dupes", daemon=True).start()
    return {"ok": True, "started": True}


@app.get("/invoices/duplicates/status", dependencies=[Depends(require_key)])
def invoice_duplicates_status():
    return {"status": _get_status("delete_dupes_status")}


@app.post("/invoices/fix-margins-all", dependencies=[Depends(require_key)])
def invoice_fix_margins_all(dry_run: bool = False):
    """Fix the ~98% margins across the WHOLE board in one go: fill any invoice totals missing from the
    orders' INV slots (duplicate-safe; only touches orders whose margin is unknown or >= 90%). Runs in
    the background so the request returns straight away — poll /invoices/fix-margins-status."""
    import threading

    def _work():
        should = _make_should_cancel("fix_margins_status")
        _save_status("fix_margins_status", {"running": True, "reason": "manual"})
        try:
            r = ds.fix_margins_sweep(dry_run=dry_run, should_cancel=should)
            _save_status("fix_margins_status", {
                "running": False, "ok": r.get("ok"), "orders_checked": r.get("orders_checked"),
                "orders_fixed": r.get("orders_fixed"), "filled": r.get("filled"),
                "cancelled": bool(r.get("cancelled")),
                "total_mismatches": (r.get("total_mismatches") or [])[:40],
                "n_total_mismatches": r.get("n_total_mismatches"),
                "items": (r.get("items") or [])[:40], "reason": "manual", "dry_run": dry_run})
        except Exception as e:  # noqa: BLE001
            _save_status("fix_margins_status", {"running": False, "ok": False, "error": str(e)[:200], "reason": "manual"})

    threading.Thread(target=_work, daemon=True).start()
    return {"ok": True, "started": True}


@app.get("/invoices/fix-margins-status", dependencies=[Depends(require_key)])
def invoice_fix_margins_status():
    """Latest fix-margins sweep result (manual or the daily auto run) + the auto config."""
    try:
        import supabase_db
        cfg = (supabase_db.config_get("fix_margins") if supabase_db.configured() else None) or {}
    except Exception:  # noqa: BLE001
        cfg = {}
    return {"status": _get_status("fix_margins_status"),
            "auto_enabled": cfg.get("auto_enabled", True),
            "interval_min": int(cfg.get("interval_min") or 1440)}


@app.post("/invoices/fix-margins-config", dependencies=[Depends(require_key)])
def invoice_fix_margins_config(body: AutoCfgIn):
    """Turn the daily fix-margins sweep on/off (and set its interval in minutes; 1440 = once a day)."""
    try:
        import supabase_db
        if not supabase_db.configured():
            raise HTTPException(status_code=503, detail="Config store not available.")
        cur = supabase_db.config_get("fix_margins") or {}
        if body.auto_enabled is not None:
            cur["auto_enabled"] = bool(body.auto_enabled)
        if body.interval_min is not None:
            cur["interval_min"] = max(60, int(body.interval_min))
        supabase_db.config_set("fix_margins", cur)
        return {"ok": True, "auto_enabled": cur.get("auto_enabled", True),
                "interval_min": int(cur.get("interval_min") or 1440)}
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't save: {e}")


class ImportRunIn(BaseModel):
    folders: list[str] | None = None      # folder names to scan (e.g. ["Travis Perkins"])
    dry_run: bool = True                  # preview: parse + match, write nothing
    limit: int | None = 15
    since_days: int | None = None


@app.post("/invoices/import-run", dependencies=[Depends(require_key)])
def invoice_import_run(body: ImportRunIn):
    """Run the invoice importer in the background — default a PREVIEW (dry_run) scoped to the given
    Outlook folder(s), so matches (incl. the new delivery-address matching) can be checked before
    anything is written. Poll /invoices/import-run-status. dry_run=false imports for real."""
    import threading
    import invoice_import

    folders = [f.strip() for f in (body.folders or []) if f and f.strip()] or None
    lim = max(1, min(int(body.limit or 15), 60))

    def _work():
        should = _make_should_cancel("invoice_import_run_status")
        _save_status("invoice_import_run_status", {"running": True, "dry_run": body.dry_run,
                                                   "folders": folders})
        try:
            r = invoice_import.run_import(folders=folders, dry_run=body.dry_run,
                                          limit_per_folder=lim, max_total=lim, since_days=body.since_days,
                                          should_cancel=should)
            _save_status("invoice_import_run_status", {
                "running": False, "dry_run": body.dry_run, "folders": folders,
                **{k: r.get(k) for k in ("ok", "scanned", "imported", "skipped", "failed",
                                         "ignored", "archived", "capped", "error")},
                "cancelled": bool(r.get("cancelled")),
                "items": (r.get("items") or [])[:60]})
        except Exception as e:  # noqa: BLE001
            _save_status("invoice_import_run_status", {"running": False, "ok": False, "error": str(e)[:200]})

    threading.Thread(target=_work, daemon=True).start()
    return {"ok": True, "started": True}


@app.get("/invoices/import-run-status", dependencies=[Depends(require_key)])
def invoice_import_run_status():
    """Latest hub-triggered import run (preview or live)."""
    return {"status": _get_status("invoice_import_run_status")}


@app.get("/invoices/{sub_id}/order", dependencies=[Depends(require_key)])
def invoice_order_view(sub_id: str, order_item_id: str | None = None):
    """The Monday-like order view for an invoice: the parent order (totals, margin, stage, supplier),
    its INV1..INV6 slots (and what's in each), and every sibling invoice on that order — so the whole
    order can be seen (and amended) from the checker without opening Monday. Pass order_item_id (the
    checker list already has it) so the order is read directly rather than via the subitem's parent."""
    try:
        view = ds.fetch_invoice_order_view(sub_id, order_item_id=order_item_id)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read the order from Monday: {e}")
    if not view:
        raise HTTPException(status_code=404, detail="No parent order found for this invoice")
    return view


class NoteIn(BaseModel):
    note: str = ""


@app.post("/invoices/{sub_id}/note", dependencies=[Depends(require_key)])
def invoice_note(sub_id: str, body: NoteIn):
    """Save a note on an invoice (subitem Notes column, text_mm3gh2za) — for invoices stuck for any
    reason. Empty note clears it."""
    try:
        ds.set_subitem_text(sub_id, "text_mm3gh2za", (body.note or "")[:2000])
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't save the note on Monday: {e}")
    return {"ok": True}


class OrderFieldIn(BaseModel):
    order_item_id: str
    col: str                       # must be one of ds.ORDER_EDITABLE_COLS (INV1..INV6 / numbers48 / numbers6)
    value: float | None = None     # None / "" clears the cell


@app.post("/invoices/order-set", dependencies=[Depends(require_key)])
def invoice_order_set(body: OrderFieldIn):
    """Amend an editable column on the parent ORDER from the checker: an INV1..INV6 slot, '£ to us'
    (numbers48) or '£ to supplier' (numbers6). Writes straight to Monday."""
    if body.col not in ds.ORDER_EDITABLE_COLS:
        raise HTTPException(status_code=400, detail="That column can't be edited from here")
    if not body.order_item_id:
        raise HTTPException(status_code=400, detail="order_item_id is required")
    try:
        ds.set_order_number(body.order_item_id, body.col, body.value)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't write to Monday: {e}")
    return {"ok": True}


class DeleteInvoiceIn(BaseModel):
    order_item_id: str = ""     # parent order, so its INV slots can be resynced after the deletion


@app.post("/invoices/{sub_id}/delete", dependencies=[Depends(require_key)])
def invoice_delete(sub_id: str, body: DeleteInvoiceIn):
    """Delete a duplicated/incorrect invoice (a Monday subitem) and then resync the parent ORDER's
    INV1..INV6 slots so the columns — and the Monday margin — are right again. DESTRUCTIVE: the
    front-end confirms first. If order_item_id isn't supplied it's resolved from the subitem before
    deletion (it's needed afterwards to repair the slots)."""
    oid = (body.order_item_id or "").strip()
    if not oid:
        try:
            oid = ds._resolve_parent_order_id(sub_id, ds.get_token()) or ""
        except Exception:  # noqa: BLE001
            oid = ""
    try:
        ds.delete_subitem(sub_id)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't delete the invoice on Monday: {str(e)[:180]}")
    resynced = None
    if oid:
        try:
            resynced = ds.resync_order_inv_slots(oid)
        except Exception:  # noqa: BLE001
            resynced = None
    return {"ok": True, "order_item_id": oid, "resynced": resynced}


@app.get("/invoices/import-issues", dependencies=[Depends(require_key)])
def invoice_import_issues(limit: int = 100):
    """Invoices that DIDN'T import as Monday subitems (newest first) — the 'no matching order' and
    unreadable ones — so they can be seen and chased instead of silently left."""
    try:
        import supabase_db
        rows = supabase_db.invoice_import_recent(limit=int(limit), status="failed") or []
    except Exception:  # noqa: BLE001
        rows = []
    out = []
    for r in rows:
        detail = r.get("detail") or ""
        m = _re.match(r"^\s*(\d{4}-\d{2}-\d{2})\s*·\s*(.*)$", detail)   # invoice date prefix, if present
        inv_date = m.group(1) if m else None
        why = m.group(2) if m else detail
        out.append({"id": r.get("internet_id"), "invoice_no": r.get("invoice_no"),
                    "supplier": r.get("supplier"), "order_no": r.get("order_no"),
                    "total": r.get("total"), "inv_date": inv_date, "detail": why, "at": r.get("at")})
    return {"rows": out}


class ClearIn(BaseModel):
    ids: list[str]


@app.post("/invoices/import-issues/clear-on-monday", dependencies=[Depends(require_key)])
def invoice_import_clear_on_monday():
    """Sweep the whole 'didn't import' list and clear every invoice whose number is ALREADY a
    subitem on Monday (batched — one query per 50 invoices, not one per invoice)."""
    try:
        import supabase_db
        rows = supabase_db.invoice_import_recent(limit=500, status="failed") or []
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't read the list: {e}")
    norm = lambda s: _re.sub(r"[^a-z0-9]", "", str(s or "").lower())
    by_norm = {}
    nums = []
    for r in rows:
        inv = (r.get("invoice_no") or "").strip()
        if not inv or not r.get("internet_id"):
            continue
        by_norm.setdefault(norm(inv), []).append(r["internet_id"])
        nums.append(inv)
    # Which of these invoice numbers exist as subitems (names) on the invoices subitems board?
    on_monday = set()
    q = ('query($b:ID!,$vals:[String]!){items_page_by_column_values(board_id:$b,limit:500,'
         'columns:[{column_id:"name",column_values:$vals}]){items{name}}}')
    try:
        tok = ds.get_token()
        uniq = list(dict.fromkeys(nums))
        for i in range(0, len(uniq), 50):
            chunk = uniq[i:i + 50]
            data = ds._monday_gql(q, {"b": str(ds.SUBITEMS_BOARD_ID), "vals": chunk}, tok)
            for it in (((data.get("items_page_by_column_values") or {}).get("items")) or []):
                on_monday.add(norm(it.get("name")))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't check Monday: {e}")
    ids = [iid for n, lst in by_norm.items() if n in on_monday for iid in lst]
    try:
        import supabase_db
        cleared = supabase_db.invoice_import_clear(ids)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't clear: {e}")
    return {"ok": True, "checked": len(rows), "on_monday": len(on_monday), "cleared": cleared}


@app.post("/invoices/import-issues/clear", dependencies=[Depends(require_key)])
def invoice_import_issues_clear(body: ClearIn):
    """Clear the selected failed-import rows (by id) off the 'didn't import' list — marked 'cleared',
    so they drop off AND won't be retried."""
    try:
        import supabase_db
        n = supabase_db.invoice_import_clear(body.ids)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't clear: {e}")
    return {"ok": True, "cleared": n}


@app.get("/triage/history", dependencies=[Depends(require_key)])
def triage_history(limit: int = 100, only_failed: bool = False):
    """Recent triage outcomes for the history view (newest first). only_failed → just the ones that
    didn't get filed."""
    try:
        import supabase_db
        rows = supabase_db.email_triage_recent(limit=int(limit),
                                               status="failed" if only_failed else None) or []
    except Exception:  # noqa: BLE001
        rows = []
    return {"rows": rows}


# ---- Pricing tab: supplier pricelists + delivery charges ---------------------------------------
_FEED_PATH = Path(__file__).resolve().parent.parent / "pricing_lookup.json"
_OV_PATH = Path(__file__).resolve().parent.parent / "price_overrides.json"
_DELIV_NAMES = {"upb": "UPB", "nbp": "NBP", "eurocell": "Eurocell", "travisperkins": "Travis Perkins",
                "gap": "GAP", "pjh": "PJH", "molan": "Molan", "decor8": "Decor8",
                "chasehardware": "Chase Hardware", "bricklink": "Bricklink", "markovitz": "Markovitz",
                "storm": "Storm", "mbdecor": "MB Decor"}


def _load_json(path):
    import json
    try:
        return json.load(open(path, encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


@app.get("/pricing/suppliers", dependencies=[Depends(require_key)])
def pricing_suppliers():
    """Suppliers we hold cost prices for, with how many priced SKUs each has (feed + overrides)."""
    from collections import Counter
    c = Counter()
    for it in (_load_json(_FEED_PATH).get("items") or []):
        for o in (it.get("offers") or []):
            if o.get("s"):
                c[o["s"]] += 1
    ov = _load_json(_OV_PATH)
    for sup, skus in ov.items():
        if not sup.startswith("_") and isinstance(skus, dict):
            # merge an override block onto a feed supplier of the same canonical name where possible
            disp = next((s for s in c if _canon(s) == _canon(sup)), sup)
            c[disp] += len(skus)
    return {"suppliers": [{"supplier": s, "count": n, "date": _pl_date_for(s)}
                          for s, n in sorted(c.items(), key=lambda x: (-x[1], x[0].lower()))]}


_TXN_FEE = 0.018   # Shopify transaction fee used for the net (after-fee) margin


def _norm_sku(s):
    return _re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _pl_date_for(supplier):
    """The supplier's own pricelist date (e.g. 'Oct 2026') from price_overrides '_pricelist_dates'."""
    for k, v in (_load_json(_OV_PATH).get("_pricelist_dates") or {}).items():
        if _canon(k) == _canon(supplier):
            return v
    return None


@app.get("/pricing/prices", dependencies=[Depends(require_key)])
def pricing_prices(supplier: str, q: str = "", limit: int = 500, sort: str = "sku", dir: str = "asc"):
    """This supplier's priced SKUs: ex-VAT cost (feed + overrides), the Shopify product name (or a
    'not on Shopify' flag), our sell price, and the net margin after the transaction fee. Sorted
    across the WHOLE matched set (by sku/cost/sell/margin) before the cap. `updated` is when the
    price feed was last rebuilt."""
    feed = _load_json(_FEED_PATH)
    updated = feed.get("generated_at")
    items = feed.get("items") or []
    sup_c = _canon(supplier)
    ql = (q or "").strip().lower()

    # Index every feed SKU's Shopify name + sell, and this supplier's feed cost.
    idx, sup_cost = {}, {}
    for it in items:
        ns = _norm_sku(it.get("sku"))
        if not ns:
            continue
        idx[ns] = {"sku": (it.get("sku") or "").strip(), "name": (it.get("name") or "").strip(),
                   "sell": it.get("sell") if isinstance(it.get("sell"), (int, float)) else None}
        for o in (it.get("offers") or []):
            if _canon(o.get("s")) == sup_c and isinstance(o.get("c"), (int, float)):
                sup_cost[ns] = o["c"]
                break

    # Overrides for this supplier WIN on cost (and add SKUs the feed doesn't price from them).
    ov_cost = {}
    for sup, skus in _load_json(_OV_PATH).items():
        if sup.startswith("_") or not isinstance(skus, dict) or _canon(sup) != sup_c:
            continue
        for sk, cst in skus.items():
            if isinstance(cst, (int, float)):
                ov_cost[_norm_sku(sk)] = (sk, cst)

    def _row(ns, cost, is_override, sku_fallback=None):
        info = idx.get(ns) or {}
        sku = info.get("sku") or sku_fallback or ns
        name = info.get("name") or ""
        sell = info.get("sell")
        on_shopify = bool(name)
        margin = None
        if isinstance(sell, (int, float)) and sell > 0 and isinstance(cost, (int, float)):
            margin = round((sell - cost - sell * _TXN_FEE) / sell * 100, 1)
        return {"sku": sku, "name": name, "on_shopify": on_shopify, "cost": cost,
                "sell": sell, "margin": margin, "source": "override" if is_override else "feed"}

    all_ns = set(sup_cost) | set(ov_cost)
    allrows = []
    for ns in all_ns:
        is_ov = ns in ov_cost
        cost = ov_cost[ns][1] if is_ov else sup_cost[ns]
        sk_fb = ov_cost[ns][0] if is_ov else None
        row = _row(ns, cost, is_ov, sk_fb)
        if ql and ql not in (row["sku"] or "").lower() and ql not in (row["name"] or "").lower():
            continue
        allrows.append(row)
    # Sort the WHOLE matched set before capping, so e.g. "lowest margin" shows the true worst.
    reverse = (dir or "asc").lower() == "desc"
    if sort in ("cost", "sell", "margin"):
        INF = float("inf")
        allrows.sort(key=lambda r: (r.get(sort) if isinstance(r.get(sort), (int, float)) else INF),
                     reverse=reverse)
    else:
        allrows.sort(key=lambda r: (r.get("sku") or "").lower(), reverse=reverse)
    total = len(allrows)
    rows = allrows[:limit]
    return {"rows": rows, "total": total, "capped": total > len(rows),
            "updated": updated, "fee_pct": round(_TXN_FEE * 100, 2),
            "pricelist_date": _pl_date_for(supplier)}


_UMBRELLA_BUILDING = "Building materials"   # cladding/roofline + building plastics + builders' merchants
_DELIV_CATEGORY = {
    "upb": _UMBRELLA_BUILDING, "ajw": _UMBRELLA_BUILDING, "southern sheeting": _UMBRELLA_BUILDING,
    "nbp": _UMBRELLA_BUILDING, "eurocell": _UMBRELLA_BUILDING,
    "travis perkins": _UMBRELLA_BUILDING, "markovitz": _UMBRELLA_BUILDING, "gap": _UMBRELLA_BUILDING,
    "bricklink": _UMBRELLA_BUILDING,
    "pjh": "Bathrooms & plumbing", "carron": "Bathrooms & plumbing",
    "molan": "Polycarbonate & roofing", "storm": "Polycarbonate & roofing",
    "decor8": "Paint & decorating", "mbdecor": "Paint & decorating",
    "chase hardware": "Ironmongery & hardware",
    "ctie": "Electricals",
    "jb kind": "Internal doors", "lpd": "Internal doors", "deanta": "Internal doors",
    "dolle": "Stairs & loft ladders",
}


def _cat_for(name):
    return _DELIV_CATEGORY.get((name or "").lower().split(" (")[0].strip(), "Other")


def _door_detail(base, step, cap, max_doors, extra_rows):
    """Per-door band table [[label, '£x.xx'], ...] for a door supplier (base + step/door, capped)."""
    rows = []
    for d in range(1, max_doors + 1):
        amt = min(base + (d - 1) * step, cap)
        label = f"{d} door{'s' if d > 1 else ''}"
        if amt >= cap:
            rows.append([f"{d}+ doors (cap)", f"£{cap:,.2f}"])
            break
        rows.append([label, f"£{amt:,.2f}"])
    return {"title": "Per door (ex VAT) — before any area surcharge",
            "headers": ["Doors", "We pay"], "rows": rows + extra_rows}


def _delivery_catalog():
    """Per-supplier delivery: what the supplier charges US (ex VAT) and what we charge the CUSTOMER,
    grouped by category. Door suppliers + AJW carry an expandable `detail` table. Flat rules come
    from delivery_rules.FLAT; AJW from ajw_delivery. Customer delivery for non-AJW is Shopify shipping."""
    import delivery_rules as dr
    import customer_delivery as cdl
    rows = []
    for key, (flat, free) in dr.FLAT.items():
        # Customer-facing charge: use our customer-delivery table where we have one, else it's the
        # per-order rate set in Shopify shipping. The table feeds split-order '£ to us' attribution.
        cust = cdl.describe(key) or "Set in Shopify shipping"
        rows.append({"supplier": _DELIV_NAMES.get(key, key.title()), "basis": "Flat rate",
                     "we_pay": f"£{flat:,.2f}",
                     "free_over": (f"free over £{free:,.0f}" if free else "no free threshold"),
                     "customer": cust, "notes": "", "detail": None})
    try:
        import ajw_delivery
        data = ajw_delivery._data()
        zr = []
        for z, info in (data.get("zones") or {}).items():
            if info.get("ajw_rate") is None:
                zr.append([z, "Quote per order", "—", "Quote required", "—"])
            else:
                zr.append([z, f"£{info['ajw_rate']:,.2f}", f"£{info['ajw_free']:,.0f}",
                           f"£{info['cust_rate']:,.2f}", f"£{info['cust_free']:,.0f}"])
        rows.append({"supplier": "AJW (Cedral)", "basis": "Postcode zone", "we_pay": "£40–£115 by zone",
                     "free_over": "free over each zone's ex-VAT cost threshold",
                     "customer": "£39.99–£114.99 by zone (free over the zone threshold)",
                     "notes": "Scotland/NI/islands quoted per order; +£75 mechanical offload per drop",
                     "detail": {"title": "By postcode zone (ex VAT)",
                                "headers": ["Zone", "We pay", "Free over (our cost)", "Customer", "Customer free over"],
                                "rows": zr}})
    except Exception:  # noqa: BLE001
        pass
    rows += [
        {"supplier": "Carron", "basis": "Postcode zone", "we_pay": "£25–£85 by zone",
         "free_over": "Zone 1 free over £250", "customer": "Set in Shopify shipping",
         "notes": "Ireland quoted", "detail": None},
        {"supplier": "C Tie", "basis": "Postcode zone", "we_pay": "£7 UK mainland / £13 NI (BT)",
         "free_over": "UK free over £100 / NI free over £250", "customer": "Set in Shopify shipping",
         "notes": "", "detail": None},
        {"supplier": "Southern Sheeting", "basis": "Postcode zone", "we_pay": "by postcode colour zone",
         "free_over": "by zone", "customer": "Set in Shopify shipping", "notes": "", "detail": None},
        {"supplier": "MB Decor", "basis": "Flat rate", "we_pay": "£25 (£35 Greater London)",
         "free_over": "no free threshold", "customer": "Set in Shopify shipping",
         "notes": "£25 standard delivery; £35 for Greater London postcodes.", "detail": None},
        {"supplier": "Storm", "basis": "Per product type", "we_pay": "£21+VAT poly / £80 decking / £80 cladding",
         "free_over": "no free threshold", "customer": "Set in Shopify shipping",
         "notes": "Polycarbonate sheeting carriage doubles to Scotland.",
         "detail": {"title": "Per product type (ex VAT)", "headers": ["Product", "We pay"],
                    "rows": [["Polycarbonate sheeting", "£21.00 + VAT"],
                             ["Polycarbonate sheeting — Scotland", "£42.00 + VAT (double)"],
                             ["Decking", "£80.00"], ["Cladding", "£80.00"]]}},
        {"supplier": "Dolle", "basis": "Per product", "we_pay": "highest per-product band on the order",
         "free_over": "—", "customer": "Set in Shopify shipping", "notes": "", "detail": None},
    ]
    # Internal doors — per-door tables (same expandable treatment as AJW's zones).
    jb = {"title": "Per door (ex VAT)", "headers": ["Doors", "We pay"],
          "rows": [["1 door", "£42.00"], ["2 doors", "£47.00"], ["3 doors", "£52.00"],
                   ["4 doors", "£57.00"], ["5+ doors", "£62.00"], ["Ironmongery only", "£15.00"]]}
    lpd = _door_detail(dr.LPD_DOOR_BASE, dr.LPD_DOOR_STEP, dr.LPD_DOOR_CAP, 9,
                       [["Hardware only", "£15.00 (≤10 packs) / £20.00 (>10)"]])
    deanta = _door_detail(dr.DEANTA_DOOR_BASE, dr.DEANTA_DOOR_STEP, dr.DEANTA_DOOR_CAP, 7,
                          [["Hardware only", "£8.00 (<£100) / free ≥£100 or shipped with doors"],
                           ["Next-day / express", "+£50.00"]])
    rows += [
        {"supplier": "JB Kind", "basis": "Per door", "we_pay": "£42–£62 by door count",
         "free_over": "—", "customer": "Set in Shopify shipping",
         "notes": "Some Scottish & island postcodes excluded / POA.", "detail": jb},
        {"supplier": "LPD", "basis": "Per door", "we_pay": "£40–£80 by door count",
         "free_over": "—", "customer": "Set in Shopify shipping",
         "notes": "+ area surcharge: London congestion +£15; Scottish Highlands & islands £20–£95; some areas POA.",
         "detail": lpd},
        {"supplier": "Deanta", "basis": "Per door", "we_pay": "£40–£70 by door count",
         "free_over": "—", "customer": "Set in Shopify shipping",
         "notes": "+ area surcharge £20–£150 (Scottish Highlands & islands); HS / IV40+ POA. Next-day +£50.",
         "detail": deanta},
    ]
    for r in rows:
        r["category"] = _cat_for(r["supplier"])
    rows.sort(key=lambda r: (r["category"], r["supplier"].lower()))
    return rows


@app.get("/pricing/delivery", dependencies=[Depends(require_key)])
def pricing_delivery():
    return {"rows": _delivery_catalog()}


# ---- Site Health (website monitoring → tasks). Phase 1: product checks. DORMANT by default. -----
# Nothing here changes the live site — it only reads the store and records tasks. The on-demand scan
# runs even while dormant so it can be tried; webhooks/scheduling only start when enabled in the new year.
def _site_cfg() -> dict:
    import supabase_db as sdb
    base = {"enabled": False, "min_images": 2, "min_desc_chars": 60, "margin_min": 15.0,
            "order_days": 30, "speed_strategy": "mobile", "perf_min": 50.0, "lcp_max": 2.5,
            "cls_max": 0.1}
    try:
        saved = sdb.config_get("site_health", {}) or {}
        if isinstance(saved, dict):
            base.update({k: v for k, v in saved.items() if v is not None})
    except Exception:  # noqa: BLE001
        pass
    return base


@app.get("/site/config", dependencies=[Depends(require_key)])
def site_config():
    return {"config": _site_cfg()}


class SiteCfgIn(BaseModel):
    enabled: bool | None = None
    min_images: int | None = None
    min_desc_chars: int | None = None
    margin_min: float | None = None
    order_days: int | None = None
    speed_strategy: str | None = None
    perf_min: float | None = None
    lcp_max: float | None = None
    cls_max: float | None = None


@app.post("/site/config", dependencies=[Depends(require_key)])
def site_config_set(body: SiteCfgIn):
    import supabase_db as sdb
    cur = _site_cfg()
    for k, v in body.dict().items():
        if v is not None:
            cur[k] = v
    sdb.config_set("site_health", cur)
    return {"ok": True, "config": cur}


@app.post("/site/scan", dependencies=[Depends(require_key)])
def site_scan(limit: int | None = None):
    """Run a product scan in the BACKGROUND → sync tasks. Poll /site/scan-status. Read-only on the
    store; never changes it. Runs even while dormant so it can be tried."""
    import threading
    import uuid
    import site_health
    import supabase_db as sdb
    job = uuid.uuid4().hex[:12]
    _save_status("site_scan", {"pending": True, "job": job, "flagged": 0, "opened": 0, "closed": 0})
    cfg = _site_cfg()
    checks_cfg = {k: cfg.get(k) for k in ("min_images", "min_desc_chars", "margin_min")}

    def _work():
        flagged = opened = closed = 0
        try:
            for hit in site_health.scan(limit=limit, cfg=checks_cfg):
                flagged += 1
                o, c = sdb.site_task_sync("product", hit["entity_id"], hit["entity_title"],
                                          hit["entity_url"], hit["findings"])
                opened += o
                closed += c
                _save_status("site_scan", {"pending": True, "job": job, "flagged": flagged,
                                           "opened": opened, "closed": closed})
            _save_status("site_scan", {"pending": False, "ok": True, "job": job, "flagged": flagged,
                                       "opened": opened, "closed": closed})
        except Exception as e:  # noqa: BLE001
            _save_status("site_scan", {"pending": False, "ok": False, "job": job,
                                       "error": str(e)[:300], "flagged": flagged})

    threading.Thread(target=_work, name="site-scan", daemon=True).start()
    return {"ok": True, "pending": True, "job": job}


@app.get("/site/scan-status", dependencies=[Depends(require_key)])
def site_scan_status():
    return _get_status("site_scan") or {"pending": False}


@app.post("/site/orders/scan", dependencies=[Depends(require_key)])
def site_orders_scan(limit: int | None = None, days: int | None = None):
    """Run an ORDER scan in the BACKGROUND → sync tasks (kind='order'). Flags orders sold below cost or
    under target margin AFTER discounts. Poll /site/orders/scan-status. Read-only on the store."""
    import threading
    import uuid
    import site_health_orders as sho
    import supabase_db as sdb
    job = uuid.uuid4().hex[:12]
    _save_status("site_scan_orders", {"pending": True, "job": job, "flagged": 0, "opened": 0, "closed": 0})
    cfg = _site_cfg()
    checks_cfg = {"margin_min": cfg.get("margin_min"),
                  "order_days": int(days) if days else cfg.get("order_days")}

    def _work():
        flagged = opened = closed = 0
        try:
            for hit in sho.scan_orders(limit=limit, cfg=checks_cfg):
                flagged += 1
                o, c = sdb.site_task_sync("order", hit["entity_id"], hit["entity_title"],
                                          hit["entity_url"], hit["findings"])
                opened += o
                closed += c
                _save_status("site_scan_orders", {"pending": True, "job": job, "flagged": flagged,
                                                  "opened": opened, "closed": closed})
            _save_status("site_scan_orders", {"pending": False, "ok": True, "job": job,
                                              "flagged": flagged, "opened": opened, "closed": closed})
        except Exception as e:  # noqa: BLE001
            _save_status("site_scan_orders", {"pending": False, "ok": False, "job": job,
                                              "error": str(e)[:300], "flagged": flagged})

    threading.Thread(target=_work, name="site-scan-orders", daemon=True).start()
    return {"ok": True, "pending": True, "job": job}


@app.get("/site/orders/scan-status", dependencies=[Depends(require_key)])
def site_orders_scan_status():
    return _get_status("site_scan_orders") or {"pending": False}


@app.post("/site/homepage/scan", dependencies=[Depends(require_key)])
def site_homepage_scan():
    """Check the live homepage (loads + has content + a Claude pass for expired/seasonal content) →
    sync tasks (kind='homepage'). Background; poll /site/homepage/scan-status. Read-only."""
    import threading
    import uuid
    import site_health_homepage as shh
    import supabase_db as sdb
    job = uuid.uuid4().hex[:12]
    _save_status("site_scan_homepage", {"pending": True, "job": job, "flagged": 0, "opened": 0, "closed": 0})
    cfg = _site_cfg()

    def _work():
        flagged = opened = closed = 0
        try:
            for hit in shh.scan_homepage(cfg=cfg):
                flagged += 1
                o, c = sdb.site_task_sync("homepage", hit["entity_id"], hit["entity_title"],
                                          hit["entity_url"], hit["findings"])
                opened += o
                closed += c
            # when nothing is flagged, still reconcile so a previously-open issue auto-closes
            if flagged == 0:
                sdb.site_task_sync("homepage", "homepage", "Homepage",
                                   shh.homepage_url(), [])
            _save_status("site_scan_homepage", {"pending": False, "ok": True, "job": job,
                                                "flagged": flagged, "opened": opened, "closed": closed})
        except Exception as e:  # noqa: BLE001
            _save_status("site_scan_homepage", {"pending": False, "ok": False, "job": job,
                                                "error": str(e)[:300], "flagged": flagged})

    threading.Thread(target=_work, name="site-scan-homepage", daemon=True).start()
    return {"ok": True, "pending": True, "job": job}


@app.get("/site/homepage/scan-status", dependencies=[Depends(require_key)])
def site_homepage_scan_status():
    return _get_status("site_scan_homepage") or {"pending": False}


@app.post("/site/speed/scan", dependencies=[Depends(require_key)])
def site_speed_scan():
    """Measure Core Web Vitals (PageSpeed Insights) on the key pages → sync tasks (kind='speed').
    Background; poll /site/speed/scan-status. Read-only; just measures pages."""
    import threading
    import uuid
    import site_health_speed as shs
    import supabase_db as sdb
    job = uuid.uuid4().hex[:12]
    _save_status("site_scan_speed", {"pending": True, "job": job, "flagged": 0, "opened": 0, "closed": 0})
    cfg = _site_cfg()
    checks_cfg = {k: cfg.get(k) for k in ("speed_strategy", "perf_min", "lcp_max", "cls_max") if cfg.get(k) is not None}

    def _work():
        flagged = opened = closed = measured = 0
        errors = []
        try:
            for hit in shs.scan_speed(cfg=checks_cfg):
                if not hit.get("ok"):
                    if hit.get("error"):
                        errors.append(hit["error"])
                    continue                 # don't sync a failed measurement (would auto-close real issues)
                measured += 1
                if hit["findings"]:
                    flagged += 1
                o, c = sdb.site_task_sync("speed", hit["entity_id"], hit["entity_title"],
                                          hit["entity_url"], hit["findings"])
                opened += o
                closed += c
            ok = measured > 0 and not errors
            _save_status("site_scan_speed", {"pending": False, "ok": ok, "job": job, "flagged": flagged,
                                             "opened": opened, "closed": closed,
                                             "error": ("; ".join(dict.fromkeys(errors)) if errors else None)})
        except Exception as e:  # noqa: BLE001
            _save_status("site_scan_speed", {"pending": False, "ok": False, "job": job,
                                             "error": str(e)[:300], "flagged": flagged})

    threading.Thread(target=_work, name="site-scan-speed", daemon=True).start()
    return {"ok": True, "pending": True, "job": job}


@app.get("/site/speed/scan-status", dependencies=[Depends(require_key)])
def site_speed_scan_status():
    return _get_status("site_scan_speed") or {"pending": False}


@app.get("/site/digest", dependencies=[Depends(require_key)])
def site_digest():
    """Cross-cutting 'daily digest' — open-task counts across products, orders, homepage and speed, so
    you can see the whole site's health at a glance. Read-only; computed on demand."""
    import datetime as _dt
    import supabase_db as sdb
    out = {"generated_at": _dt.datetime.utcnow().isoformat() + "Z", "sections": {}}
    for kind, label in (("product", "Products"), ("order", "Orders"), ("homepage", "Homepage"),
                        ("speed", "Speed")):
        s = sdb.site_tasks_summary(kind=kind) or {}
        out["sections"][kind] = {"label": label, "open": s.get("open", 0), "high": s.get("high", 0),
                                 "by_check": s.get("by_check", {})}
    out["open_total"] = sum(v["open"] for v in out["sections"].values())
    out["high_total"] = sum(v["high"] for v in out["sections"].values())
    return out


@app.get("/site/tasks", dependencies=[Depends(require_key)])
def site_tasks(kind: str = "product", status: str = "open", fixable: str | None = None):
    import supabase_db as sdb
    return {"tasks": sdb.site_tasks_list(kind=(kind or None), status=(status or None), fixable=fixable),
            "summary": sdb.site_tasks_summary(kind=(kind or None))}


class SiteTaskStatusIn(BaseModel):
    key: str
    status: str


@app.post("/site/tasks/status", dependencies=[Depends(require_key)])
def site_task_status(body: SiteTaskStatusIn):
    import supabase_db as sdb
    if body.status not in ("open", "dismissed", "approved", "fixed"):
        raise HTTPException(status_code=400, detail="bad status")
    return {"ok": sdb.site_task_set_status(body.key, body.status)}


class SiteFixIn(BaseModel):
    keys: list[str]


@app.post("/site/fix/prepare", dependencies=[Depends(require_key)])
def site_fix_prepare(body: SiteFixIn):
    """DRAFT fixes for a batch of 'Claude can fix' product tasks (alt/SEO/description). Read-only —
    never writes to Shopify. Returns {key: draft}. Applying is a separate approved step."""
    import site_health_fix as fx
    try:
        return {"ok": True, "drafts": fx.prepare(body.keys or [])}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't draft fixes: {str(e)[:200]}")


class SiteApplyItem(BaseModel):
    key: str
    draft: dict


class SiteApplyIn(BaseModel):
    items: list[SiteApplyItem]


@app.post("/site/fix/apply", dependencies=[Depends(require_key)])
def site_fix_apply(body: SiteApplyIn):
    """APPLY approved drafted fixes to Shopify (SEO title/description, product description, image alt).
    Only the drafts you pass are written. Logs before/after + marks tasks fixed. Never touches prices,
    variants, publication or the theme."""
    import site_health_apply as ap
    try:
        return {"ok": True, "results": ap.apply([i.dict() for i in (body.items or [])])}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't apply: {str(e)[:200]}")


@app.get("/site/fix/log", dependencies=[Depends(require_key)])
def site_fix_log(limit: int = 200):
    """What Claude actually changed (and what failed / was undone) via Site Health — the change log."""
    import supabase_db as sdb
    return {"log": sdb.site_fix_log_recent(limit=limit)}


class SiteUndoIn(BaseModel):
    ref: str
    before: dict = {}
    applied: list[str] = []


@app.post("/site/fix/undo", dependencies=[Depends(require_key)])
def site_fix_undo(body: SiteUndoIn):
    """UNDO an applied product fix — writes the logged before-state back to Shopify and reopens the
    affected tasks. Only reverses the safe product-data fields that were changed."""
    import site_health_apply as ap
    try:
        return {"ok": True, "result": ap.undo(body.ref, body.before or {}, body.applied or [])}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't undo: {str(e)[:200]}")


# ---- Quotes: Cedral cladding take-off → priced quote (all-AJW) ---------------------------------
class CedralQuoteIn(BaseModel):
    system: str = "Lap"                 # "Lap" or "Click"
    colour: str = ""
    input_mode: str = "area"            # "area" | "hw" (height×width) | "boards"
    board_count: int | None = None
    gross_area_m2: float = 0.0
    openings_m2: float = 0.0
    wall_height_m: float | None = None
    total_width_m: float | None = None
    num_windows: int | None = None
    external_corners: int | None = None
    internal_corners: int = 0
    wants_trims: bool = True
    wants_battens: bool = False
    wants_screws: bool = True


@app.post("/quotes/cedral", dependencies=[Depends(require_key)])
def quote_cedral(body: CedralQuoteIn):
    """Cedral take-off → matched Shopify variants → priced quote. Cedral boards/trims/fixings are
    costed ONLY from AJW (a supplier's price is never crossed). Lines that aren't a Cedral/AJW
    product are flagged, not cross-sourced. Returns priced lines, totals, caveats and the discount."""
    import quote_core as qc
    import order_processing as op
    clad = {"product": f"Cedral {body.system}".strip(), "colour": body.colour,
            "input_mode": body.input_mode, "board_count": body.board_count,
            "gross_area_m2": body.gross_area_m2, "openings_m2": body.openings_m2,
            "wall_height_m": body.wall_height_m, "total_width_m": body.total_width_m,
            "num_windows": body.num_windows, "external_corners": body.external_corners,
            "internal_corners": body.internal_corners, "wants_trims": body.wants_trims,
            "wants_battens": body.wants_battens, "wants_screws": body.wants_screws}
    raw, cav = qc.cedral_takeoff(clad)
    if not raw:
        return {"ok": False, "detail": "Nothing to clad — net area is zero (check the area and openings)."}
    try:
        tok = ds.shopify_products_token()
    except Exception:  # noqa: BLE001
        tok = None
    lines, sell, cost, n_priced = [], 0.0, 0.0, 0
    for l in raw:
        # Battens are a generic timber item AJW doesn't supply — don't brand-lock/price them to AJW.
        is_batten = "batten" in (l.get("search") or "").lower()
        m = None
        if not is_batten:
            try:
                m = ds.match_quote_variant(None, l["search"], token=tok, brand="Cedral")
            except Exception:  # noqa: BLE001
                m = None
        price = m.get("price") if m else None
        try:
            price = float(price) if price is not None else None
        except (TypeError, ValueError):
            price = None
        ajw_cost = None
        if m and m.get("sku"):
            try:
                ajw_cost = op._line_cost(m["sku"], "AJW", m.get("title"))
            except Exception:  # noqa: BLE001
                ajw_cost = None
        ajw_supplied = isinstance(ajw_cost, (int, float))
        qty = l["qty"]
        priced = price is not None and ajw_supplied
        lines.append({
            "description": l["description"], "qty": qty, "search": l["search"],
            "matched": ({"sku": m.get("sku"), "title": m.get("title"), "variant_id": m.get("variant_id"),
                         "vendor": m.get("vendor"), "available": m.get("available")} if m else None),
            "unit_sell": price, "line_sell": round(price * qty, 2) if price is not None else None,
            "unit_cost": round(ajw_cost, 2) if ajw_supplied else None,
            "line_cost": round(ajw_cost * qty, 2) if ajw_supplied else None,
            "ajw_supplied": ajw_supplied,
            "note": ("not supplied by AJW — source separately" if (is_batten or (m and not ajw_supplied))
                     else ("couldn't match a Cedral product — check wording" if not m else "")),
        })
        if priced:
            sell += price * qty
            cost += ajw_cost * qty
            n_priced += 1
    margin = (sell - cost) / sell if sell > 0 else None
    disc = qc.discount_floor(sell, margin) if margin is not None else None
    return {"ok": True, "product": clad["product"], "colour": body.colour,
            "lines": lines, "caveats": cav,
            "totals": {"sell": round(sell, 2), "cost": round(cost, 2), "margin": margin,
                       "margin_net": (round((margin - qc.SHOPIFY_FEE) * 100, 1) if margin is not None else None),
                       "n_priced": n_priced, "n_total": len(lines)},
            "discount": disc}


class HardieQuoteIn(BaseModel):
    system: str = "Lap"                 # "Lap" (HardiePlank) or "VL" (VL Plank / 'Click')
    colour: str = ""
    input_mode: str = "area"            # "area" | "hw" (height×width) | "boards"
    board_count: int | None = None
    gross_area_m2: float = 0.0
    openings_m2: float = 0.0
    wall_height_m: float | None = None
    total_width_m: float | None = None
    num_windows: int | None = None
    external_corners: int | None = None
    internal_corners: int = 0
    wants_trims: bool = True
    wants_battens: bool = False
    wants_screws: bool = True
    wants_epdm: bool = False
    wants_paint: bool = False


@app.post("/quotes/hardie", dependencies=[Depends(require_key)])
def quote_hardie(body: HardieQuoteIn):
    """James Hardie take-off → matched Shopify variants → priced quote. Hardie boards/trims/fixings
    are costed ONLY from UPB (our Hardie stockist — a supplier's price is never crossed). Lines that
    aren't a Hardie/UPB product are flagged, not cross-sourced. Returns priced lines, totals,
    caveats and the discount."""
    import quote_core as qc
    import order_processing as op
    sys_name = "Hardie VL Plank" if (body.system or "").lower() in ("vl", "click", "interlock") else "Hardie Plank"
    clad = {"product": sys_name, "colour": body.colour,
            "input_mode": body.input_mode, "board_count": body.board_count,
            "gross_area_m2": body.gross_area_m2, "openings_m2": body.openings_m2,
            "wall_height_m": body.wall_height_m, "total_width_m": body.total_width_m,
            "num_windows": body.num_windows, "external_corners": body.external_corners,
            "internal_corners": body.internal_corners, "wants_trims": body.wants_trims,
            "wants_battens": body.wants_battens, "wants_screws": body.wants_screws,
            "wants_epdm": body.wants_epdm, "wants_paint": body.wants_paint}
    raw, cav = qc.hardie_takeoff(clad)
    if not raw:
        return {"ok": False, "detail": "Nothing to clad — net area is zero (check the area and openings)."}
    try:
        tok = ds.shopify_products_token()
    except Exception:  # noqa: BLE001
        tok = None
    lines, sell, cost, n_priced = [], 0.0, 0.0, 0
    for l in raw:
        # Battens are a generic timber item UPB doesn't price as Hardie — don't brand-lock/cost them.
        is_batten = "batten" in (l.get("search") or "").lower()
        m = None
        if not is_batten:
            try:
                m = ds.match_quote_variant(None, l["search"], token=tok, brand="Hardie")
            except Exception:  # noqa: BLE001
                m = None
        price = m.get("price") if m else None
        try:
            price = float(price) if price is not None else None
        except (TypeError, ValueError):
            price = None
        upb_cost = None
        if m and m.get("sku"):
            try:
                upb_cost = op._line_cost(m["sku"], "UPB", m.get("title"))
            except Exception:  # noqa: BLE001
                upb_cost = None
        upb_supplied = isinstance(upb_cost, (int, float))
        qty = l["qty"]
        priced = price is not None and upb_supplied
        lines.append({
            "description": l["description"], "qty": qty, "search": l["search"],
            "matched": ({"sku": m.get("sku"), "title": m.get("title"), "variant_id": m.get("variant_id"),
                         "vendor": m.get("vendor"), "available": m.get("available")} if m else None),
            "unit_sell": price, "line_sell": round(price * qty, 2) if price is not None else None,
            "unit_cost": round(upb_cost, 2) if upb_supplied else None,
            "line_cost": round(upb_cost * qty, 2) if upb_supplied else None,
            "ajw_supplied": upb_supplied,   # (front-end flag name) — "has a confirmed supplier cost"
            "note": ("not priced from UPB — source separately" if (is_batten or (m and not upb_supplied))
                     else ("couldn't match a Hardie product — check wording" if not m else "")),
        })
        if priced:
            sell += price * qty
            cost += upb_cost * qty
            n_priced += 1
    margin = (sell - cost) / sell if sell > 0 else None
    disc = qc.discount_floor(sell, margin) if margin is not None else None
    return {"ok": True, "product": sys_name, "colour": body.colour,
            "lines": lines, "caveats": cav,
            "totals": {"sell": round(sell, 2), "cost": round(cost, 2), "margin": margin,
                       "margin_net": (round((margin - qc.SHOPIFY_FEE) * 100, 1) if margin is not None else None),
                       "n_priced": n_priced, "n_total": len(lines)},
            "discount": disc}


class MolanQuoteIn(BaseModel):
    width: float                        # front span (m)
    rake: float                         # slope / rafter length (m)
    sheet_width_mm: int = 1050
    sheet_type: str = "25mm Multiwall"  # a quote_core.POLY_SHEETS key
    colour: str = "Clear"
    system: str = "Self-Supported (16/35mm)"  # a quote_core.POLY_SYSTEMS key
    bar_colour: str = "White"
    include_acc: bool = True


@app.post("/quotes/molan", dependencies=[Depends(require_key)])
def quote_molan(body: MolanQuoteIn):
    """Molan polycarbonate roof take-off → matched Shopify variants → priced quote. Polycarbonate is
    brand-locked to Molan (sheets, bars, wallplate/eaves, tapes) — never cross-priced. Returns priced
    lines, totals, caveats and the discount."""
    import quote_core as qc
    import order_processing as op
    if body.sheet_type not in qc.POLY_SHEETS:
        return {"ok": False, "detail": f"Unknown sheet type '{body.sheet_type}'."}
    if body.system not in qc.POLY_SYSTEMS:
        return {"ok": False, "detail": f"Unknown bar system '{body.system}'."}
    inp = {"width": body.width, "rake": body.rake, "sheet_width_mm": body.sheet_width_mm,
           "sheet_type": body.sheet_type, "colour": body.colour, "system": body.system,
           "bar_colour": body.bar_colour, "include_acc": body.include_acc}
    raw, meta = qc.poly_takeoff(inp)
    if not raw:
        return {"ok": False, "detail": "Nothing to build — check the roof width and slope length."}
    cav = []
    if meta.get("note"):
        cav.append(meta["note"])
    cav.append(f"{meta['sheets']} sheet(s) across the {body.width:.1f} m span and {meta['bars']} "
               f"bar(s) at {meta['barlen']} m. Confirm the exact span/slope and we'll tighten it.")
    cav.append("Polycarbonate is quoted in Molan products only. Bar/tape quantities are estimates "
               "sized from the span — send the exact roof sizes to firm them up.")
    try:
        tok = ds.shopify_products_token()
    except Exception:  # noqa: BLE001
        tok = None
    lines, sell, cost, n_priced = [], 0.0, 0.0, 0
    for l in raw:
        m = None
        try:
            m = ds.match_quote_variant(None, l["search"], token=tok, brand="Molan")
        except Exception:  # noqa: BLE001
            m = None
        price = m.get("price") if m else None
        try:
            price = float(price) if price is not None else None
        except (TypeError, ValueError):
            price = None
        mo_cost = None
        if m and m.get("sku"):
            try:
                mo_cost = op._line_cost(m["sku"], "Molan", m.get("title"))
            except Exception:  # noqa: BLE001
                mo_cost = None
        mo_supplied = isinstance(mo_cost, (int, float))
        qty = l["qty"]
        priced = price is not None and mo_supplied
        lines.append({
            "description": l["item"], "qty": qty, "search": l["search"],
            "matched": ({"sku": m.get("sku"), "title": m.get("title"), "variant_id": m.get("variant_id"),
                         "vendor": m.get("vendor"), "available": m.get("available")} if m else None),
            "unit_sell": price, "line_sell": round(price * qty, 2) if price is not None else None,
            "unit_cost": round(mo_cost, 2) if mo_supplied else None,
            "line_cost": round(mo_cost * qty, 2) if mo_supplied else None,
            "ajw_supplied": mo_supplied,   # (front-end flag name) — "has a confirmed supplier cost"
            "note": ("no Molan cost on file — check the price list" if (m and not mo_supplied)
                     else ("couldn't match a Molan product — check wording" if not m else "")),
        })
        if priced:
            sell += price * qty
            cost += mo_cost * qty
            n_priced += 1
    margin = (sell - cost) / sell if sell > 0 else None
    disc = qc.discount_floor(sell, margin) if margin is not None else None
    return {"ok": True, "product": f"{body.sheet_type} {body.colour} polycarbonate roof",
            "colour": body.colour, "lines": lines, "caveats": cav,
            "totals": {"sell": round(sell, 2), "cost": round(cost, 2), "margin": margin,
                       "margin_net": (round((margin - qc.SHOPIFY_FEE) * 100, 1) if margin is not None else None),
                       "n_priced": n_priced, "n_total": len(lines)},
            "discount": disc}


class StormQuoteIn(BaseModel):
    width: float                        # roof span (m)
    slope: float                        # slope / rafter length (m)
    sheet_width_mm: int = 1050
    sheet_type: str = "25mm Multiwall"  # a quote_core.STORM_SHEETS key
    colour: str = "Clear"               # a quote_core.STORM_COLOURS key
    bar_colour: str = "White"
    include_acc: bool = True


@app.post("/quotes/storm", dependencies=[Depends(require_key)])
def quote_storm(body: StormQuoteIn):
    """Storm self-support polycarbonate roof take-off → matched Storm Shopify variants → priced quote.
    Costed from Storm (its costs are on Shopify cost-per-item). Returns priced lines, totals, caveats
    and the discount."""
    import quote_core as qc
    import order_processing as op
    if body.sheet_type not in qc.STORM_SHEETS:
        return {"ok": False, "detail": f"Unknown sheet type '{body.sheet_type}'."}
    if body.colour not in qc.STORM_COLOURS:
        return {"ok": False, "detail": f"Unknown colour '{body.colour}'."}
    raw, cav = qc.storm_roof_takeoff({"width": body.width, "slope": body.slope,
        "sheet_width_mm": body.sheet_width_mm, "sheet_type": body.sheet_type,
        "colour": body.colour, "bar_colour": body.bar_colour, "include_acc": body.include_acc})
    if not raw:
        return {"ok": False, "detail": "Nothing to build — check the roof span and slope length."}
    try:
        tok = ds.shopify_products_token()
    except Exception:  # noqa: BLE001
        tok = None
    lines, sell, cost, n_priced = [], 0.0, 0.0, 0
    for l in raw:
        m = None
        try:
            m = ds.match_quote_variant(l.get("code"), l["search"], token=tok, brand="Storm")
        except Exception:  # noqa: BLE001
            m = None
        price = m.get("price") if m else None
        try:
            price = float(price) if price is not None else None
        except (TypeError, ValueError):
            price = None
        st_cost = None
        if m and m.get("sku"):
            try:
                st_cost = op._line_cost(m["sku"], "Storm", m.get("title"))
            except Exception:  # noqa: BLE001
                st_cost = None
        st_supplied = isinstance(st_cost, (int, float))
        qty = l["qty"]
        priced = price is not None and st_supplied
        lines.append({
            "description": l["description"], "qty": qty, "search": l["search"],
            "matched": ({"sku": m.get("sku"), "title": m.get("title"), "variant_id": m.get("variant_id"),
                         "vendor": m.get("vendor"), "available": m.get("available")} if m else None),
            "unit_sell": price, "line_sell": round(price * qty, 2) if price is not None else None,
            "unit_cost": round(st_cost, 2) if st_supplied else None,
            "line_cost": round(st_cost * qty, 2) if st_supplied else None,
            "ajw_supplied": st_supplied,
            "note": ("no Storm cost on file — check the price list" if (m and not st_supplied)
                     else ("couldn't match a Storm product — check wording" if not m else "")),
        })
        if priced:
            sell += price * qty
            cost += st_cost * qty
            n_priced += 1
    margin = (sell - cost) / sell if sell > 0 else None
    disc = qc.discount_floor(sell, margin) if margin is not None else None
    return {"ok": True, "product": f"Storm {body.sheet_type} {body.colour} self-support roof",
            "colour": body.colour, "lines": lines, "caveats": cav,
            "totals": {"sell": round(sell, 2), "cost": round(cost, 2), "margin": margin,
                       "margin_net": (round((margin - qc.SHOPIFY_FEE) * 100, 1) if margin is not None else None),
                       "n_priced": n_priced, "n_total": len(lines)},
            "discount": disc}


@app.get("/quotes/search", dependencies=[Depends(require_key)])
def quote_search(q: str, limit: int = 12):
    """Search Shopify variants by text — for manually adding an extra product line to a quote.
    Returns [{variant_id, title, sku, price, available, vendor}]."""
    q = (q or "").strip()
    if len(q) < 2:
        return {"results": []}
    try:
        cands = ds._variant_search_flex(q, ds.shopify_products_token(), first=min(limit, 25))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Shopify search failed: {e}")
    out = [{"variant_id": c.get("variant_id"), "title": c.get("title"), "sku": c.get("sku"),
            "price": c.get("price"), "available": c.get("available"), "vendor": c.get("vendor")}
           for c in (cands or [])][:limit]
    return {"results": out}


class EzglazeQuoteIn(BaseModel):
    width: float                        # roof width (m)
    slope: float                        # slope length, eaves→ridge (m)
    cover: float = 1.0                  # sheet cover width (m)
    colour: str = "Clear"               # an EZGLAZE_COLOURS key


@app.post("/quotes/ezglaze", dependencies=[Depends(require_key)])
def quote_ezglaze(body: EzglazeQuoteIn):
    """Molan EZ Glaze corrugated roof take-off → matched Shopify variants → priced quote. Brand-locked
    to Molan. Sheets are SKU-exact (matched to the nearest EZ Glaze length); accessory quantities are
    estimates. Returns priced lines, totals, caveats and the discount."""
    import quote_core as qc
    import order_processing as op
    if body.colour not in qc.EZGLAZE_COLOURS:
        return {"ok": False, "detail": f"Unknown EZ Glaze colour '{body.colour}'."}
    raw, meta = qc.ezglaze_takeoff({"width": body.width, "slope": body.slope,
                                    "cover": body.cover, "colour": body.colour})
    if not raw:
        return {"ok": False, "detail": "Nothing to build — check the roof width and slope length."}
    cav = [f"{meta['sheets']} sheet(s) across the {body.width:.1f} m width, each {meta['length']:g} m "
           "long (nearest EZ Glaze length). Confirm the exact sizes and we'll tighten it.",
           "EZ Glaze is quoted in Molan products only. Foam/screw/connector quantities are estimates "
           "sized from the roof — confirm against the job."]
    try:
        tok = ds.shopify_products_token()
    except Exception:  # noqa: BLE001
        tok = None
    lines, sell, cost, n_priced = [], 0.0, 0.0, 0
    for l in raw:
        code = (l.get("skus") or [None])[0]
        m = None
        try:
            m = ds.match_quote_variant(code, l["search"], token=tok, brand="Molan")
        except Exception:  # noqa: BLE001
            m = None
        price = m.get("price") if m else None
        try:
            price = float(price) if price is not None else None
        except (TypeError, ValueError):
            price = None
        mo_cost = None
        if m and m.get("sku"):
            try:
                mo_cost = op._line_cost(m["sku"], "Molan", m.get("title"))
            except Exception:  # noqa: BLE001
                mo_cost = None
        mo_supplied = isinstance(mo_cost, (int, float))
        qty = l["qty"]
        priced = price is not None and mo_supplied
        lines.append({
            "description": l["item"], "qty": qty, "search": l["search"],
            "matched": ({"sku": m.get("sku"), "title": m.get("title"), "variant_id": m.get("variant_id"),
                         "vendor": m.get("vendor"), "available": m.get("available")} if m else None),
            "unit_sell": price, "line_sell": round(price * qty, 2) if price is not None else None,
            "unit_cost": round(mo_cost, 2) if mo_supplied else None,
            "line_cost": round(mo_cost * qty, 2) if mo_supplied else None,
            "ajw_supplied": mo_supplied,
            "note": ("no Molan cost on file — check the price list" if (m and not mo_supplied)
                     else ("couldn't match an EZ Glaze product — check wording" if not m else "")),
        })
        if priced:
            sell += price * qty
            cost += mo_cost * qty
            n_priced += 1
    margin = (sell - cost) / sell if sell > 0 else None
    disc = qc.discount_floor(sell, margin) if margin is not None else None
    cname = qc.EZGLAZE_COLOURS[body.colour][0]
    return {"ok": True, "product": f"{cname} corrugated roof", "colour": body.colour,
            "lines": lines, "caveats": cav,
            "totals": {"sell": round(sell, 2), "cost": round(cost, 2), "margin": margin,
                       "margin_net": (round((margin - qc.SHOPIFY_FEE) * 100, 1) if margin is not None else None),
                       "n_priced": n_priced, "n_total": len(lines)},
            "discount": disc}


class QuoteDraftItem(BaseModel):
    variant_id: str
    qty: int = 1


class QuoteDraftIn(BaseModel):
    items: list[QuoteDraftItem]
    customer_email: str | None = None
    customer_name: str | None = None
    postcode: str | None = None
    note: str | None = None


@app.post("/quotes/draft", dependencies=[Depends(require_key)])
def quote_draft(body: QuoteDraftIn):
    """Create a Shopify DRAFT order from the matched quote lines (human-gated: the user clicks Build
    draft). Shopify prices it and ADDS 20% VAT (store is ex-VAT). Returns the draft name + invoice URL
    so it can be opened/finished in Shopify. Not an order and takes no payment."""
    line_items = [{"variantId": it.variant_id, "quantity": int(it.qty)}
                  for it in body.items if it.variant_id and int(it.qty) > 0]
    if not line_items:
        return {"ok": False, "detail": "No matched lines to put on a draft order."}
    try:
        d = ds.create_draft_order(
            line_items,
            email=(body.customer_email or None),
            name=(body.customer_name or None),
            postcode=(body.postcode or None),
            note=(body.note or "TradeHub quote"))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't create the draft order: {e}")
    return {"ok": True, "name": d.get("name"), "invoice_url": d.get("invoiceUrl"),
            "admin_url": d.get("admin_url"), "total": d.get("total"), "tax": d.get("tax"),
            "id": d.get("id")}


# ----------------------------------------------------------------------------- Shopify Housekeeping
# Tidy the Shopify Unfulfilled / Open tabs on demand: silently fulfil orders that are done being
# worked (notifyCustomer ALWAYS false) and archive (orderClose) orders that need no more work. Always
# PREVIEW-FIRST: /housekeeping/preview only reads + classifies; /housekeeping/run acts ONLY on the
# exact order ids the preview returned and the UI approved. Never auto-scheduled.

@app.get("/housekeeping/scopes", dependencies=[Depends(require_key)])
def housekeeping_scopes():
    """Which Shopify Admin API scopes the app has vs the ones Housekeeping needs (read_all_orders,
    write_orders, fulfilment write scopes). Lets the UI warn before anything is attempted."""
    import shopify_housekeeping as hk
    try:
        return hk.check_scopes()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't check Shopify scopes: {e}")


@app.get("/housekeeping/preview", dependencies=[Depends(require_key)])
def housekeeping_preview(cap: int = 2000):
    """READ-ONLY. Scan open & unfulfilled/partial Shopify orders and classify each into fulfil /
    archive / leave (per Monday group) / too-new / needs-review. Returns counts, samples and the
    order ids per action so the UI can show the plan and send back an approved set. Writes nothing."""
    import shopify_housekeeping as hk
    try:
        return hk.build_preview(cap=cap)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't build the housekeeping preview: {e}")


class HousekeepingRunIn(BaseModel):
    fulfil_ids: list[str] = []
    archive_ids: list[str] = []


@app.post("/housekeeping/run", dependencies=[Depends(require_key)])
def housekeeping_run(body: HousekeepingRunIn):
    """Act on the EXACT order ids the preview returned and the user approved. Fulfils (notifyCustomer
    false) then archives (orderClose). Returns a results log with any per-order failures. Only the ids
    passed are touched — orders that arrived since the preview are never acted on."""
    import shopify_housekeeping as hk
    if not body.fulfil_ids and not body.archive_ids:
        return {"ok": True, "fulfilled": 0, "archived": 0, "failed": 0, "items": [],
                "detail": "Nothing approved to run."}
    try:
        log = hk.run(fulfil_ids=body.fulfil_ids, archive_ids=body.archive_ids)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Housekeeping run failed: {e}")
    try:
        import supabase_db
        if supabase_db.configured():
            supabase_db.audit("housekeeping", "run",
                              f"fulfilled {log.get('fulfilled')}, archived {log.get('archived')}, "
                              f"failed {log.get('failed')}", "")
    except Exception:  # noqa: BLE001
        pass
    return log


# ---- National Skirting / Stream (go2stream) tracking sweep -------------------------------------
# Stream emails a live tracking link to hello@/orders@ for each National Skirting dropship order. We
# fulfil the Shopify order with courier "Other" + that link (notifying the customer), post the link to
# the Monday order, and set the Customer ETA once the link/email shows a delivery date. See
# stream_tracking.py for the parsing + plan logic. Fulfilment is idempotent (never re-fulfils / re-
# emails) and LIVE writes are OFF unless STREAM_LIVE is explicitly on — the dry-run always works.
_STREAM_MAILBOXES = ["hello@tradesuperstoreonline.co.uk", "orders@tradesuperstoreonline.co.uk"]
_STREAM_SEEN_KEY = "stream_seen"


def _stream_live_enabled():
    """LIVE fulfil/notify/writes are OFF by default (this emails customers) — set env STREAM_LIVE to
    1/on/true/yes to enable. The dry-run preview works either way."""
    return str(os.environ.get("STREAM_LIVE", "")).strip().lower() in {"1", "on", "true", "yes"}


def _stream_messages(limit=60, since_days=10):
    """National Skirting Stream emails across hello@ + orders@ inbox, parsed. Newest first."""
    import stream_tracking as st
    out = []
    for mbx in _STREAM_MAILBOXES:
        try:
            msgs = ds.list_folder_messages_full(mbx, "inbox", limit=limit, since_days=since_days)
        except Exception:  # noqa: BLE001
            msgs = []
        for m in msgs:
            if not st.is_national_skirting_stream(m.get("from"), m.get("subject")):
                continue
            p = st.parse_stream_email(m.get("subject"), m.get("body"))
            if not p.get("job_no"):
                continue
            out.append({"msg_id": m.get("id"), "internet_id": m.get("internet_id"), "mailbox": mbx,
                        "subject": m.get("subject"), "received": m.get("received"), "parsed": p})
    out.sort(key=lambda r: r.get("received") or "", reverse=True)
    return out


def _stream_monday_lookup(job_no):
    """Find OUR order on the Monday Orders board by Job no. (National Skirting's order number)."""
    import stream_tracking as st
    q = ('query($b:ID!,$vals:[String]!){items_page_by_column_values(board_id:$b,limit:5,'
         'columns:[{column_id:"' + st.JOB_NO_COL + '",column_values:$vals}]){items{id name '
         'column_values(ids:["' + st.ORDER_NO_COL + '","' + st.ORDER_ID_COL + '","' + st.CUSTOMER_COL
         + '","' + st.SUPPLIER_COL + '","' + st.CUSTOMER_ETA_COL + '"]){id text}}}}')
    try:
        data = ds._monday_gql(q, {"b": str(st.ORDERS_BOARD_ID), "vals": [str(job_no)]})
    except Exception:  # noqa: BLE001
        return None
    items = ((data.get("items_page_by_column_values") or {}).get("items")) or []
    if not items:
        return None
    it = items[0]
    cv = {c["id"]: (c.get("text") or "") for c in (it.get("column_values") or [])}
    return {"item_id": it.get("id"), "order_no": cv.get(st.ORDER_NO_COL) or it.get("name"),
            "shopify_id": cv.get(st.ORDER_ID_COL), "customer": cv.get(st.CUSTOMER_COL),
            "supplier": cv.get(st.SUPPLIER_COL), "customer_eta": cv.get(st.CUSTOMER_ETA_COL)}


def _stream_plans(msgs):
    """One plan per ORDER (job_no), using the message that carries a delivery date if any, else the
    newest. Looks up Monday + Shopify fulfilment status. Pure preview — no writes."""
    import stream_tracking as st
    by_job = {}
    for m in msgs:
        job = m["parsed"]["job_no"]
        cur = by_job.get(job)
        # prefer a message that already carries a date (so the ETA can be set), else keep the newest
        if cur is None or (m["parsed"].get("body_date") and not cur["parsed"].get("body_date")):
            by_job[job] = m
    plans = []
    for job, m in by_job.items():
        order = _stream_monday_lookup(job)
        already = False
        if order and order.get("shopify_id"):
            already = (ds.order_fulfillment_status(order["shopify_id"]) or "").upper() == "FULFILLED"
        plan = st.build_plan(m["parsed"], order, already)
        plan["mailbox"] = m["mailbox"]
        plan["msg_id"] = m["msg_id"]
        plan["internet_id"] = m["internet_id"]
        plan["subject"] = m["subject"]
        plan["received"] = m["received"]
        plan["emails_for_order"] = sum(1 for x in msgs if x["parsed"]["job_no"] == job)
        plans.append(plan)
    plans.sort(key=lambda p: p.get("received") or "", reverse=True)
    return plans


@app.get("/stream/dry-run", dependencies=[Depends(require_key)])
def stream_dry_run(limit: int = 60, since_days: int = 10):
    """Preview the National Skirting / Stream sweep — for each order, what we WOULD do (fulfil +
    tracking link, Monday update, Customer ETA if a date is available). No writes."""
    try:
        plans = _stream_plans(_stream_messages(limit=limit, since_days=since_days))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Couldn't build the Stream preview: {e}")
    return {"ok": True, "live_enabled": _stream_live_enabled(), "count": len(plans),
            "n_fulfil": sum(1 for p in plans if p["do"]["fulfil"]),
            "n_eta": sum(1 for p in plans if p["do"]["set_eta"]),
            "n_no_match": sum(1 for p in plans if p["status"] == "no_match"), "plans": plans}


class StreamRunIn(BaseModel):
    job_nos: list[str] = []          # restrict to these job numbers; empty = all previewed


@app.post("/stream/run", dependencies=[Depends(require_key)])
def stream_run(body: StreamRunIn):
    """Process the Stream sweep LIVE — fulfil (courier Other + tracking link, notify customer), post the
    link to Monday, set Customer ETA when a date is known. Idempotent (never re-fulfils / re-emails).
    Blocked unless STREAM_LIVE is on. Pass job_nos to act on a subset the user approved."""
    import stream_tracking as st
    if not _stream_live_enabled():
        return {"ok": False, "detail": "Live Stream processing is OFF (set STREAM_LIVE=1 to enable). "
                                       "Use the dry-run to preview.", "live_enabled": False}
    want = {str(j).strip() for j in (body.job_nos or [])}
    plans = _stream_plans(_stream_messages())
    try:
        import supabase_db
        seen = (supabase_db.config_get(_STREAM_SEEN_KEY) or {}) if supabase_db.configured() else {}
    except Exception:  # noqa: BLE001
        supabase_db, seen = None, {}
    results = []
    for p in plans:
        job = p.get("job_no")
        if want and job not in want:
            continue
        if p["status"] in ("skip", "no_match") or not p.get("shopify_id"):
            results.append({"job_no": job, "order_no": p.get("order_no"), "status": p["status"],
                            "steps": [p.get("note") or "skipped"]})
            continue
        steps, ok = [], True
        if p["do"]["fulfil"]:
            r = ds.fulfill_with_tracking(p["shopify_id"], p["tracking_url"], company="Other", notify=True)
            if r.get("ok"):
                steps.append(f"fulfilled {r.get('fulfilled', 0)} line(s) + tracking, customer notified"
                             if r.get("fulfilled") else "already fulfilled (no re-notify)")
            else:
                ok = False
                steps.append("fulfil failed: " + (r.get("note") or "?"))
        if p["do"]["update"] and p.get("item_id"):
            try:
                ds.monday_post_update(p["item_id"], f"Stream tracking link: {p['tracking_url']}")
                steps.append("posted tracking link to Monday")
            except Exception as e:  # noqa: BLE001
                steps.append("Monday update failed: " + str(e)[:60])
        if p["do"]["set_eta"] and p.get("item_id"):
            try:
                q = ("mutation($b:ID!,$i:ID!,$c:String!,$v:String!){change_simple_column_value("
                     "board_id:$b,item_id:$i,column_id:$c,value:$v){id}}")
                ds._monday_gql(q, {"b": str(st.ORDERS_BOARD_ID), "i": str(p["item_id"]),
                                   "c": st.CUSTOMER_ETA_COL, "v": p["do"]["set_eta"]})
                steps.append(f"set Customer ETA {p['do']['set_eta']}")
            except Exception as e:  # noqa: BLE001
                steps.append("ETA set failed: " + str(e)[:60])
        if p.get("internet_id"):
            seen[p["internet_id"]] = _dt.datetime.now(_dt.timezone.utc).isoformat()
        results.append({"job_no": job, "order_no": p.get("order_no"), "customer": p.get("customer"),
                        "status": "ok" if ok else "error", "steps": steps})
    try:
        if supabase_db and supabase_db.configured():
            supabase_db.config_set(_STREAM_SEEN_KEY, seen)
            supabase_db.audit("stream", "run",
                              f"{sum(1 for r in results if r['status'] == 'ok')} ok / {len(results)}", "")
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "processed": len(results), "results": results}
