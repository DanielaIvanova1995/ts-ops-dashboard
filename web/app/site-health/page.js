"use client";

import { useCallback, useEffect, useState } from "react";

const API = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";
const KEY_STORE = "th_access_key";

const CHECK_LABEL = {
  no_featured_image: "Missing main image",
  few_images: "Too few images",
  missing_alt: "Images missing alt text",
  short_description: "Thin / missing description",
  missing_seo_title: "SEO title not optimised",
  missing_seo_desc: "Missing SEO description",
  no_collection: "Not in any collection",
  zero_price: "£0 / missing price",
  sell_below_cost: "Selling below cost",
  low_margin: "Low margin",
  order_below_cost: "Order sold below cost",
  order_low_margin: "Order below target margin",
  homepage_unreachable: "Homepage not loading",
  homepage_thin: "Homepage looks empty",
  homepage_content: "Homepage may be out of date",
  low_performance: "Slow page (low score)",
  slow_lcp: "Slow to load (LCP)",
  high_cls: "Layout shifts (CLS)",
};
const SEV = { high: "#b22828", medium: "#c97e2a", low: "#5a6068" };

export default function SiteHealth() {
  const [accessKey, setAccessKey] = useState(null);
  const [needKey, setNeedKey] = useState(false);
  const [keyInput, setKeyInput] = useState("");

  const [cfg, setCfg] = useState(null);
  const [view, setView] = useState("product");   // "product" | "order"
  const [tasks, setTasks] = useState([]);
  const [summary, setSummary] = useState(null);
  const [statusFilter, setStatusFilter] = useState("open");
  const [fixableFilter, setFixableFilter] = useState("");
  const [groupBy, setGroupBy] = useState("problem");   // "problem" | "product"
  const [scan, setScan] = useState(null);
  const [loading, setLoading] = useState(false);
  const [notice, setNotice] = useState(null);
  const [digest, setDigest] = useState(null);
  const [drafts, setDrafts] = useState({});
  const [drafting, setDrafting] = useState(null);
  const [applying, setApplying] = useState(null);
  const [applied, setApplied] = useState({});     // key -> true | {error}
  const [selected, setSelected] = useState({});   // key -> true (ticked tasks for batch draft/apply)
  const [batchApplying, setBatchApplying] = useState(false);
  const [batchDrafting, setBatchDrafting] = useState(false);
  const [log, setLog] = useState(null);            // null = not loaded, [] = loaded
  const [logOpen, setLogOpen] = useState(false);
  const [undoing, setUndoing] = useState(null);    // log row id being undone
  const [undone, setUndone] = useState({});        // log row id -> true

  useEffect(() => {
    let k = null;
    try { k = localStorage.getItem(KEY_STORE); } catch {}
    if (k) setAccessKey(k); else setNeedKey(true);
  }, []);

  const jsonFetch = useCallback(async (path, opts = {}) => {
    const res = await fetch(`${API}${path}`, {
      ...opts, cache: "no-store",
      headers: { "Content-Type": "application/json", "X-TradeHub-Key": accessKey || "", ...(opts.headers || {}) },
    });
    if (res.status === 401) { try { localStorage.removeItem(KEY_STORE); } catch {} setAccessKey(null); setNeedKey(true); throw new Error("unauthorised"); }
    return res;
  }, [accessKey]);

  const loadTasks = useCallback(async () => {
    if (!accessKey) return;
    setLoading(true);
    try {
      const qs = new URLSearchParams({ kind: view, status: statusFilter || "" });
      if (fixableFilter) qs.set("fixable", fixableFilter);
      const res = await jsonFetch(`/site/tasks?${qs.toString()}`);
      const d = await res.json();
      setTasks(d.tasks || []); setSummary(d.summary || null);
    } catch (e) { /* 401 handled in jsonFetch */ } finally { setLoading(false); }
  }, [accessKey, view, statusFilter, fixableFilter, jsonFetch]);

  useEffect(() => {
    if (!accessKey) return;
    loadTasks();
    loadDigest();
    jsonFetch("/site/config").then((r) => r.json()).then((d) => setCfg(d.config)).catch(() => {});
  }, [accessKey, loadTasks, loadDigest, jsonFetch]);

  function submitKey(e) {
    e.preventDefault();
    const k = keyInput.trim(); if (!k) return;
    try { localStorage.setItem(KEY_STORE, k); } catch {}
    setAccessKey(k); setNeedKey(false);
  }

  const loadDigest = useCallback(async () => {
    try { const r = await jsonFetch("/site/digest"); setDigest(await r.json()); } catch (e) { /* ignore */ }
  }, [jsonFetch]);

  async function runScan(limit) {
    const paths = {
      product: ["/site/scan", "/site/scan-status"],
      order: ["/site/orders/scan", "/site/orders/scan-status"],
      homepage: ["/site/homepage/scan", "/site/homepage/scan-status"],
      speed: ["/site/speed/scan", "/site/speed/scan-status"],
    };
    const [scanPath, statusPath] = paths[view] || paths.product;
    const canLimit = view === "product" || view === "order";
    try {
      const res = await jsonFetch(`${scanPath}${limit && canLimit ? `?limit=${limit}` : ""}`, { method: "POST" });
      await res.json();
      setScan({ pending: true, flagged: 0, opened: 0, closed: 0 });
      const t = setInterval(async () => {
        try {
          const r = await jsonFetch(statusPath);
          const d = await r.json();
          setScan(d);
          if (!d.pending) { clearInterval(t); loadTasks(); loadDigest(); }
        } catch (e) { clearInterval(t); }
      }, 2000);
    } catch (e) { setNotice({ kind: "warn", text: "Couldn't start the scan." }); }
  }

  async function setTaskStatus(key, status) {
    try {
      await jsonFetch("/site/tasks/status", { method: "POST", body: JSON.stringify({ key, status }) });
      setTasks((ts) => ts.filter((t) => t.key !== key));
    } catch (e) { /* handled */ }
  }

  async function saveCfg(patch) {
    try {
      const res = await jsonFetch("/site/config", { method: "POST", body: JSON.stringify(patch) });
      const d = await res.json(); setCfg(d.config);
      setNotice({ kind: "ok", text: "Saved." }); setTimeout(() => setNotice(null), 1500);
    } catch (e) { setNotice({ kind: "warn", text: "Couldn't save settings." }); }
  }

  async function prepareFix(key) {
    setDrafting(key);
    try {
      const res = await jsonFetch("/site/fix/prepare", { method: "POST", body: JSON.stringify({ keys: [key] }) });
      const d = await res.json();
      setDrafts((m) => ({ ...m, ...(d.drafts || {}) }));
    } catch (e) { setNotice({ kind: "warn", text: "Couldn't draft the fix." }); }
    finally { setDrafting(null); }
  }

  async function applyFix(key) {
    const draft = drafts[key];
    if (!draft || draft.error) return;
    setApplying(key);
    try {
      const res = await jsonFetch("/site/fix/apply", { method: "POST", body: JSON.stringify({ items: [{ key, draft }] }) });
      const d = await res.json();
      const r = (d.results || {})[key] || {};
      if (r.ok) {
        setApplied((m) => ({ ...m, [key]: true }));
        setNotice({ kind: "ok", text: "Applied to the live store." });
        setTimeout(() => setNotice(null), 1800);
        if (logOpen) loadLog();
      } else {
        setApplied((m) => ({ ...m, [key]: { error: r.error || "failed" } }));
      }
    } catch (e) { setNotice({ kind: "warn", text: "Couldn't apply the fix." }); }
    finally { setApplying(null); }
  }

  function toggleSelect(key) {
    setSelected((m) => { const n = { ...m }; if (n[key]) delete n[key]; else n[key] = true; return n; });
  }

  function fixableOpenKeys() {
    return tasks.filter((t) => t.status === "open" && t.fixable === "claude").map((t) => t.key);
  }

  function toggleSelectKeys(keys) {
    setSelected((m) => {
      const allOn = keys.length > 0 && keys.every((k) => m[k]);
      const n = { ...m };
      if (allOn) keys.forEach((k) => { delete n[k]; });
      else keys.forEach((k) => { n[k] = true; });
      return n;
    });
  }

  async function draftSelected() {
    const keys = fixableOpenKeys().filter((k) => selected[k] && (!drafts[k] || drafts[k].error));
    if (keys.length === 0) return;
    setBatchDrafting(true);
    try {
      const res = await jsonFetch("/site/fix/prepare", { method: "POST", body: JSON.stringify({ keys }) });
      const d = await res.json();
      setDrafts((m) => ({ ...m, ...(d.drafts || {}) }));
    } catch (e) { setNotice({ kind: "warn", text: "Couldn't draft the selected fixes." }); }
    finally { setBatchDrafting(false); }
  }

  async function applySelected() {
    const keys = Object.keys(selected).filter((k) => drafts[k] && !drafts[k].error && applied[k] !== true);
    if (keys.length === 0) return;
    setBatchApplying(true);
    try {
      const items = keys.map((k) => ({ key: k, draft: drafts[k] }));
      const res = await jsonFetch("/site/fix/apply", { method: "POST", body: JSON.stringify({ items }) });
      const d = await res.json();
      const results = d.results || {};
      let ok = 0, fail = 0;
      const upd = {};
      for (const k of keys) {
        const r = results[k] || {};
        if (r.ok) { upd[k] = true; ok++; } else { upd[k] = { error: r.error || "failed" }; fail++; }
      }
      setApplied((m) => ({ ...m, ...upd }));
      setSelected({});
      setNotice({ kind: fail ? "warn" : "ok", text: `Applied ${ok} change${ok === 1 ? "" : "s"}${fail ? `, ${fail} failed` : ""}.` });
      setTimeout(() => setNotice(null), 2500);
      if (logOpen) loadLog();
    } catch (e) { setNotice({ kind: "warn", text: "Couldn't apply the selected fixes." }); }
    finally { setBatchApplying(false); }
  }

  async function undoFix(rowId, ref, before, appliedTypes) {
    setUndoing(rowId);
    try {
      const res = await jsonFetch("/site/fix/undo", { method: "POST", body: JSON.stringify({ ref: String(ref), before: before || {}, applied: appliedTypes || [] }) });
      const d = await res.json();
      const r = (d.result) || {};
      if (r.ok) {
        setUndone((m) => ({ ...m, [rowId]: true }));
        setNotice({ kind: "ok", text: "Reverted on the live store." });
        setTimeout(() => setNotice(null), 1800);
        loadLog(); loadTasks();
      } else {
        setNotice({ kind: "warn", text: `Couldn't undo: ${r.error || "failed"}` });
      }
    } catch (e) { setNotice({ kind: "warn", text: "Couldn't undo." }); }
    finally { setUndoing(null); }
  }

  const loadLog = useCallback(async () => {
    try {
      const res = await jsonFetch("/site/fix/log?limit=200");
      const d = await res.json();
      setLog(d.log || []);
    } catch (e) { setLog([]); }
  }, [jsonFetch]);

  function toggleLog() {
    const open = !logOpen; setLogOpen(open);
    if (open && log === null) loadLog();
  }

  function parseLogDetail(row) {
    try { return typeof row.detail === "string" ? JSON.parse(row.detail) : (row.detail || {}); }
    catch { return {}; }
  }

  if (needKey) {
    return (
      <div className="wrap">
        <div className="login">
          <img src="/tradehub-logo.png" alt="TradeHub" className="login-logo" />
          <div className="wordmark">Trade<b>Hub</b><span className="sec">Site Health</span></div>
          <p className="sub">Enter the shared access code to continue.</p>
          <form onSubmit={submitKey} className="loginform">
            <input className="input" type="password" value={keyInput} autoFocus onChange={(e) => setKeyInput(e.target.value)} placeholder="Access code" />
            <button className="btn primary" type="submit">Enter</button>
          </form>
        </div>
      </div>
    );
  }

  const fixableKeys = tasks.filter((t) => t.status === "open" && t.fixable === "claude").map((t) => t.key);
  const selKeys = Object.keys(selected).filter((k) => fixableKeys.includes(k));
  const selCount = selKeys.length;
  const toDraftCount = selKeys.filter((k) => !drafts[k] || drafts[k].error).length;
  const toApplyCount = selKeys.filter((k) => drafts[k] && !drafts[k].error && applied[k] !== true).length;

  // group tasks by problem (check_type) or by product (entity_id)
  const byProblem = groupBy === "problem";
  const groups = {};
  for (const t of tasks) { const g = byProblem ? t.check_type : t.entity_id; (groups[g] = groups[g] || []).push(t); }
  const order = Object.keys(groups).sort((a, b) => groups[b].length - groups[a].length);

  return (
    <div className="wrap">
      <div style={{ display: "flex", alignItems: "center", gap: 12, marginBottom: 6 }}>
        <h1 style={{ margin: 0 }}>Site Health</h1>
        <div style={{ display: "flex", gap: 6 }}>
          {[["product", "Products"], ["order", "Orders"], ["homepage", "Homepage"], ["speed", "Speed"]].map(([v, lbl]) => (
            <button key={v} className={`btn ${view === v ? "primary" : "ghost"}`} style={{ padding: "4px 12px" }}
              onClick={() => { if (view !== v) { setView(v); setScan(null); setSelected({}); } }}>{lbl}</button>
          ))}
        </div>
        {cfg && (
          <span className="pill" style={{ marginLeft: "auto", background: cfg.enabled ? "#e7f6ec" : "#f1f1f3", color: cfg.enabled ? "#245c34" : "#5a6068", padding: "3px 10px", borderRadius: 999, fontSize: 12, fontWeight: 700 }}>
            {cfg.enabled ? "LIVE" : "OFF — dormant"}
          </span>
        )}
      </div>
      <p className="sub" style={{ marginTop: 0 }}>
        {view === "order"
          ? "Checks recent paid orders for sales below cost or under target margin — after discounts. Review only; nothing changes the store."
          : view === "homepage"
          ? "Checks the live homepage loads, has content, and isn't showing anything out of date or out of season. Review only."
          : view === "speed"
          ? "Measures Core Web Vitals (Google PageSpeed) on your key pages and flags slow loads or layout shift. Review only."
          : "Checks your products for problems and lists them as tasks. Nothing changes the live site — it only reports."}
      </p>

      {/* Daily digest — whole-site health at a glance */}
      {digest && (
        <div className="card" style={{ padding: "8px 14px", marginBottom: 12, display: "flex", flexWrap: "wrap", alignItems: "center", gap: 14 }}>
          <b style={{ fontSize: 13 }}>Site at a glance</b>
          {["product", "order", "homepage", "speed"].map((k) => {
            const s = (digest.sections || {})[k] || {};
            const active = view === k;
            return (
              <button key={k} onClick={() => { if (!active) { setView(k); setScan(null); setSelected({}); } }}
                className="sub" style={{ background: "none", border: "none", cursor: "pointer", padding: 0, fontWeight: active ? 700 : 400, color: active ? "#1f2430" : "#5a6068" }}>
                {s.label}: <b>{s.open || 0}</b>{s.high ? <span style={{ color: SEV.high }}> ({s.high} high)</span> : null}
              </button>
            );
          })}
          <span style={{ flex: 1 }} />
          <button className="btn ghost" onClick={loadDigest} title="Refresh the at-a-glance counts">↻</button>
        </div>
      )}

      {notice && <div className={`route-msg ${notice.kind === "ok" ? "ok" : "warn"}`} style={{ marginBottom: 10 }}>{notice.text}</div>}

      {/* Controls */}
      <div className="card" style={{ padding: 14, marginBottom: 14 }}>
        <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 10 }}>
          <button className="btn primary" disabled={scan && scan.pending} onClick={() => runScan()}>
            {scan && scan.pending ? "Scanning…" : view === "homepage" ? "Check homepage" : view === "speed" ? "Check speed" : "Run a scan"}
          </button>
          {(view === "product" || view === "order") && (
            <button className="btn ghost" disabled={scan && scan.pending} onClick={() => runScan(100)} title={`Quick scan of the most recent 100 ${view === "order" ? "orders" : "products"}`}>Quick scan (100)</button>
          )}
          {view === "speed" && <span className="sub">Measures the homepage + all-products page (~30s each).</span>}
          {scan && (
            <span className="sub">
              {scan.pending ? `Checking ${view === "order" ? "orders" : view === "homepage" ? "the homepage" : view === "speed" ? "page speed" : "products"}… ` : scan.ok === false ? `Scan error: ${scan.error || ""}` : "Last scan: "}
              {typeof scan.flagged === "number" && <> {scan.flagged} {view === "order" ? "order(s)" : view === "product" ? "product(s)" : "page(s)"} with issues · {scan.opened || 0} task(s) {scan.closed ? `· ${scan.closed} auto-closed` : ""}</>}
            </span>
          )}
          <span style={{ flex: 1 }} />
          <select className="filter" value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)} title="Task status">
            <option value="open">Open</option>
            <option value="fixed">Fixed</option>
            <option value="dismissed">Dismissed</option>
            <option value="">All</option>
          </select>
          <select className="filter" value={fixableFilter} onChange={(e) => setFixableFilter(e.target.value)} title="Who fixes it">
            <option value="">Anyone</option>
            <option value="claude">Claude can fix</option>
            <option value="human">Needs a human</option>
          </select>
          <select className="filter" value={groupBy} onChange={(e) => setGroupBy(e.target.value)} title="How to group">
            <option value="problem">Group: by problem</option>
            <option value="product">Group: by {view === "order" ? "order" : "product"}</option>
          </select>
          <button className="btn ghost" onClick={loadTasks}>Refresh</button>
          <button className="btn ghost" onClick={toggleLog} title="What Claude has actually changed (and what failed)">{logOpen ? "Hide changes log" : "Changes log"}</button>
        </div>
        {summary && (
          <div className="sub" style={{ marginTop: 8 }}>
            <b>{summary.open}</b> open · <b style={{ color: SEV.high }}>{summary.high}</b> high priority · <b>{summary.claude_fixable}</b> Claude-fixable
          </div>
        )}
      </div>

      {/* Settings */}
      {cfg && (
        <details className="card" style={{ padding: 12, marginBottom: 14 }}>
          <summary style={{ cursor: "pointer", fontWeight: 700 }}>Settings</summary>
          <div style={{ display: "flex", flexWrap: "wrap", gap: 14, alignItems: "center", marginTop: 10 }}>
            <label className="inv-set" style={{ cursor: "pointer" }}>
              <input type="checkbox" checked={!!cfg.enabled} onChange={(e) => saveCfg({ enabled: e.target.checked })} />
              <span className="sub">Live (run on webhooks/schedule). Off = dormant — you can still scan on demand.</span>
            </label>
            <span className="inv-set"><span className="sub">Target margin %</span>
              <input type="number" className="numin" defaultValue={cfg.margin_min} onBlur={(e) => saveCfg({ margin_min: Number(e.target.value) })} /></span>
            <span className="inv-set"><span className="sub">Min images</span>
              <input type="number" className="numin" defaultValue={cfg.min_images} onBlur={(e) => saveCfg({ min_images: Number(e.target.value) })} /></span>
            <span className="inv-set"><span className="sub">Min description chars</span>
              <input type="number" className="numin" defaultValue={cfg.min_desc_chars} onBlur={(e) => saveCfg({ min_desc_chars: Number(e.target.value) })} /></span>
            <span className="inv-set"><span className="sub">Order lookback (days)</span>
              <input type="number" className="numin" defaultValue={cfg.order_days} onBlur={(e) => saveCfg({ order_days: Number(e.target.value) })} /></span>
            <span className="inv-set"><span className="sub">Min speed score</span>
              <input type="number" className="numin" defaultValue={cfg.perf_min} onBlur={(e) => saveCfg({ perf_min: Number(e.target.value) })} /></span>
            <span className="inv-set"><span className="sub">Max LCP (s)</span>
              <input type="number" step="0.1" className="numin" defaultValue={cfg.lcp_max} onBlur={(e) => saveCfg({ lcp_max: Number(e.target.value) })} /></span>
          </div>
        </details>
      )}

      {/* Batch bar — select all, draft all, apply all (Claude-fixable open tasks) */}
      {fixableKeys.length > 0 && (
        <div className="card" style={{ padding: "10px 14px", marginBottom: 14, display: "flex", alignItems: "center", flexWrap: "wrap", gap: 12, background: "#f6f8ff", border: "1px solid #e2e8ff", position: "sticky", top: 8, zIndex: 5 }}>
          <b>{selCount}</b><span className="sub">selected{selCount === 0 ? " — tick a category, or individual tasks, to batch-fix" : ""}</span>
          <span style={{ flex: 1 }} />
          {selCount > 0 && <button className="btn ghost" onClick={() => setSelected({})}>Clear</button>}
          <button className="btn ghost" disabled={batchDrafting || toDraftCount === 0} onClick={draftSelected} title="Let Claude draft all selected fixes for review">
            {batchDrafting ? "Drafting…" : `Draft fix all (${toDraftCount})`}
          </button>
          <button className="btn primary" disabled={batchApplying || toApplyCount === 0} onClick={applySelected} title="Write all drafted selected fixes to the live store">
            {batchApplying ? "Applying…" : `Apply all (${toApplyCount})`}
          </button>
        </div>
      )}

      {/* Changes log — what Claude actually changed / what failed */}
      {logOpen && (
        <div className="card" style={{ padding: 0, marginBottom: 14, overflow: "hidden" }}>
          <div style={{ display: "flex", alignItems: "center", gap: 10, padding: "10px 14px", background: "#f7f8fa" }}>
            <b>Changes log</b>
            <span className="sub">What Claude has actually changed on the live store — and anything that failed.</span>
            <span style={{ flex: 1 }} />
            <button className="btn ghost" onClick={loadLog}>Refresh</button>
          </div>
          {log === null ? (
            <div className="state" style={{ padding: 14 }}>Loading…</div>
          ) : log.length === 0 ? (
            <div className="state" style={{ padding: 14 }}>Nothing applied yet. Draft a fix, review it, then Apply — it&apos;ll show here.</div>
          ) : (
            log.map((row, i) => {
              const d = parseLogDetail(row);
              const isUndo = row.action === "product_fix_undo";
              const failed = row.action === "product_fix_failed" || d.status === "failed";
              const rowId = `${row.at}|${row.ref}|${row.action}`;
              const wasUndone = !!undone[rowId];
              const badge = isUndo ? { t: "UNDONE", bg: "#f1f1f3", fg: "#5a6068" }
                : failed ? { t: "FAILED", bg: "#fdeaea", fg: "#b22828" }
                : { t: "CHANGED", bg: "#e7f6ec", fg: "#245c34" };
              const canUndo = row.action === "product_fix" && !wasUndone && Array.isArray(d.applied) && d.applied.length > 0;
              return (
                <div key={rowId + i} style={{ padding: "9px 14px", borderTop: "1px solid #f2f3f5", opacity: wasUndone ? 0.6 : 1 }}>
                  <div style={{ display: "flex", alignItems: "flex-start", gap: 10 }}>
                    <span className="pill" style={{ background: badge.bg, color: badge.fg, padding: "2px 8px", borderRadius: 999, fontSize: 11, fontWeight: 700, whiteSpace: "nowrap" }}>
                      {badge.t}
                    </span>
                    <div style={{ flex: 1, minWidth: 0 }}>
                      <div style={{ fontWeight: 600 }}>{d.t || row.detail}</div>
                      <div className="sub" style={{ marginTop: 1 }}>
                        {row.at ? new Date(row.at).toLocaleString("en-GB") : ""}{row.ref ? ` · product ${row.ref}` : ""}
                      </div>
                      {!failed && !isUndo && d.before && (d.before.seo || d.before.descriptionHtml) && (
                        <details style={{ marginTop: 3 }}>
                          <summary className="sub" style={{ cursor: "pointer" }}>Before</summary>
                          {d.before.seo && <div className="sub" style={{ marginTop: 2 }}>SEO: {JSON.stringify(d.before.seo)}</div>}
                          {d.before.descriptionHtml && <div className="sub" style={{ marginTop: 2, whiteSpace: "pre-wrap", wordBreak: "break-word" }}>Desc: {d.before.descriptionHtml.slice(0, 400)}</div>}
                        </details>
                      )}
                    </div>
                    {wasUndone ? (
                      <span className="sub" style={{ color: "#5a6068", whiteSpace: "nowrap" }}>↩ undone</span>
                    ) : canUndo ? (
                      <button className="btn ghost" disabled={undoing === rowId} onClick={() => undoFix(rowId, row.ref, d.before, d.applied)} title="Put this product back the way it was before Claude changed it">
                        {undoing === rowId ? "Undoing…" : "Undo"}
                      </button>
                    ) : null}
                  </div>
                </div>
              );
            })
          )}
        </div>
      )}

      {/* Tasks */}
      {loading ? <div className="card"><div className="state">Loading tasks…</div></div>
        : tasks.length === 0 ? (
          <div className="card"><div className="state">No {statusFilter || ""} tasks. {statusFilter === "open" ? (view === "homepage" ? "Run “Check homepage” to review the homepage." : view === "speed" ? "Run “Check speed” to measure your key pages." : `Run a scan to check your ${view === "order" ? "recent orders" : "products"}.`) : ""}</div></div>
        ) : (
          order.map((gk) => {
            const items = groups[gk];
            const head = items[0];
            const groupFixable = items.filter((t) => t.status === "open" && t.fixable === "claude").map((t) => t.key);
            const groupAllSel = groupFixable.length > 0 && groupFixable.every((k) => selected[k]);
            return (
              <details key={gk} className="card" style={{ padding: 0, marginBottom: 10, overflow: "hidden" }}>
                <summary style={{ display: "flex", alignItems: "center", gap: 10, padding: "10px 14px", background: "#f7f8fa", cursor: "pointer" }}>
                  {groupFixable.length > 0 && (
                    <label className="sub" onClick={(e) => e.stopPropagation()} style={{ display: "flex", alignItems: "center", gap: 5, cursor: "pointer" }} title="Select all fixable in this category">
                      <input type="checkbox" checked={groupAllSel} onClick={(e) => e.stopPropagation()} onChange={() => toggleSelectKeys(groupFixable)} />
                    </label>
                  )}
                  {byProblem ? (
                    <>
                      <b>{CHECK_LABEL[gk] || gk}</b>
                      <span className="sub">{items.length} product{items.length === 1 ? "" : "s"}</span>
                      <span className="sub" style={{ color: SEV[head.severity] || "#5a6068" }}>{head.severity}</span>
                      {head.fixable === "claude" && <span className="sub" style={{ color: "#245c34" }}>· Claude can fix</span>}
                    </>
                  ) : (
                    <>
                      <b style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", maxWidth: "60%" }}>{head.entity_title || gk}</b>
                      <span className="sub">{items.length} issue{items.length === 1 ? "" : "s"}</span>
                    </>
                  )}
                  <span style={{ flex: 1 }} />
                  <span className="sub">expand ▾</span>
                </summary>
                {items.map((t) => (
                  <div key={t.key} style={{ padding: "9px 14px", borderTop: "1px solid #f2f3f5" }}>
                    <div style={{ display: "flex", alignItems: "flex-start", gap: 10 }}>
                      {t.status === "open" && t.fixable === "claude" && (
                        <input type="checkbox" checked={!!selected[t.key]} onChange={() => toggleSelect(t.key)} style={{ marginTop: 4 }} title="Select for Draft all / Apply all" />
                      )}
                      <div style={{ flex: 1, minWidth: 0 }}>
                        {byProblem
                          ? <a href={t.entity_url} target="_blank" rel="noreferrer" style={{ fontWeight: 600 }}>{t.entity_title || t.entity_id}</a>
                          : <span style={{ fontWeight: 600, color: SEV[t.severity] || "#5a6068" }}>{CHECK_LABEL[t.check_type] || t.check_type}</span>}
                        <div className="sub" style={{ marginTop: 1 }}>{t.detail}</div>
                        {t.fix && <div className="sub" style={{ marginTop: 1, color: "#5a6068" }}>Fix: {t.fix}</div>}
                      </div>
                      {t.status === "open" && t.fixable === "claude" && (
                        <button className="btn ghost" disabled={drafting === t.key} onClick={() => prepareFix(t.key)} title="Let Claude draft this fix for review">
                          {drafting === t.key ? "Drafting…" : "Draft fix"}
                        </button>
                      )}
                      {t.status === "open" && <button className="btn ghost" onClick={() => setTaskStatus(t.key, "dismissed")} title="Hide this task">Dismiss</button>}
                      {t.status === "dismissed" && <button className="btn ghost" onClick={() => setTaskStatus(t.key, "open")}>Reopen</button>}
                    </div>
                    {drafts[t.key] && (
                      <div style={{ marginTop: 6, padding: "8px 10px", background: "#f6f8ff", border: "1px solid #e2e8ff", borderRadius: 6 }}>
                        {drafts[t.key].error ? (
                          <span className="sub" style={{ color: "#b22828" }}>Couldn&apos;t draft: {drafts[t.key].error}</span>
                        ) : (
                          <>
                            <div className="sub" style={{ color: "#5a6068" }}>Before: {drafts[t.key].before}</div>
                            <div style={{ fontWeight: 600, marginTop: 2 }}>Proposed: {drafts[t.key].after}</div>
                            {applied[t.key] === true ? (
                              <div className="sub" style={{ marginTop: 4, color: "#245c34", fontWeight: 700 }}>✓ Applied to the live store</div>
                            ) : applied[t.key] && applied[t.key].error ? (
                              <div className="sub" style={{ marginTop: 4, color: "#b22828" }}>Apply failed: {applied[t.key].error}</div>
                            ) : (
                              <div style={{ marginTop: 6, display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
                                <button className="btn primary" disabled={applying === t.key} onClick={() => applyFix(t.key)} title="Write this change to the live store">
                                  {applying === t.key ? "Applying…" : "Apply this fix"}
                                </button>
                                <span className="sub" style={{ color: "#8a6d00" }}>Writes only this field. Logged with before/after.</span>
                              </div>
                            )}
                          </>
                        )}
                      </div>
                    )}
                  </div>
                ))}
              </details>
            );
          })
        )}
    </div>
  );
}
