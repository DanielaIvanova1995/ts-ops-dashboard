"use client";

import { useCallback, useEffect, useState } from "react";

const API = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";
const KEY_STORE = "th_access_key";

const CHECK_LABEL = {
  no_featured_image: "Missing main image",
  few_images: "Too few images",
  missing_alt: "Images missing alt text",
  short_description: "Thin / missing description",
  missing_seo_title: "Missing SEO title",
  missing_seo_desc: "Missing SEO description",
  no_collection: "Not in any collection",
  zero_price: "£0 / missing price",
  sell_below_cost: "Selling below cost",
  low_margin: "Low margin",
};
const SEV = { high: "#b22828", medium: "#c97e2a", low: "#5a6068" };

export default function SiteHealth() {
  const [accessKey, setAccessKey] = useState(null);
  const [needKey, setNeedKey] = useState(false);
  const [keyInput, setKeyInput] = useState("");

  const [cfg, setCfg] = useState(null);
  const [tasks, setTasks] = useState([]);
  const [summary, setSummary] = useState(null);
  const [statusFilter, setStatusFilter] = useState("open");
  const [fixableFilter, setFixableFilter] = useState("");
  const [groupBy, setGroupBy] = useState("problem");   // "problem" | "product"
  const [scan, setScan] = useState(null);
  const [loading, setLoading] = useState(false);
  const [notice, setNotice] = useState(null);
  const [drafts, setDrafts] = useState({});
  const [drafting, setDrafting] = useState(null);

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
      const qs = new URLSearchParams({ kind: "product", status: statusFilter || "" });
      if (fixableFilter) qs.set("fixable", fixableFilter);
      const res = await jsonFetch(`/site/tasks?${qs.toString()}`);
      const d = await res.json();
      setTasks(d.tasks || []); setSummary(d.summary || null);
    } catch (e) { /* 401 handled in jsonFetch */ } finally { setLoading(false); }
  }, [accessKey, statusFilter, fixableFilter, jsonFetch]);

  useEffect(() => {
    if (!accessKey) return;
    loadTasks();
    jsonFetch("/site/config").then((r) => r.json()).then((d) => setCfg(d.config)).catch(() => {});
  }, [accessKey, loadTasks, jsonFetch]);

  function submitKey(e) {
    e.preventDefault();
    const k = keyInput.trim(); if (!k) return;
    try { localStorage.setItem(KEY_STORE, k); } catch {}
    setAccessKey(k); setNeedKey(false);
  }

  async function runScan(limit) {
    try {
      const res = await jsonFetch(`/site/scan${limit ? `?limit=${limit}` : ""}`, { method: "POST" });
      await res.json();
      setScan({ pending: true, flagged: 0, opened: 0, closed: 0 });
      const t = setInterval(async () => {
        try {
          const r = await jsonFetch("/site/scan-status");
          const d = await r.json();
          setScan(d);
          if (!d.pending) { clearInterval(t); loadTasks(); }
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

  // group tasks by problem (check_type) or by product (entity_id)
  const byProblem = groupBy === "problem";
  const groups = {};
  for (const t of tasks) { const g = byProblem ? t.check_type : t.entity_id; (groups[g] = groups[g] || []).push(t); }
  const order = Object.keys(groups).sort((a, b) => groups[b].length - groups[a].length);

  return (
    <div className="wrap">
      <div style={{ display: "flex", alignItems: "center", gap: 12, marginBottom: 6 }}>
        <h1 style={{ margin: 0 }}>Site Health</h1>
        <span className="sub">Products</span>
        {cfg && (
          <span className="pill" style={{ marginLeft: "auto", background: cfg.enabled ? "#e7f6ec" : "#f1f1f3", color: cfg.enabled ? "#245c34" : "#5a6068", padding: "3px 10px", borderRadius: 999, fontSize: 12, fontWeight: 700 }}>
            {cfg.enabled ? "LIVE" : "OFF — dormant"}
          </span>
        )}
      </div>
      <p className="sub" style={{ marginTop: 0 }}>Checks your products for problems and lists them as tasks. Nothing changes the live site — it only reports.</p>

      {notice && <div className={`route-msg ${notice.kind === "ok" ? "ok" : "warn"}`} style={{ marginBottom: 10 }}>{notice.text}</div>}

      {/* Controls */}
      <div className="card" style={{ padding: 14, marginBottom: 14 }}>
        <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 10 }}>
          <button className="btn primary" disabled={scan && scan.pending} onClick={() => runScan()}>
            {scan && scan.pending ? "Scanning…" : "Run a scan"}
          </button>
          <button className="btn ghost" disabled={scan && scan.pending} onClick={() => runScan(100)} title="Quick scan of the first 100 products">Quick scan (100)</button>
          {scan && (
            <span className="sub">
              {scan.pending ? "Checking products… " : scan.ok === false ? `Scan error: ${scan.error || ""}` : "Last scan: "}
              {typeof scan.flagged === "number" && <> {scan.flagged} product(s) with issues · {scan.opened || 0} task(s) {scan.closed ? `· ${scan.closed} auto-closed` : ""}</>}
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
            <option value="product">Group: by product</option>
          </select>
          <button className="btn ghost" onClick={loadTasks}>Refresh</button>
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
          </div>
        </details>
      )}

      {/* Tasks */}
      {loading ? <div className="card"><div className="state">Loading tasks…</div></div>
        : tasks.length === 0 ? (
          <div className="card"><div className="state">No {statusFilter || ""} tasks. {statusFilter === "open" ? "Run a scan to check your products." : ""}</div></div>
        ) : (
          order.map((gk) => {
            const items = groups[gk];
            const head = items[0];
            return (
              <details key={gk} className="card" style={{ padding: 0, marginBottom: 10, overflow: "hidden" }}>
                <summary style={{ display: "flex", alignItems: "center", gap: 10, padding: "10px 14px", background: "#f7f8fa", cursor: "pointer" }}>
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
                            <div className="sub" style={{ marginTop: 4, color: "#8a6d00" }}>Review only — one-click apply is coming next.</div>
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
