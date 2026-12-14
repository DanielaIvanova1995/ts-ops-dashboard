"use client";

import { useCallback, useEffect, useState } from "react";

const API = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";
const KEY_STORE = "th_access_key";

const TYPES = ["missing", "wrong", "damaged", "faulty", "not_as_described", "return"];
const STAGES = ["new", "acknowledged", "with_supplier", "awaiting_customer", "outcome_agreed",
  "replacement_sent", "refund_due", "awaiting_credit", "closed"];
const RETURN_STAGES = ["return_requested", "return_approved", "collection_booked", "returned",
  "refund_due", "awaiting_credit", "closed"];
const RESOLUTIONS = ["", "replacement", "part_replacement", "refund", "part_refund", "credit_only",
  "goodwill", "rejected"];
const PHOTOS = ["", "received", "requested", "not_needed"];

function money(v) {
  const n = Number(v);
  return Number.isFinite(n) ? "£" + n.toLocaleString("en-GB", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : "—";
}
const titleCase = (s) => String(s || "").replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
const fmtDT = (d) => (d ? String(d).slice(0, 16).replace("T", " ") : "");

// Stage → a colour so the list reads at a glance.
function stageStyle(stage) {
  const red = ["new"];
  const amber = ["with_supplier", "awaiting_customer", "refund_due", "return_requested", "collection_booked"];
  const blue = ["acknowledged", "outcome_agreed", "replacement_sent", "return_approved", "returned"];
  const purple = ["awaiting_credit"];
  const green = ["closed"];
  let c = "rgba(127,127,127,0.6)";
  if (red.includes(stage)) c = "#e5484d";
  else if (amber.includes(stage)) c = "#f5a623";
  else if (blue.includes(stage)) c = "#3b82c4";
  else if (purple.includes(stage)) c = "#8b5cf6";
  else if (green.includes(stage)) c = "#16a34a";
  return { background: c + "22", border: "1px solid " + c + "88", color: c };
}

export default function Claims() {
  const [accessKey, setAccessKey] = useState(null);
  const [needKey, setNeedKey] = useState(false);
  const [keyInput, setKeyInput] = useState("");
  const [rows, setRows] = useState([]);
  const [status, setStatus] = useState("idle");
  const [err, setErr] = useState("");
  const [q, setQ] = useState("");
  const [stageF, setStageF] = useState("");
  const [openOnly, setOpenOnly] = useState(true);
  const [sel, setSel] = useState(null);         // full claim detail
  const [selLoading, setSelLoading] = useState(false);
  const [showNew, setShowNew] = useState(false);
  const [notice, setNotice] = useState(null);
  const [view, setView] = useState("dashboard");   // "dashboard" | "list"
  const [dash, setDash] = useState(null);
  const [dashStatus, setDashStatus] = useState("idle");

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

  const load = useCallback(async () => {
    if (!accessKey) return;
    setStatus("loading"); setErr("");
    try {
      const params = new URLSearchParams();
      if (stageF) params.set("stage", stageF);
      if (openOnly) params.set("open", "true");
      const res = await jsonFetch(`/api/claims?${params.toString()}`);
      if (!res.ok) throw new Error(`API ${res.status}`);
      const d = await res.json();
      setRows(d.claims || []); setStatus("ok");
    } catch (e) { if (String(e.message) !== "unauthorised") { setErr(String(e.message || e)); setStatus("error"); } }
  }, [accessKey, jsonFetch, stageF, openOnly]);
  useEffect(() => { if (accessKey) load(); }, [accessKey, load]);

  const loadDash = useCallback(async () => {
    if (!accessKey) return;
    setDashStatus("loading");
    try {
      const res = await jsonFetch("/api/claims/dashboard");
      if (!res.ok) throw new Error(`API ${res.status}`);
      setDash(await res.json()); setDashStatus("ok");
    } catch (e) { if (String(e.message) !== "unauthorised") { setDashStatus("error"); } }
  }, [accessKey, jsonFetch]);
  useEffect(() => { if (accessKey && view === "dashboard") loadDash(); }, [accessKey, view, loadDash]);

  const openClaim = useCallback(async (id) => {
    setSelLoading(true); setSel(null);
    try {
      const res = await jsonFetch(`/api/claims/${id}`);
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.ok) setSel(d.claim);
      else setNotice({ kind: "warn", text: d.detail || `Couldn't open claim (API ${res.status}).` });
    } catch (e) { if (String(e.message) !== "unauthorised") setNotice({ kind: "warn", text: String(e.message || e) }); }
    finally { setSelLoading(false); }
  }, [jsonFetch]);

  function submitKey(e) {
    e.preventDefault();
    const k = keyInput.trim(); if (!k) return;
    try { localStorage.setItem(KEY_STORE, k); } catch {}
    setAccessKey(k); setNeedKey(false); setKeyInput("");
  }

  if (needKey) {
    return (
      <div className="wrap">
        <div className="login">
          <div className="wordmark">Trade<b>Hub</b><span className="sec">Claims</span></div>
          <p className="sub">Enter the shared access code to continue.</p>
          <form onSubmit={submitKey} className="loginform">
            <input className="input" type="password" value={keyInput} autoFocus onChange={(e) => setKeyInput(e.target.value)} placeholder="Access code" />
            <button className="btn primary" type="submit">Enter</button>
          </form>
        </div>
      </div>
    );
  }

  const shown = q
    ? rows.filter((c) => `${c.claim_ref || ""} ${c.order_no || ""} ${c.sub_order || ""} ${c.customer_name || ""} ${c.supplier || ""} ${c.type || ""}`.toLowerCase().includes(q.toLowerCase()))
    : rows;
  const nDecisions = rows.filter((c) => c.decision_needed).length;
  const nNotSynced = rows.filter((c) => c.synced === false).length;

  return (
    <div className="wrap">
      <div className="topbar">
        <div className="pagetitle">Claims</div>
        <div className="right" style={{ display: "flex", alignItems: "center", gap: 8 }}>
          <div style={{ display: "inline-flex", borderRadius: 8, overflow: "hidden", border: "1px solid rgba(127,127,127,0.3)" }}>
            <button className={`btn ${view === "dashboard" ? "primary" : "ghost"}`} style={{ borderRadius: 0 }} onClick={() => setView("dashboard")}>Dashboard</button>
            <button className={`btn ${view === "list" ? "primary" : "ghost"}`} style={{ borderRadius: 0 }} onClick={() => setView("list")}>All claims</button>
          </div>
          <button className="btn" onClick={() => { setView("list"); setShowNew(true); }}>＋ New claim</button>
          <button className="btn primary" onClick={() => (view === "dashboard" ? loadDash() : load())} disabled={(view === "dashboard" ? dashStatus : status) === "loading"}>
            {(view === "dashboard" ? dashStatus : status) === "loading" ? "Refreshing…" : "Refresh"}
          </button>
        </div>
      </div>

      {notice && <div className={`route-msg ${notice.kind === "ok" ? "" : "warn"}`} style={{ marginBottom: 10 }} onClick={() => setNotice(null)}>{notice.text}</div>}

      {view === "dashboard" && <ClaimsDashboard dash={dash} status={dashStatus} onOpen={openClaim} jsonFetch={jsonFetch} onReload={loadDash} onNotice={setNotice} />}

      {view === "list" && (<>
      <div className="card" style={{ padding: "10px 14px", marginBottom: 12 }}>
        <div className="inv-controls" style={{ flexWrap: "wrap", alignItems: "center", gap: 8 }}>
          <input className="search" style={{ maxWidth: 280, flex: "none" }} placeholder="Search ref / order / customer / supplier" value={q} onChange={(e) => setQ(e.target.value)} />
          <select className="filter" value={stageF} onChange={(e) => setStageF(e.target.value)}>
            <option value="">All stages</option>
            {STAGES.map((s) => <option key={s} value={s}>{titleCase(s)}</option>)}
          </select>
          <label className="sub" style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
            <input type="checkbox" checked={openOnly} onChange={(e) => setOpenOnly(e.target.checked)} /> Open only
          </label>
          <span style={{ flex: 1 }} />
          {nDecisions > 0 && <span className="pill" style={{ background: "#e5484d22", border: "1px solid #e5484d88", color: "#e5484d" }}><b>{nDecisions}</b> need a decision</span>}
          {nNotSynced > 0 && <span className="pill" style={{ background: "#f5a62322", border: "1px solid #f5a62388", color: "#b4790f" }}><b>{nNotSynced}</b> not synced to Monday</span>}
        </div>
        <div className="sub" style={{ marginTop: 6 }}>Aftersales claims and returns — TradeHub is the record; Monday shows the case. Click a claim to work it.</div>
      </div>

      {showNew && <NewClaim jsonFetch={jsonFetch} onDone={(created) => { setShowNew(false); load(); if (created) openClaim(created.id); }} onNotice={setNotice} />}

      {status === "error" && <div className="card"><div className="state err">Couldn’t load claims ({err}). If the claims tables aren’t set up yet, this stays empty.</div></div>}
      {status === "ok" && rows.length === 0 && <div className="card"><div className="state">No claims yet.</div></div>}

      {shown.length > 0 && (
        <div className="card" style={{ padding: "6px 10px" }}>
          <div style={{ overflowX: "auto" }}>
            <table className="mini">
              <thead><tr><th>Ref</th><th>Order</th><th>Customer</th><th>Type</th><th>Supplier</th><th>Stage</th><th>Next action</th><th>Owner</th><th className="num">Net £</th><th></th></tr></thead>
              <tbody>
                {shown.map((c) => (
                  <tr key={c.id} onClick={() => openClaim(c.id)} style={{ cursor: "pointer", background: sel && sel.id === c.id ? "rgba(127,127,127,0.1)" : undefined }}>
                    <td><b>{c.claim_ref || "—"}</b></td>
                    <td>{c.sub_order || c.order_no || "—"}</td>
                    <td>{c.customer_name || "—"}</td>
                    <td className="sub">{titleCase(c.type)}</td>
                    <td className="sub">{c.supplier || "—"}</td>
                    <td><span className="pill" style={{ ...stageStyle(c.stage), fontSize: 11 }}>{titleCase(c.stage)}</span></td>
                    <td className="sub">{c.decision_needed ? <span className="th-red" style={{ fontWeight: 600 }}>⚑ {c.decision_needed}</span> : (c.next_action || "—")}</td>
                    <td className="sub">{c.owner || "—"}</td>
                    <td className="num">{c.net_cost_gbp != null ? money(c.net_cost_gbp) : "—"}</td>
                    <td className="sub">{c.synced === false ? <span title="Last Monday write failed" className="th-red">⟳!</span> : ""}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      </>)}

      {selLoading && <div className="card" style={{ marginTop: 12 }}><div className="state">Opening claim…</div></div>}
      {sel && <ClaimDetail claim={sel} jsonFetch={jsonFetch} onClose={() => setSel(null)} onChanged={(c) => { setSel(c); load(); if (view === "dashboard") loadDash(); }} onNotice={setNotice} />}
    </div>
  );
}

function Tile({ label, value, tone }) {
  const col = tone === "red" ? "#e5484d" : tone === "amber" ? "#b4790f" : "inherit";
  return (
    <div style={{ padding: "8px 14px", borderRadius: 9, background: "rgba(127,127,127,0.05)", border: "1px solid rgba(127,127,127,0.16)", minWidth: 120 }}>
      <div className="sub" style={{ fontSize: 10.5, textTransform: "uppercase", letterSpacing: 0.4 }}>{label}</div>
      <div style={{ fontSize: 20, fontWeight: 700, color: col }}>{value}</div>
    </div>
  );
}

function ClaimRows({ rows, cols, onOpen, empty }) {
  if (!rows || rows.length === 0) return <div className="sub" style={{ padding: "6px 2px" }}>{empty || "Nothing here."}</div>;
  return (
    <div style={{ overflowX: "auto" }}>
      <table className="mini">
        <thead><tr>{cols.map((c) => <th key={c.key} className={c.num ? "num" : ""}>{c.label}</th>)}</tr></thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.id} onClick={() => onOpen(r.id)} style={{ cursor: "pointer" }}>
              {cols.map((c) => <td key={c.key} className={c.num ? "num" : ""}>{c.render ? c.render(r) : (r[c.key] ?? "—")}</td>)}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Section({ title, hint, count, children }) {
  return (
    <div className="card" style={{ padding: "12px 14px", marginBottom: 12 }}>
      <div style={{ display: "flex", alignItems: "baseline", gap: 8, marginBottom: 8 }}>
        <b>{title}</b>
        {count != null && <span className="pill grey" style={{ fontSize: 11 }}>{count}</span>}
        {hint && <span className="sub" style={{ fontSize: 11.5 }}>{hint}</span>}
      </div>
      {children}
    </div>
  );
}

function CreditReviewQueue({ rows, onOpen, jsonFetch, onReload, onNotice }) {
  const [busy, setBusy] = useState(null);
  async function act(pid, path, body) {
    setBusy(pid);
    try {
      const res = await jsonFetch(`/api/claims/credit-pending/${pid}/${path}`, { method: "POST", body: JSON.stringify(body || {}) });
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.ok) { onNotice?.({ kind: "ok", text: path === "link" ? "Credit linked." : "Credit dismissed." }); onReload?.(); }
      else onNotice?.({ kind: "warn", text: d.detail || `Couldn't ${path} (API ${res.status}).` });
    } catch (e) { if (String(e.message) !== "unauthorised") onNotice?.({ kind: "warn", text: String(e.message || e) }); }
    finally { setBusy(null); }
  }
  if (!rows || rows.length === 0) return <div className="sub" style={{ padding: "6px 2px" }}>No credit notes waiting to be linked.</div>;
  const reasonText = { several_claims: "several open claims", no_expected: "no expected amount set", gap: "gap vs expected" };
  return (
    <div style={{ overflowX: "auto" }}>
      <table className="mini">
        <thead><tr><th>Credit note</th><th>Supplier</th><th>Order</th><th className="num">Amount</th><th>Why</th><th>Candidates</th><th></th></tr></thead>
        <tbody>
          {rows.map((p) => (
            <tr key={p.id}>
              <td><b>{p.credit_note_no || "—"}</b></td>
              <td className="sub">{p.supplier || "—"}</td>
              <td className="sub">{p.order_no || "—"}</td>
              <td className="num">{money(p.amount_gbp)}</td>
              <td className="sub">{reasonText[p.reason] || p.reason || "—"}</td>
              <td className="sub">
                {(p.candidates || []).map((ref, i) => (
                  <span key={i}>
                    <a style={{ cursor: "pointer", textDecoration: "underline" }} onClick={() => onOpen(p.candidate_claim_ids[i])}>{ref}</a>
                    {i < p.candidates.length - 1 ? ", " : ""}
                  </span>
                ))}
                {(p.candidates || []).length === 0 ? "—" : ""}
              </td>
              <td style={{ whiteSpace: "nowrap" }}>
                {(p.candidate_claim_ids || []).length === 1 && (
                  <button className="btn" disabled={busy === p.id} onClick={() => act(p.id, "link", { claim_id: p.candidate_claim_ids[0] })}>Link</button>
                )}
                <button className="btn ghost" disabled={busy === p.id} onClick={() => act(p.id, "dismiss")}>Dismiss</button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function ClaimsDashboard({ dash, status, onOpen, jsonFetch, onReload, onNotice }) {
  if (status === "loading" && !dash) return <div className="card"><div className="state">Loading dashboard…</div></div>;
  if (status === "error") return <div className="card"><div className="state err">Couldn’t load the dashboard. If the claims tables aren’t set up yet, it stays empty.</div></div>;
  if (!dash) return null;
  if (dash.configured === false) return <div className="card"><div className="state">Claims storage isn’t set up yet — run the Supabase SQL and the dashboard fills in.</div></div>;

  const c = dash.counts || {};
  const refCell = (r) => <b>{r.claim_ref}</b>;
  const orderCell = (r) => r.sub_order || r.order_no || "—";
  const a = dash.alerts || {};
  const alertDefs = [
    ["supplier_no_reply", "Supplier hasn’t replied"],
    ["decision_waiting", "Decision waiting"],
    ["delayed_resolution", "Delayed resolution"],
    ["return_not_collected", "Return not collected"],
    ["refund_overdue", "Refund overdue"],
    ["supplier_credit_overdue", "Supplier credit overdue"],
    ["listing_fix_needed", "Listing fix needed"],
  ];
  const firedAlerts = alertDefs.filter(([k]) => (a[k] || []).length > 0);

  return (
    <div>
      {/* counts */}
      <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginBottom: 12 }}>
        <Tile label="Open" value={c.open ?? 0} />
        <Tile label="Needs decision" value={c.decisions ?? 0} tone={c.decisions ? "red" : null} />
        <Tile label="Gone quiet" value={c.gone_quiet ?? 0} tone={c.gone_quiet ? "amber" : null} />
        <Tile label="Awaiting credit" value={`${c.awaiting_credit ?? 0} · ${money(c.owed_total_gbp)}`} />
        <Tile label="Not synced" value={c.not_synced ?? 0} tone={c.not_synced ? "red" : null} />
      </div>

      {/* alerts strip */}
      {firedAlerts.length > 0 && (
        <div className="route-msg warn" style={{ marginBottom: 12, display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
          <b style={{ marginRight: 2 }}>Attention:</b>
          {firedAlerts.map(([k, label]) => (
            <span key={k} className="pill" style={{ background: "#e5484d22", border: "1px solid #e5484d88", color: "#e5484d", fontSize: 11.5 }}>{label} · {(a[k] || []).length}</span>
          ))}
        </div>
      )}

      {dash.digest?.text && (
        <details className="card" style={{ padding: "10px 14px", marginBottom: 12 }}>
          <summary style={{ cursor: "pointer", fontWeight: 600 }}>Daily digest preview</summary>
          <pre style={{ whiteSpace: "pre-wrap", fontSize: 12.5, marginTop: 8, fontFamily: "inherit" }}>{dash.digest.text}</pre>
          <div className="sub" style={{ fontSize: 11 }}>This is what the 08:30 digest posts. Sending is off until <code>CLAIMS_ALERTS_LIVE</code> is set on Render; Make/cron calls <code>POST /api/claims/alerts/run</code>.</div>
        </details>
      )}

      <Section title="Today" count={(dash.today || []).length} hint="decision needed, or next action due">
        <ClaimRows rows={dash.today} onOpen={onOpen} empty="Nothing due today." cols={[
          { key: "claim_ref", label: "Ref", render: refCell },
          { key: "order", label: "Order", render: orderCell },
          { key: "customer_name", label: "Customer" },
          { key: "supplier", label: "Supplier" },
          { key: "what", label: "Needs", render: (r) => r.decision_needed ? <span className="th-red" style={{ fontWeight: 600 }}>⚑ {r.decision_needed}</span> : (r.next_action || "—") },
          { key: "due", label: "Due", render: (r) => r.due || "—" },
        ]} />
      </Section>

      <Section title="Gone quiet" count={(dash.gone_quiet || []).length} hint="customer silent > 2 working days">
        <ClaimRows rows={dash.gone_quiet} onOpen={onOpen} empty="No one waiting on us." cols={[
          { key: "claim_ref", label: "Ref", render: refCell },
          { key: "order", label: "Order", render: orderCell },
          { key: "customer_name", label: "Customer" },
          { key: "supplier", label: "Supplier" },
          { key: "stage", label: "Stage", render: (r) => titleCase(r.stage) },
          { key: "silence_wd", label: "Silent (wkg days)", num: true, render: (r) => <b className={r.silence_wd >= 5 ? "th-red" : ""}>{r.silence_wd}</b> },
        ]} />
      </Section>

      <Section title="Pipeline" hint="open claims by stage × supplier">
        {(dash.pipeline?.stages || []).length === 0 ? <div className="sub">No open claims.</div> : (
          <div style={{ overflowX: "auto" }}>
            <table className="mini">
              <thead><tr><th>Stage</th>{(dash.pipeline.suppliers || []).map((s) => <th key={s} className="num">{s}</th>)}<th className="num">Total</th></tr></thead>
              <tbody>
                {dash.pipeline.stages.map((st) => (
                  <tr key={st}>
                    <td><b>{titleCase(st)}</b></td>
                    {dash.pipeline.suppliers.map((s) => <td key={s} className="num">{dash.pipeline.grid?.[st]?.[s] || ""}</td>)}
                    <td className="num"><b>{dash.pipeline.stage_totals?.[st] || 0}</b></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>

      <Section title="Money owed back" count={(dash.money_owed || []).length} hint="supplier credit outstanding · flag over 14 days">
        <ClaimRows rows={dash.money_owed} onOpen={onOpen} empty="Nothing awaiting credit." cols={[
          { key: "claim_ref", label: "Ref", render: refCell },
          { key: "supplier", label: "Supplier" },
          { key: "credit_expected_gbp", label: "Expected", num: true, render: (r) => money(r.credit_expected_gbp) },
          { key: "credit_received_gbp", label: "Received", num: true, render: (r) => money(r.credit_received_gbp) },
          { key: "owed_gbp", label: "Owed", num: true, render: (r) => <b>{money(r.owed_gbp)}</b> },
          { key: "days_waiting", label: "Days", num: true, render: (r) => <span className={r.overdue ? "th-red" : ""}>{r.days_waiting ?? "—"}{r.overdue ? " ⚑" : ""}</span> },
        ]} />
      </Section>

      <Section title="Credit review queue" count={(dash.credit_review || []).length} hint="credit notes the invoice pipeline couldn't auto-link">
        <CreditReviewQueue rows={dash.credit_review} onOpen={onOpen} jsonFetch={jsonFetch} onReload={onReload} onNotice={onNotice} />
      </Section>

      {(dash.not_synced || []).length > 0 && (
        <Section title="Not synced to Monday" count={dash.not_synced.length} hint="last write failed — open and save to retry">
          <ClaimRows rows={dash.not_synced} onOpen={onOpen} cols={[
            { key: "claim_ref", label: "Ref", render: refCell },
            { key: "order", label: "Order", render: orderCell },
            { key: "sync_error", label: "Error", render: (r) => <span className="th-red">{r.sync_error || "—"}</span> },
          ]} />
        </Section>
      )}

      <Section title="Monthly" hint="net cost, share reported after 48h, listing fixes">
        {(dash.monthly || []).length === 0 ? <div className="sub">No claims yet.</div> : (
          <div style={{ overflowX: "auto" }}>
            <table className="mini">
              <thead><tr><th>Month</th><th className="num">Claims</th><th className="num">Net cost</th><th className="num">After 48h</th><th className="num">Listing fixes</th><th>Top suppliers</th></tr></thead>
              <tbody>
                {dash.monthly.map((m) => (
                  <tr key={m.month}>
                    <td><b>{m.month}</b></td>
                    <td className="num">{m.n_claims}</td>
                    <td className="num">{money(m.net_cost_gbp)}</td>
                    <td className="num">{m.pct_outside_48h == null ? "—" : `${m.pct_outside_48h}%`}</td>
                    <td className="num">{m.listing_fixes || ""}</td>
                    <td className="sub">{(m.suppliers || []).slice(0, 3).map((s) => `${s.supplier} (${s.n})`).join(", ")}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>

      <div className="sub" style={{ fontSize: 11, marginTop: 4 }}>
        Daily digest + auto-chases aren’t sending yet — these are the live conditions they’ll use (thresholds provisional). Generated {dash.generated_at ? String(dash.generated_at).slice(0, 16).replace("T", " ") : ""}.
      </div>
    </div>
  );
}

function NewClaim({ jsonFetch, onDone, onNotice }) {
  const [f, setF] = useState({ order_no: "", type: "damaged", customer_name: "", customer_email: "", supplier: "" });
  const [lines, setLines] = useState([{ sku: "", qty_affected: "", note: "" }]);
  const [busy, setBusy] = useState(false);
  const set = (k, v) => setF((s) => ({ ...s, [k]: v }));

  async function create() {
    if (!f.order_no.trim()) { onNotice?.({ kind: "warn", text: "Order number is required." }); return; }
    setBusy(true);
    try {
      const payload = { ...f, order_no: f.order_no.trim() };
      const ls = lines.filter((l) => l.sku.trim() || l.note.trim())
        .map((l) => ({ sku: l.sku.trim(), qty_affected: l.qty_affected ? Number(l.qty_affected) : null, note: l.note.trim() || null }));
      if (ls.length) payload.lines = ls;
      const res = await jsonFetch("/api/claims", { method: "POST", body: JSON.stringify(payload) });
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.claim) {
        onNotice?.({ kind: "ok", text: d.duplicate ? "Folded into an existing open claim for that order." : `Created ${d.claim.claim_ref}.` });
        onDone?.(d.claim);
      } else onNotice?.({ kind: "warn", text: d.detail || `Couldn't create (API ${res.status}).` });
    } catch (e) { if (String(e.message) !== "unauthorised") onNotice?.({ kind: "warn", text: String(e.message || e) }); }
    finally { setBusy(false); }
  }

  return (
    <div className="card" style={{ padding: "12px 14px", marginBottom: 12 }}>
      <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 8 }}><b>New claim</b><span className="sub">TradeHub matches the Monday order, fills prices + supplier, and posts the intake to Monday.</span></div>
      <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
        <input className="search" style={{ maxWidth: 140, flex: "none" }} placeholder="Order no. *" value={f.order_no} onChange={(e) => set("order_no", e.target.value)} />
        <select className="filter" value={f.type} onChange={(e) => set("type", e.target.value)}>{TYPES.map((t) => <option key={t} value={t}>{titleCase(t)}</option>)}</select>
        <input className="search" style={{ maxWidth: 180 }} placeholder="Customer name" value={f.customer_name} onChange={(e) => set("customer_name", e.target.value)} />
        <input className="search" style={{ maxWidth: 200 }} placeholder="Customer email" value={f.customer_email} onChange={(e) => set("customer_email", e.target.value)} />
        <input className="search" style={{ maxWidth: 150 }} placeholder="Supplier (optional)" value={f.supplier} onChange={(e) => set("supplier", e.target.value)} />
      </div>
      <div style={{ marginTop: 8 }}>
        <div className="sub" style={{ marginBottom: 4 }}>Affected items (optional)</div>
        {lines.map((l, i) => (
          <div key={i} style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center", marginBottom: 6 }}>
            <input className="search" style={{ maxWidth: 170 }} placeholder="SKU" value={l.sku} onChange={(e) => setLines((s) => s.map((x, j) => j === i ? { ...x, sku: e.target.value } : x))} />
            <input className="search" type="number" min="0" style={{ maxWidth: 90 }} placeholder="Qty" value={l.qty_affected} onChange={(e) => setLines((s) => s.map((x, j) => j === i ? { ...x, qty_affected: e.target.value } : x))} />
            <input className="search" style={{ flex: 1, minWidth: 160 }} placeholder="Note (e.g. 1850mm channel bent)" value={l.note} onChange={(e) => setLines((s) => s.map((x, j) => j === i ? { ...x, note: e.target.value } : x))} />
            {i === lines.length - 1 && <button className="btn ghost" onClick={() => setLines((s) => [...s, { sku: "", qty_affected: "", note: "" }])}>＋</button>}
          </div>
        ))}
      </div>
      <div style={{ display: "flex", gap: 8, marginTop: 8 }}>
        <button className="btn primary" onClick={create} disabled={busy}>{busy ? "Creating…" : "Create claim"}</button>
        <button className="btn ghost" onClick={() => onDone?.(null)}>Cancel</button>
      </div>
    </div>
  );
}

function ClaimDetail({ claim, jsonFetch, onClose, onChanged, onNotice }) {
  const [edit, setEdit] = useState({});
  const [saving, setSaving] = useState(false);
  const [credit, setCredit] = useState({ credit_note_no: "", amount_gbp: "", matched_by: "manual" });
  const [note, setNote] = useState("");
  useEffect(() => { setEdit({}); }, [claim.id]);

  const isReturn = claim.type === "return";
  const stageList = isReturn ? RETURN_STAGES : STAGES;
  const v = (k) => (edit[k] !== undefined ? edit[k] : (claim[k] ?? ""));
  const set = (k, val) => setEdit((s) => ({ ...s, [k]: val }));
  const dirty = Object.keys(edit).length > 0;

  async function save() {
    if (!dirty) return;
    setSaving(true);
    try {
      const body = {};
      for (const k of Object.keys(edit)) {
        let val = edit[k];
        if (["refund_gbp", "extra_cost_gbp", "credit_expected_gbp", "restocking_fee_gbp", "deductions_gbp"].includes(k)) val = val === "" ? null : Number(val);
        body[k] = val === "" ? null : val;
      }
      const res = await jsonFetch(`/api/claims/${claim.id}`, { method: "PATCH", body: JSON.stringify(body) });
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.ok) { onNotice?.({ kind: "ok", text: "Saved." }); onChanged?.(d.claim); }
      else onNotice?.({ kind: "warn", text: d.detail || `Couldn't save (API ${res.status}).` });
    } catch (e) { if (String(e.message) !== "unauthorised") onNotice?.({ kind: "warn", text: String(e.message || e) }); }
    finally { setSaving(false); }
  }

  async function linkCredit() {
    const amt = Number(credit.amount_gbp);
    if (!credit.credit_note_no.trim() || !(amt !== 0)) { onNotice?.({ kind: "warn", text: "Credit note number and amount are required." }); return; }
    try {
      const res = await jsonFetch(`/api/claims/${claim.id}/credit-links`, { method: "POST", body: JSON.stringify({ credit_note_no: credit.credit_note_no.trim(), amount_gbp: amt, matched_by: credit.matched_by }) });
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.ok) { setCredit({ credit_note_no: "", amount_gbp: "", matched_by: "manual" }); onNotice?.({ kind: "ok", text: "Credit linked." }); onChanged?.(d.claim); }
      else onNotice?.({ kind: "warn", text: d.detail || `Couldn't link (API ${res.status}).` });
    } catch (e) { if (String(e.message) !== "unauthorised") onNotice?.({ kind: "warn", text: String(e.message || e) }); }
  }

  async function addNote() {
    if (!note.trim()) return;
    try {
      const res = await jsonFetch(`/api/claims/${claim.id}/events`, { method: "POST", body: JSON.stringify({ kind: "note", summary: note.trim(), actor: "tradehub" }) });
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.ok) {
        setNote(""); onNotice?.({ kind: "ok", text: "Note added." });
        const r2 = await jsonFetch(`/api/claims/${claim.id}`);          // refetch so the new event shows
        const d2 = await r2.json().catch(() => ({}));
        if (r2.ok && d2.ok) onChanged?.(d2.claim);
      } else onNotice?.({ kind: "warn", text: d.detail || `Couldn't add note (API ${res.status}).` });
    } catch (e) { if (String(e.message) !== "unauthorised") onNotice?.({ kind: "warn", text: String(e.message || e) }); }
  }

  const fieldStyle = { display: "flex", flexDirection: "column", gap: 3 };
  const lbl = (t) => <span className="sub" style={{ fontSize: 10.5, textTransform: "uppercase", letterSpacing: 0.4 }}>{t}</span>;

  return (
    <div className="card" style={{ marginTop: 12, padding: "14px 16px" }}>
      <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap", marginBottom: 10 }}>
        <div className="tool-label" style={{ margin: 0 }}>{claim.claim_ref} · {titleCase(claim.type)}</div>
        <span className="pill" style={{ ...stageStyle(claim.stage) }}>{titleCase(claim.stage)}</span>
        <span className="sub">Order <b>{claim.sub_order || claim.order_no}</b>{claim.customer_name ? <> · {claim.customer_name}</> : null}{claim.supplier ? <> · {claim.supplier}</> : null}</span>
        {claim.monday_item_id ? <span className="sub">Monday #{claim.monday_item_id}</span> : <span className="th-red">not matched to Monday</span>}
        <span style={{ flex: 1 }} />
        {dirty && <button className="btn primary" onClick={save} disabled={saving}>{saving ? "Saving…" : "Save changes"}</button>}
        <button className="btn ghost" onClick={onClose}>Close</button>
      </div>

      {claim.decision_needed && <div className="route-msg warn" style={{ marginBottom: 10 }}>⚑ Decision needed: <b>{claim.decision_needed}</b></div>}
      {claim.synced === false && <div className="route-msg warn" style={{ marginBottom: 10 }}>Last Monday write failed{claim.sync_error ? ` — ${claim.sync_error}` : ""}. Save again to retry.</div>}

      {/* editable fields */}
      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(150px, 1fr))", gap: 10 }}>
        <label style={fieldStyle}>{lbl("Stage")}
          <select className="filter" value={v("stage")} onChange={(e) => set("stage", e.target.value)}>{stageList.map((s) => <option key={s} value={s}>{titleCase(s)}</option>)}</select>
        </label>
        <label style={fieldStyle}>{lbl("Resolution")}
          <select className="filter" value={v("resolution")} onChange={(e) => set("resolution", e.target.value)}>{RESOLUTIONS.map((s) => <option key={s} value={s}>{s ? titleCase(s) : "—"}</option>)}</select>
        </label>
        <label style={fieldStyle}>{lbl("Photos")}
          <select className="filter" value={v("photos")} onChange={(e) => set("photos", e.target.value)}>{PHOTOS.map((s) => <option key={s} value={s}>{s ? titleCase(s) : "—"}</option>)}</select>
        </label>
        <label style={fieldStyle}>{lbl("Owner")}<input className="search" value={v("owner")} onChange={(e) => set("owner", e.target.value)} /></label>
        <label style={fieldStyle}>{lbl("Next action")}<input className="search" value={v("next_action")} onChange={(e) => set("next_action", e.target.value)} /></label>
        <label style={fieldStyle}>{lbl("Next action due")}<input className="search" type="date" value={String(v("next_action_due") || "").slice(0, 10)} onChange={(e) => set("next_action_due", e.target.value)} /></label>
        <label style={fieldStyle}>{lbl("Replacement ETD")}<input className="search" type="date" value={String(v("replacement_etd") || "").slice(0, 10)} onChange={(e) => set("replacement_etd", e.target.value)} /></label>
        <label style={fieldStyle}>{lbl("Decision needed")}<input className="search" value={v("decision_needed")} onChange={(e) => set("decision_needed", e.target.value)} /></label>
        <label style={fieldStyle}>{lbl("Refund £ (customer)")}<input className="search" type="number" step="0.01" value={v("refund_gbp")} onChange={(e) => set("refund_gbp", e.target.value)} /></label>
        <label style={fieldStyle}>{lbl("Extra cost £ (TSO)")}<input className="search" type="number" step="0.01" value={v("extra_cost_gbp")} onChange={(e) => set("extra_cost_gbp", e.target.value)} /></label>
        <label style={fieldStyle}>{lbl("Credit expected £")}<input className="search" type="number" step="0.01" value={v("credit_expected_gbp")} onChange={(e) => set("credit_expected_gbp", e.target.value)} /></label>
      </div>

      {isReturn && (
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(150px, 1fr))", gap: 10, marginTop: 10, paddingTop: 10, borderTop: "1px dashed rgba(127,127,127,0.25)" }}>
          <label style={fieldStyle}>{lbl("Return reason")}<input className="search" value={v("return_reason")} onChange={(e) => set("return_reason", e.target.value)} /></label>
          <label style={fieldStyle}>{lbl("Return to")}
            <select className="filter" value={v("return_to")} onChange={(e) => set("return_to", e.target.value)}>
              <option value="">—</option><option value="supplier">Supplier</option><option value="TSO">TSO (us)</option>
            </select>
          </label>
          <label style={fieldStyle}>{lbl("Unopened")}
            <select className="filter" value={v("unopened") === "" || v("unopened") == null ? "" : (v("unopened") ? "yes" : "no")} onChange={(e) => set("unopened", e.target.value === "" ? null : e.target.value === "yes")}>
              <option value="">—</option><option value="yes">Yes</option><option value="no">No</option>
            </select>
          </label>
          <label style={fieldStyle}>{lbl("Collection date")}<input className="search" type="date" value={String(v("collection_date") || "").slice(0, 10)} onChange={(e) => set("collection_date", e.target.value)} /></label>
          <label style={fieldStyle}>{lbl("Restocking fee £")}<input className="search" type="number" step="0.01" value={v("restocking_fee_gbp")} onChange={(e) => set("restocking_fee_gbp", e.target.value)} /></label>
          <label style={fieldStyle}>{lbl("Deductions £")}<input className="search" type="number" step="0.01" value={v("deductions_gbp")} onChange={(e) => set("deductions_gbp", e.target.value)} /></label>
        </div>
      )}

      {/* money summary */}
      <div style={{ display: "flex", gap: 14, flexWrap: "wrap", marginTop: 12, padding: "8px 12px", background: "rgba(127,127,127,0.05)", borderRadius: 9 }}>
        <span className="sub">Refund <b>{money(claim.refund_gbp)}</b></span>
        <span className="sub">Extra cost <b>{money(claim.extra_cost_gbp)}</b></span>
        <span className="sub">Credit expected <b>{money(claim.credit_expected_gbp)}</b></span>
        <span className="sub">Credit received <b>{money(claim.credit_received_gbp)}</b></span>
        <span className="sub">Net cost <b className={Number(claim.net_cost_gbp) > 0 ? "th-red" : ""}>{money(claim.net_cost_gbp)}</b></span>
        {claim.within_48h === false && <span className="th-red">reported &gt; 48h</span>}
      </div>

      {/* lines */}
      {(claim.lines || []).length > 0 && (
        <div style={{ marginTop: 12 }}>
          <div className="sub" style={{ marginBottom: 4 }}>Affected items</div>
          <div style={{ overflowX: "auto" }}>
            <table className="mini">
              <thead><tr><th>SKU</th><th>Item</th><th className="num">Ord</th><th className="num">Aff</th><th className="num">Sell</th><th className="num">Cost</th><th>Note</th></tr></thead>
              <tbody>
                {claim.lines.map((l) => (
                  <tr key={l.id}><td>{l.sku || "—"}</td><td className="sub">{l.product_title || "—"}</td><td className="num">{l.qty_ordered ?? "—"}</td><td className="num">{l.qty_affected ?? "—"}</td><td className="num">{money(l.unit_sell_gbp)}</td><td className="num">{money(l.unit_cost_gbp)}</td><td className="sub">{l.note || ""}</td></tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* credit links */}
      <div style={{ marginTop: 12 }}>
        <div className="sub" style={{ marginBottom: 4 }}>Supplier credits</div>
        {(claim.credit_links || []).length > 0 ? (
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginBottom: 6 }}>
            {claim.credit_links.map((cl) => (
              <span key={cl.id} className="pill grey" title={`${cl.matched_by} · ${fmtDT(cl.at)}`}>{cl.credit_note_no} · {money(cl.amount_gbp)}</span>
            ))}
          </div>
        ) : <div className="sub" style={{ marginBottom: 6 }}>None linked yet.</div>}
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
          <input className="search" style={{ maxWidth: 160 }} placeholder="Credit note no." value={credit.credit_note_no} onChange={(e) => setCredit((s) => ({ ...s, credit_note_no: e.target.value }))} />
          <span style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>£<input className="search" type="number" step="0.01" style={{ maxWidth: 110 }} placeholder="Amount" value={credit.amount_gbp} onChange={(e) => setCredit((s) => ({ ...s, amount_gbp: e.target.value }))} /></span>
          <button className="btn" onClick={linkCredit}>Link credit</button>
        </div>
      </div>

      {/* events */}
      <div style={{ marginTop: 12 }}>
        <div className="sub" style={{ marginBottom: 4 }}>History</div>
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center", marginBottom: 8 }}>
          <input className="search" style={{ flex: 1, minWidth: 180 }} placeholder="Add a note…" value={note} onChange={(e) => setNote(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter") addNote(); }} />
          <button className="btn ghost" onClick={addNote} disabled={!note.trim()}>Add note</button>
        </div>
        <div style={{ borderLeft: "2px solid rgba(127,127,127,0.25)", paddingLeft: 12, display: "flex", flexDirection: "column", gap: 6 }}>
          {(claim.events || []).map((ev) => (
            <div key={ev.id} style={{ fontSize: 12.5 }}>
              <span className="sub" style={{ whiteSpace: "nowrap" }}>{fmtDT(ev.at)}</span>
              <span className="pill grey" style={{ margin: "0 6px", fontSize: 10.5 }}>{titleCase(ev.kind)}</span>
              {ev.summary}{ev.actor ? <span className="sub"> · {ev.actor}</span> : null}
            </div>
          ))}
          {(claim.events || []).length === 0 && <span className="sub">No history yet.</span>}
        </div>
      </div>
    </div>
  );
}
