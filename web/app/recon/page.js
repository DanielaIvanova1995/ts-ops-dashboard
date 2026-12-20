"use client";

import { Fragment, useCallback, useEffect, useRef, useState } from "react";

const API = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";
const KEY_STORE = "th_access_key";
const PIN_STORE = "th_statements_pin";

function money(v) {
  const n = Number(v);
  return Number.isFinite(n) ? "£" + n.toLocaleString("en-GB", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : "—";
}
function round2(n) { return Math.round((Number(n) || 0) * 100) / 100; }

// In-app confirmation — replaces window.confirm(), which a browser can SUPPRESS ("Don't let this page
// create more dialogs"), silently making every confirm-gated button do nothing. This modal can't be
// blocked. uiConfirm(msg) -> Promise<boolean>; <ConfirmHost/> (mounted once in Recon) shows the popup.
let _confirmOpen = null;
function uiConfirm(message) {
  if (_confirmOpen) return _confirmOpen(message);
  const native = (typeof window !== "undefined") ? window["confirm"] : null;   // pre-mount fallback
  return Promise.resolve(native ? native.call(window, message) : true);
}
function ConfirmHost() {
  const [ask, setAsk] = useState(null);   // { message, resolve }
  useEffect(() => {
    _confirmOpen = (message) => new Promise((resolve) => setAsk({ message, resolve }));
    return () => { _confirmOpen = null; };
  }, []);
  if (!ask) return null;
  const close = (v) => { const r = ask.resolve; setAsk(null); r(v); };
  return (
    <div onClick={() => close(false)} style={{ position: "fixed", inset: 0, zIndex: 9999, background: "rgba(0,0,0,0.5)", display: "flex", alignItems: "center", justifyContent: "center", padding: 16 }}>
      <div onClick={(e) => e.stopPropagation()} role="dialog" aria-modal="true" style={{ background: "var(--card, #fff)", color: "var(--fg, #111)", border: "1px solid var(--line, #e5e5e5)", borderRadius: 12, padding: "18px 20px", maxWidth: 460, width: "100%", boxShadow: "0 12px 40px rgba(0,0,0,0.35)" }}>
        <div style={{ whiteSpace: "pre-wrap", lineHeight: 1.45, marginBottom: 16 }}>{ask.message}</div>
        <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
          <button className="btn" onClick={() => close(false)}>Cancel</button>
          <button className="btn primary" autoFocus onClick={() => close(true)}>OK</button>
        </div>
      </div>
    </div>
  );
}

// Overdue = invoice date is 2+ calendar months before this month (Daniela's pay-by-end-of-next-month
// rule). Computed live from the date so it's right even for older saved statements without the flag.
function isOverdue(dateStr) {
  const d = new Date(String(dateStr || "").slice(0, 10));
  if (isNaN(d.getTime())) return false;
  const now = new Date();
  return (now.getFullYear() - d.getFullYear()) * 12 + (now.getMonth() - d.getMonth()) >= 2;
}

function PayPanel({ r, jsonFetch, onNotice, onPaid }) {
  const lines = (r.pay_lines || [])
    .map((l) => ({ ...l, _od: l.overdue || isOverdue(l.inv_date) }))
    .sort((a, b) => {
      if (a._od !== b._od) return a._od ? -1 : 1;                 // overdue first
      return String(a.inv_date || "").localeCompare(String(b.inv_date || ""));  // then oldest
    });
  const overdueCount = lines.filter((l) => l._od).length;
  const [sel, setSel] = useState(() => new Set(lines.map((l) => l.bill_id)));
  const [credits, setCredits] = useState(() => r.credits || []);
  const [credSel, setCredSel] = useState(() => new Set((r.credits || []).map((_, i) => i).filter((i) => !(r.credits[i] || {}).applied)));
  const [ref, setRef] = useState("");
  const [banks, setBanks] = useState([]);
  const [bank, setBank] = useState("");
  const [bankErr, setBankErr] = useState("");
  const [bankLoading, setBankLoading] = useState(false);
  const [remitTo, setRemitTo] = useState("");
  const [paying, setPaying] = useState(false);
  const [remitting, setRemitting] = useState(false);

  useEffect(() => {
    setSel(new Set((r.pay_lines || []).map((l) => l.bill_id)));
    setCredits(r.credits || []);
    // default: select only credits NOT already used on a previous remittance
    setCredSel(new Set((r.credits || []).map((_, i) => i).filter((i) => !(r.credits[i] || {}).applied)));
  }, [r]);
  useEffect(() => {
    const sup = (r.vendor_name || r.supplier || "").split(" ")[0] || "REM";
    const d = new Date();
    const dd = String(d.getDate()).padStart(2, "0") + String(d.getMonth() + 1).padStart(2, "0") + String(d.getFullYear()).slice(-2);
    setRef(`${sup} B${dd}`);
  }, [r]);
  const loadBanks = useCallback(async () => {
    setBankLoading(true); setBankErr("");
    try {
      const res = await jsonFetch("/recon/bank-accounts");
      if (!res.ok) throw new Error(`API ${res.status}`);
      const d = await res.json();
      const accts = d.accounts || [];
      setBanks(accts);
      setBank((b) => b || accts[0]?.id || "");
      if (!accts.length) setBankErr("QuickBooks returned no bank accounts.");
    } catch (e) {
      if (String(e.message) !== "unauthorised") setBankErr("Couldn’t load bank accounts — " + String(e.message || e));
    } finally { setBankLoading(false); }
  }, [jsonFetch]);
  useEffect(() => { loadBanks(); }, [loadBanks]);

  if (!lines.length) return null;
  function toggle(id) { setSel((s) => { const n = new Set(s); n.has(id) ? n.delete(id) : n.add(id); return n; }); }
  const selLines = lines.filter((l) => sel.has(l.bill_id));
  const invTotal = round2(selLines.reduce((s, l) => s + (Number(l.amt) || 0), 0));
  const selCredits = credits.filter((_, i) => credSel.has(i));
  const creditTotal = round2(selCredits.reduce((s, c) => s + (Number(c.amount) || 0), 0));
  const net = round2(invTotal + creditTotal);
  function toggleCred(i) {
    if ((credits[i] || {}).applied) return;   // already used — must Undo first
    setCredSel((s) => { const n = new Set(s); n.has(i) ? n.delete(i) : n.add(i); return n; });
  }

  async function markCreditUsed(i) {
    const c = credits[i]; if (!c) return;
    try {
      const res = await jsonFetch("/recon/credit-apply", { method: "POST", body: JSON.stringify({ vendor_id: r.vendor_id, credits: [{ ref: c.ref, amount: c.amount, date: c.date }], remit_ref: "manual" }) });
      const d = await res.json();
      if (res.ok && d.ok) {
        setCredits((cs) => cs.map((x, j) => j === i ? { ...x, applied: true, remit_ref: "manual" } : x));
        setCredSel((s) => { const n = new Set(s); n.delete(i); return n; });
        onNotice({ kind: "ok", text: `Credit ${c.ref || ""} marked used — it won’t be offered again.` });
      } else onNotice({ kind: "warn", text: d.detail || "Couldn’t mark it used." });
    } catch (e) { if (String(e.message) !== "unauthorised") onNotice({ kind: "warn", text: String(e.message || e) }); }
  }

  async function undoCredit(i) {
    const c = credits[i]; if (!c) return;
    try {
      const res = await jsonFetch("/recon/credit-unapply", { method: "POST", body: JSON.stringify({ vendor_id: r.vendor_id, credits: [{ ref: c.ref, amount: c.amount, date: c.date }] }) });
      const d = await res.json();
      if (res.ok && d.ok) {
        setCredits((cs) => cs.map((x, j) => j === i ? { ...x, applied: false, applied_at: undefined, remit_ref: undefined } : x));
        setCredSel((s) => { const n = new Set(s); n.add(i); return n; });
        onNotice({ kind: "ok", text: `Credit ${c.ref || ""} put back in play.` });
      } else onNotice({ kind: "warn", text: d.detail || "Couldn’t undo it." });
    } catch (e) { if (String(e.message) !== "unauthorised") onNotice({ kind: "warn", text: String(e.message || e) }); }
  }

  async function markPaid() {
    if (!bank) { onNotice({ kind: "warn", text: "Choose a bank account to pay from." }); return; }
    if (!selLines.length) { onNotice({ kind: "warn", text: "Tick at least one invoice." }); return; }
    if (!await uiConfirm(`Record a £${invTotal.toFixed(2)} bill payment in QuickBooks, settling ${selLines.length} invoice(s), ref ${ref}? This marks them PAID in QuickBooks. You still move the money via the bank separately.`)) return;
    setPaying(true);
    try {
      const res = await jsonFetch("/recon/pay", { method: "POST", body: JSON.stringify({ vendor_id: r.vendor_id, supplier: r.vendor_name || r.supplier || "", bank_id: bank, ref, lines: selLines.map((l) => ({ bill_id: l.bill_id, amount: l.amt, inv: l.inv })), credits: selCredits.map((c) => ({ ref: c.ref, amount: c.amount, date: c.date })) }) });
      const d = await res.json();
      if (res.ok && d.ok) {
        const skips = [];
        if (d.skipped_paid) skips.push(`${d.skipped_paid} already paid in QuickBooks`);
        if (d.missing) skips.push(`${d.missing} no longer in QuickBooks`);
        const skipMsg = skips.length ? ` Skipped ${skips.join(" and ")}.` : "";
        const payAmt = round2((Number(d.total != null ? d.total : invTotal) || 0) + creditTotal);
        // Only NOW (paid in QuickBooks) are the netted credits recorded as used — untick them too.
        if (d.credits_applied) {
          const usedKeys = new Set(selCredits.map((c) => `${(c.ref || "").toLowerCase()}|${Math.abs(Number(c.amount) || 0).toFixed(2)}`));
          setCredits((cs) => cs.map((c) => usedKeys.has(`${(c.ref || "").toLowerCase()}|${Math.abs(Number(c.amount) || 0).toFixed(2)}`) ? { ...c, applied: true, remit_ref: ref } : c));
          setCredSel((s) => { const n = new Set(s); credits.forEach((c, i) => { if (usedKeys.has(`${(c.ref || "").toLowerCase()}|${Math.abs(Number(c.amount) || 0).toFixed(2)}`)) n.delete(i); }); return n; });
        }
        const credMsg = d.credits_applied ? ` ${d.credits_applied} credit(s) marked used.` : "";
        onNotice({ kind: skips.length ? "warn" : "ok", text: `Marked ${d.paid} paid in QuickBooks (ref ${d.ref}).${skipMsg} Pay £${payAmt.toFixed(2)} by bank.${credMsg}` });
        onPaid(selLines.map((l) => l.inv));
      }
      else onNotice({ kind: "warn", text: d.detail || "Couldn’t mark paid." });
    } catch (e) { if (String(e.message) !== "unauthorised") onNotice({ kind: "warn", text: String(e.message || e) }); }
    finally { setPaying(false); }
  }

  async function draftRemit() {
    if (!selLines.length && !selCredits.length) { onNotice({ kind: "warn", text: "Nothing selected for the remittance." }); return; }
    setRemitting(true);
    try {
      const res = await jsonFetch("/recon/remittance", { method: "POST", body: JSON.stringify({ supplier: r.vendor_name || r.supplier, vendor_id: r.vendor_id || "", ref, to_email: remitTo, total: net, inv_lines: selLines, credits: selCredits }) });
      const d = await res.json();
      if (res.ok && d.ok) {
        try {
          const bin = atob(d.pdf_b64); const arr = new Uint8Array(bin.length);
          for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
          const url = URL.createObjectURL(new Blob([arr], { type: "application/pdf" }));
          const a = document.createElement("a"); a.href = url; a.download = d.pdf_name; a.click(); URL.revokeObjectURL(url);
        } catch {}
        // Emailing does NOT consume credits — they stay in play until the payment is recorded in
        // QuickBooks (Mark paid). The PDF shows them netted off; the ticks are left as they are.
        onNotice({ kind: d.draft_link ? "warn" : "ok", text: (d.sent ? `Remittance emailed${d.to_email ? ` to ${d.to_email}` : ""} (saved to Sent). PDF downloaded.` : d.draft_link ? `Couldn’t send — remittance left as a draft in Accounts${d.to_email ? ` to ${d.to_email}` : ""}. PDF downloaded.` : `Remittance PDF downloaded.${remitTo ? " (couldn’t email it — send it manually)" : ""}`) });
      } else onNotice({ kind: "warn", text: d.detail || "Couldn’t build the remittance." });
    } catch (e) { if (String(e.message) !== "unauthorised") onNotice({ kind: "warn", text: String(e.message || e) }); }
    finally { setRemitting(false); }
  }

  return (
    <div className="paypanel">
      <div className="tool-label">Pay these — tick invoices, mark paid in QuickBooks, email the remittance{overdueCount ? <span className="pill red" style={{ marginLeft: 8 }}>{overdueCount} overdue</span> : null}</div>
      <div className="sel-ctl">
        <button type="button" className="btn ghost" onClick={() => setSel(new Set(lines.map((l) => l.bill_id)))}>Select all ({lines.length})</button>
        <button type="button" className="btn ghost" onClick={() => setSel(new Set(lines.filter((l) => l._od).map((l) => l.bill_id)))} disabled={!overdueCount}>Select overdue{overdueCount ? ` (${overdueCount})` : ""}</button>
        <button type="button" className="btn ghost" onClick={() => setSel(new Set())} disabled={!sel.size}>Clear</button>
        <span className="sub" style={{ marginLeft: "auto" }}>{selLines.length} of {lines.length} selected</span>
      </div>
      <table className="mini">
        <thead><tr>
          <th style={{ width: 24 }}><input type="checkbox" title="Select all / none"
            checked={lines.length > 0 && sel.size === lines.length}
            ref={(el) => { if (el) el.indeterminate = sel.size > 0 && sel.size < lines.length; }}
            onChange={() => setSel(sel.size === lines.length ? new Set() : new Set(lines.map((l) => l.bill_id)))} /></th>
          <th>Invoice</th><th>Inv date</th><th>Due</th><th className="num">Amount</th></tr></thead>
        <tbody>
          {lines.map((l) => (
            <tr key={l.bill_id} className={l._od ? "od" : ""}>
              <td><input type="checkbox" checked={sel.has(l.bill_id)} onChange={() => toggle(l.bill_id)} /></td>
              <td>{l.inv}{l._od ? <span className="pill red" style={{ marginLeft: 6 }}>overdue</span> : null}</td>
              <td className="sub">{l.inv_date || "—"}</td>
              <td className="sub">{l.due_date || "—"}</td>
              <td className="num">{money(l.amt)}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {credits.length ? (
        <div style={{ marginTop: 10 }}>
          <div className="tool-label">Credit notes — tick the ones to apply</div>
          <table className="mini">
            <thead><tr>
              <th style={{ width: 24 }}><input type="checkbox" title="Select all / none"
                checked={(() => { const s2 = credits.map((_, i) => i).filter((i) => !credits[i].applied); return s2.length > 0 && s2.every((i) => credSel.has(i)); })()}
                ref={(el) => { if (el) { const s2 = credits.map((_, i) => i).filter((i) => !credits[i].applied); const n = s2.filter((i) => credSel.has(i)).length; el.indeterminate = n > 0 && n < s2.length; } }}
                onChange={() => { const s2 = credits.map((_, i) => i).filter((i) => !credits[i].applied); const all = s2.length > 0 && s2.every((i) => credSel.has(i)); setCredSel(all ? new Set() : new Set(s2)); }} /></th>
              <th>Credit</th><th>Date</th><th className="num">Amount</th><th></th></tr></thead>
            <tbody>
              {credits.map((c, i) => (
                <tr key={i} style={c.applied ? { opacity: 0.6 } : undefined}>
                  <td><input type="checkbox" checked={credSel.has(i)} disabled={!!c.applied} onChange={() => toggleCred(i)} /></td>
                  <td>{c.ref || "credit"}</td>
                  <td className="sub">{c.date || "—"}</td>
                  <td className="num">{money(c.amount)}</td>
                  <td>{c.applied
                    ? <span className="sub">already used{c.remit_ref ? ` · ${c.remit_ref}` : ""}{c.applied_at ? ` · ${c.applied_at}` : ""} <button className="linkish" onClick={() => undoCredit(i)} title="Put this credit back in play">undo</button></span>
                    : <button className="linkish" onClick={() => markCreditUsed(i)} title="Mark this credit as already used so it won’t be offered again">mark used</button>}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {creditTotal ? <div className="sub" style={{ marginTop: 4 }}>Selected credits net off: {money(creditTotal)}</div> : null}
        </div>
      ) : null}
      <div className="kv big" style={{ maxWidth: 280 }}><span>Net to pay</span><b>{money(net)}</b></div>
      <div className="pay-ctl">
        <input className="search" style={{ maxWidth: 220, flex: "none" }} value={ref} onChange={(e) => setRef(e.target.value)} placeholder="Reference" />
        <select className="filter" value={bank} onChange={(e) => setBank(e.target.value)}>
          {banks.length ? banks.map((b) => <option key={b.id} value={b.id}>{b.name}</option>)
            : <option value="">{bankLoading ? "loading banks…" : "(no bank accounts)"}</option>}
        </select>
        {!banks.length && <button className="btn ghost" onClick={loadBanks} disabled={bankLoading}>{bankLoading ? "…" : "Reload banks"}</button>}
        <button className="btn primary" onClick={markPaid} disabled={paying}>{paying ? "…" : `Mark ${selLines.length} paid in QuickBooks`}</button>
      </div>
      {bankErr ? <div className="route-msg warn" style={{ marginTop: 6 }}>{bankErr} <button className="linkish" onClick={loadBanks}>retry</button></div> : null}
      <div className="pay-ctl">
        <input className="search" style={{ maxWidth: 300, flex: "none" }} value={remitTo} onChange={(e) => setRemitTo(e.target.value)} placeholder="Supplier accounts email (for the remittance)" />
        <button className="btn" onClick={draftRemit} disabled={remitting}>{remitting ? "…" : "Email remittance"}</button>
      </div>
      <div className="sub" style={{ marginTop: 6 }}>Credit notes aren’t written to QuickBooks (no API) — apply them against the bill in QuickBooks by hand. They’re only marked “used” here when you Mark paid in QuickBooks, so emailing a remittance leaves them in play. The remittance is emailed direct to the supplier (saved to Sent); you still get the PDF.</div>
    </div>
  );
}

function MissingPanel({ r, jsonFetch, onNotice }) {
  // Invoices on the statement that we hold NO record of anywhere — not in QuickBooks AND not on
  // Monday. These are the only ones to ask the supplier to send copies of. An invoice that IS on
  // Monday (has a Monday stage) but not yet in QB just needs approving, so it's excluded here.
  const missing = (r.rows || [])
    .map((raw) => ({
      invoice: raw.invoice || raw.inv || "",
      order: raw.order_no || raw.order || raw.order_ref || "",
      inv_date: raw.inv_date || raw.date || "",
      amount: raw.amount != null ? raw.amount : raw.amt,
      status: raw.status || "",
      monday_status: raw.monday_status || "",
    }))
    .filter((x) => x.status === "missing" && x.invoice && !x.monday_status);
  const [sel, setSel] = useState(() => new Set(missing.map((_, i) => i)));
  const [email, setEmail] = useState("");
  const [drafting, setDrafting] = useState(false);
  const [preview, setPreview] = useState(null);
  useEffect(() => { setSel(new Set(missing.map((_, i) => i))); setPreview(null); }, [r]);  // eslint-disable-line react-hooks/exhaustive-deps
  if (!missing.length) return null;
  function toggle(i) { setSel((s) => { const n = new Set(s); n.has(i) ? n.delete(i) : n.add(i); return n; }); }
  const chosen = missing.filter((_, i) => sel.has(i));
  const total = round2(chosen.reduce((s, x) => s + (Number(x.amount) || 0), 0));

  async function draft() {
    if (!chosen.length) { onNotice({ kind: "warn", text: "Tick at least one invoice to request." }); return; }
    setDrafting(true);
    try {
      const res = await jsonFetch("/recon/query-missing", { method: "POST", body: JSON.stringify({
        supplier: r.vendor_name || r.supplier, to_email: email.trim(), statement_date: r.statement_date || "",
        lines: chosen.map((x) => ({ invoice: x.invoice, inv_date: x.inv_date, amount: x.amount, order: x.order })),
      }) });
      const d = await res.json();
      if (res.ok && d.ok) {
        setPreview(d.body);
        if (d.draft_link) onNotice({ kind: "ok", text: `Drafted in Outlook${d.to_email ? ` to ${d.to_email}` : ""} — review & send it there.` });
        else {
          try { await navigator.clipboard.writeText(`Subject: ${d.subject}\n\n${d.body}`); onNotice({ kind: "ok", text: "Email copied to clipboard — paste into Outlook. (Add a recipient email and re-draft to create it in Outlook automatically.)" }); }
          catch { onNotice({ kind: "ok", text: "Email ready below to copy. (Add a recipient email to draft it in Outlook automatically.)" }); }
        }
      } else onNotice({ kind: "warn", text: d.detail || "Couldn’t draft the email." });
    } catch (e) { if (String(e.message) !== "unauthorised") onNotice({ kind: "warn", text: String(e.message || e) }); }
    finally { setDrafting(false); }
  }

  return (
    <div className="paypanel" style={{ marginTop: 14 }}>
      <div className="tool-label">Not in our records — request copies from {r.vendor_name || r.supplier}’s accounts team <span className="pill red" style={{ marginLeft: 8 }}>{missing.length}</span></div>
      <div className="sel-ctl">
        <button type="button" className="btn ghost" onClick={() => setSel(new Set(missing.map((_, i) => i)))}>Select all ({missing.length})</button>
        <button type="button" className="btn ghost" onClick={() => setSel(new Set())} disabled={!sel.size}>Clear</button>
        <span className="sub" style={{ marginLeft: "auto" }}>{chosen.length} selected · {money(total)}</span>
      </div>
      <table className="mini">
        <thead><tr>
          <th style={{ width: 24 }}><input type="checkbox" title="Select all / none"
            checked={missing.length > 0 && sel.size === missing.length}
            ref={(el) => { if (el) el.indeterminate = sel.size > 0 && sel.size < missing.length; }}
            onChange={() => setSel(sel.size === missing.length ? new Set() : new Set(missing.map((_, i) => i)))} /></th>
          <th>Invoice</th><th>Order</th><th>Date</th><th className="num">Amount</th></tr></thead>
        <tbody>
          {missing.map((x, i) => (
            <tr key={i}>
              <td><input type="checkbox" checked={sel.has(i)} onChange={() => toggle(i)} /></td>
              <td>{x.invoice}</td>
              <td className="sub">{x.order || "—"}</td>
              <td className="sub">{x.inv_date || "—"}</td>
              <td className="num">{money(x.amount)}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <div className="pay-ctl" style={{ marginTop: 8 }}>
        <input className="search" style={{ maxWidth: 320, flex: "none" }} value={email} onChange={(e) => setEmail(e.target.value)} placeholder="Supplier accounts email (to draft the request)" />
        <button className="btn primary" onClick={draft} disabled={drafting}>{drafting ? "…" : `Draft request for ${chosen.length} invoice${chosen.length === 1 ? "" : "s"}`}</button>
      </div>
      <div className="sub" style={{ marginTop: 6 }}>Drafts an email in Outlook (Accounts) asking them to send copies — nothing is sent until you review it. No email to hand? Leave it blank and the request is copied to your clipboard to paste in.</div>
      {preview ? <pre style={{ marginTop: 10, whiteSpace: "pre-wrap", fontSize: 12.5, background: "rgba(127,127,127,0.06)", border: "1px solid rgba(127,127,127,0.2)", borderRadius: 8, padding: "10px 12px", fontFamily: "inherit" }}>{preview}</pre> : null}
    </div>
  );
}

function statusPill(s) {
  if (s === "paid") return { cls: "green", label: "Paid" };
  if (s === "ready") return { cls: "amber", label: "Ready to pay" };
  if (s === "missing") return { cls: "red", label: "Not in QuickBooks" };
  return { cls: "grey", label: s || "—" };
}

// The Monday stage as a pill — a Discrepancy is shown loud in red so it's obvious this invoice is
// flagged/queried, not just sitting in Needs Review.
function mondayStagePill(s) {
  const v = (s || "").trim();
  if (!v) return <span className="sub">—</span>;
  if (/discrepan/i.test(v)) {
    return <span className="pill red" style={{ fontWeight: 700 }} title="Flagged as a Discrepancy on Monday — queried with the supplier, do not pay yet">⚠ Discrepancy</span>;
  }
  const low = v.toLowerCase();
  const cls = low.includes("approved") || low.includes("paid") ? "green"
            : low.includes("review") ? "amber" : "grey";
  return <span className={`pill ${cls}`}>{v}</span>;
}

// Notes & follow-ups for the open statement, plus the "paying / holding" supplier email. Fully
// self-contained: every hook is declared at the top in order, and the one useCallback (loadNotes)
// is defined ABOVE the effect that lists it as a dependency — the earlier version crashed because a
// callback was referenced in an effect's deps before it was initialised (TDZ). Backend:
// GET /recon/notes?vendor_id=, POST /recon/note, POST /recon/discrepancy-email.
function ReconNotesPanel({ r, jsonFetch, onNotice }) {
  const vendorId = String((r && (r.vendor_id || r.vid)) || "");
  const supplierName = (r && (r.vendor_name || r.supplier)) || "";
  const rows = ((r && r.rows) || [])
    .map((raw) => ({
      invoice: raw.invoice || raw.inv || "",
      order: raw.order_no || raw.order || raw.order_ref || "",
      inv_date: raw.inv_date || raw.date || "",
      amount: raw.amount != null ? raw.amount : raw.amt,
      status: raw.status || "",
      monday_status: raw.monday_status || "",
      overdue: raw.overdue || isOverdue(raw.inv_date || raw.date),
    }))
    .filter((x) => x.invoice);

  const [notes, setNotes] = useState({});          // {invoice: {note, on_monday, at}}
  const [drafts, setDrafts] = useState({});        // {invoice: text being edited}
  const [savingInv, setSavingInv] = useState("");  // invoice currently saving
  const [showAllNotes, setShowAllNotes] = useState(false);
  const [open, setOpen] = useState(false);         // whole panel collapsed by default
  const [payState, setPayState] = useState({});    // {invoice: "pay"|"hold"|"none"}
  const [holdReason, setHoldReason] = useState({});// {invoice: reason text}
  const [scope, setScope] = useState("all");       // "overdue" | "all" (which held invoices to include)
  const [email, setEmail] = useState("");
  const [drafting, setDrafting] = useState(false);
  const [preview, setPreview] = useState(null);

  const loadNotes = useCallback(async () => {
    if (!vendorId) return;
    try {
      const res = await jsonFetch(`/recon/notes?vendor_id=${encodeURIComponent(vendorId)}`);
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.ok) setNotes(d.notes || {});
    } catch (e) { /* locked / network — leave notes empty */ }
  }, [vendorId, jsonFetch]);

  useEffect(() => { loadNotes(); setPreview(null); }, [loadNotes]);

  // Seed the pay/hold choice from each line: Monday discrepancies default to HOLD, ready/paid to PAY.
  useEffect(() => {
    const init = {};
    ((r && r.rows) || []).forEach((raw) => {
      const inv = raw.invoice || raw.inv || ""; if (!inv) return;
      const ms = raw.monday_status || "";
      const status = raw.status || "";
      init[inv] = /discrep/i.test(ms) ? "hold" : (status === "ready" || status === "paid" ? "pay" : "none");
    });
    setPayState(init);
  }, [r]);

  // When saved notes arrive, pre-fill the hold reason from the note (don't clobber anything typed).
  useEffect(() => {
    setHoldReason((prev) => {
      const next = { ...prev };
      Object.keys(notes || {}).forEach((inv) => { if (notes[inv] && notes[inv].note && !next[inv]) next[inv] = notes[inv].note; });
      return next;
    });
  }, [notes]);

  // A short "what's on Monday / QB now" snapshot stored alongside the note.
  function snap(row) {
    const bits = [];
    if (row.monday_status) bits.push(row.monday_status);
    const sl = statusPill(row.status).label;
    if (sl && sl !== "—") bits.push("QB: " + sl);
    return bits.join(" · ");
  }

  async function saveNote(invoice) {
    const row = rows.find((x) => x.invoice === invoice);
    const note = ((drafts[invoice] != null ? drafts[invoice] : (notes[invoice] && notes[invoice].note) || "")).trim();
    setSavingInv(invoice);
    try {
      const res = await jsonFetch("/recon/note", { method: "POST", body: JSON.stringify({
        vendor_id: vendorId, invoice_no: invoice, note, on_monday: row ? snap(row) : "" }) });
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.ok) {
        setNotes(d.notes || {});
        setDrafts((x) => { const n = { ...x }; delete n[invoice]; return n; });
        onNotice({ kind: "ok", text: note ? `Note saved for ${invoice}.` : `Note cleared for ${invoice}.` });
      } else onNotice({ kind: "warn", text: d.detail || "Couldn’t save the note." });
    } catch (e) { if (String(e.message) !== "locked") onNotice({ kind: "warn", text: String(e.message || e) }); }
    finally { setSavingInv(""); }
  }

  async function draftPaymentUpdate() {
    const paying = rows.filter((x) => payState[x.invoice] === "pay")
      .map((x) => ({ invoice: x.invoice, amount: x.amount, date: x.inv_date }));
    let holdRows = rows.filter((x) => payState[x.invoice] === "hold");
    if (scope === "overdue") holdRows = holdRows.filter((x) => x.overdue);
    const holding = holdRows.map((x) => ({ invoice: x.invoice, amount: x.amount, date: x.inv_date, reason: (holdReason[x.invoice] || "").trim() }));
    if (!paying.length && !holding.length) { onNotice({ kind: "warn", text: "Tick at least one invoice to pay or hold." }); return; }
    setDrafting(true);
    try {
      const res = await jsonFetch("/recon/discrepancy-email", { method: "POST", body: JSON.stringify({
        supplier: supplierName, vendor_id: vendorId, to_email: email.trim(),
        statement_date: (r && r.statement_date) || "", paying, holding }) });
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.ok) {
        setPreview(d.body);
        if (d.draft_link) onNotice({ kind: "ok", text: `Drafted in Accounts${d.to_email ? ` to ${d.to_email}` : ""} — review & send it there.` });
        else {
          try { await navigator.clipboard.writeText(`Subject: ${d.subject}\n\n${d.body}`); onNotice({ kind: "ok", text: "Email copied to clipboard — paste into Outlook. (Add a recipient email and re-draft to create it in Accounts automatically.)" }); }
          catch { onNotice({ kind: "ok", text: "Email ready below to copy. (Add a recipient email to draft it in Accounts automatically.)" }); }
        }
      } else onNotice({ kind: "warn", text: d.detail || "Couldn’t build the email." });
    } catch (e) { if (String(e.message) !== "locked") onNotice({ kind: "warn", text: String(e.message || e) }); }
    finally { setDrafting(false); }
  }

  if (!rows.length) return null;
  const attention = rows.filter((x) => /discrep/i.test(x.monday_status) || x.status === "missing" || notes[x.invoice]);
  const noteRows = showAllNotes ? rows : attention;
  const noteCount = Object.keys(notes || {}).length;
  const payCount = rows.filter((x) => payState[x.invoice] === "pay").length;
  const holdCount = rows.filter((x) => payState[x.invoice] === "hold" && (scope === "all" || x.overdue)).length;
  const setChoice = (inv, v) => setPayState((s) => ({ ...s, [inv]: s[inv] === v ? "none" : v }));

  return (
    <div className="paypanel" style={{ marginTop: 14 }}>
      <div className="tool-label" style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer" }} onClick={() => setOpen((v) => !v)}>
        <span>{open ? "▾" : "▸"} 📝 Notes &amp; follow-ups</span>
        {noteCount ? <span className="pill grey">{noteCount} note{noteCount === 1 ? "" : "s"}</span> : null}
        {attention.length ? <span className="pill amber">{attention.length} to review</span> : null}
      </div>
      {open && (
        <>
          <div className="sub" style={{ margin: "2px 0 8px" }}>
            Jot a follow-up against any invoice (why it’s queried, what the supplier said, what’s on Monday). Notes are shared and stick across sessions.
            {attention.length < rows.length ? <> <button className="linkish" onClick={() => setShowAllNotes((v) => !v)}>{showAllNotes ? "show only flagged/missing" : `show all ${rows.length} invoices`}</button></> : null}
          </div>
          <table className="mini">
            <thead><tr><th>Invoice</th><th>On Monday / QB</th><th>Follow-up note</th><th style={{ width: 70 }}></th></tr></thead>
            <tbody>
              {noteRows.map((x) => {
                const saved = notes[x.invoice];
                const val = drafts[x.invoice] != null ? drafts[x.invoice] : (saved && saved.note) || "";
                const disc = /discrep/i.test(x.monday_status);
                return (
                  <tr key={x.invoice} className={disc ? "od" : ""}>
                    <td className="ono">{x.invoice}{disc ? <span className="pill red" style={{ marginLeft: 6 }}>discrepancy</span> : null}{x.overdue ? <span className="pill red" style={{ marginLeft: 6 }}>overdue</span> : null}</td>
                    <td className="sub">{snap(x) || "—"}{saved && saved.on_monday && saved.on_monday !== snap(x) ? <div className="sub" style={{ fontSize: 11, opacity: 0.8 }}>was: {saved.on_monday}</div> : null}</td>
                    <td>
                      <textarea className="search" rows={2} style={{ width: "100%", resize: "vertical", minHeight: 34 }} value={val}
                        placeholder="e.g. queried 02/12 — awaiting credit note for short delivery"
                        onChange={(e) => setDrafts((d) => ({ ...d, [x.invoice]: e.target.value }))} />
                      {saved && saved.at ? <div className="sub" style={{ fontSize: 11 }}>saved {String(saved.at).slice(0, 16).replace("T", " ")}</div> : null}
                    </td>
                    <td><button className="btn ghost" onClick={() => saveNote(x.invoice)} disabled={savingInv === x.invoice}>{savingInv === x.invoice ? "…" : "Save"}</button></td>
                  </tr>
                );
              })}
              {!noteRows.length && <tr><td colSpan={4} className="sub">Nothing flagged — use “show all invoices” to note against any line.</td></tr>}
            </tbody>
          </table>

          <div className="tool-label" style={{ marginTop: 16 }}>✉ Payment update to {supplierName || "the supplier"} — what we’re paying vs holding</div>
          <div className="sub" style={{ marginBottom: 8 }}>
            Tick each invoice as <b>Pay now</b> or <b>Hold</b> (held ones carry the reason), then draft one email so they know why some are settled and others aren’t. Nothing is sent — it lands in Accounts’ Drafts.
          </div>
          <div className="sel-ctl">
            <label className="sub" style={{ display: "flex", alignItems: "center", gap: 6 }}>Held invoices to include:
              <select className="filter" style={{ maxWidth: 150, flex: "none" }} value={scope} onChange={(e) => setScope(e.target.value)}>
                <option value="all">All held</option>
                <option value="overdue">Overdue only</option>
              </select>
            </label>
            <span className="sub" style={{ marginLeft: "auto" }}>{payCount} paying · {holdCount} holding</span>
          </div>
          <table className="mini">
            <thead><tr><th>Invoice</th><th>Date</th><th className="num">Amount</th><th style={{ width: 150 }}>Choice</th><th>Reason (if held)</th></tr></thead>
            <tbody>
              {rows.map((x) => {
                const choice = payState[x.invoice] || "none";
                return (
                  <tr key={x.invoice} className={choice === "hold" && (scope === "all" || x.overdue) ? "od" : ""}>
                    <td className="ono">{x.invoice}{x.overdue ? <span className="pill red" style={{ marginLeft: 6 }}>overdue</span> : null}</td>
                    <td className="sub">{x.inv_date || "—"}</td>
                    <td className="num">{money(x.amount)}</td>
                    <td style={{ whiteSpace: "nowrap" }}>
                      <button type="button" className={`btn ghost${choice === "pay" ? " primary" : ""}`} style={{ padding: "2px 8px", fontSize: 12 }} onClick={() => setChoice(x.invoice, "pay")}>Pay</button>
                      <button type="button" className={`btn ghost${choice === "hold" ? " primary" : ""}`} style={{ padding: "2px 8px", fontSize: 12, marginLeft: 4 }} onClick={() => setChoice(x.invoice, "hold")}>Hold</button>
                    </td>
                    <td>{choice === "hold" ? <input className="search" style={{ width: "100%" }} value={holdReason[x.invoice] || ""} placeholder="why it’s on hold (shown to supplier)" onChange={(e) => setHoldReason((h) => ({ ...h, [x.invoice]: e.target.value }))} /> : <span className="sub">—</span>}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          <div className="pay-ctl" style={{ marginTop: 8 }}>
            <input className="search" style={{ maxWidth: 320, flex: "none" }} value={email} onChange={(e) => setEmail(e.target.value)} placeholder="Supplier accounts email (to draft the update)" />
            <button className="btn primary" onClick={draftPaymentUpdate} disabled={drafting}>{drafting ? "…" : "Draft payment update"}</button>
          </div>
          {preview ? <pre style={{ marginTop: 10, whiteSpace: "pre-wrap", fontSize: 12.5, background: "rgba(127,127,127,0.06)", border: "1px solid rgba(127,127,127,0.2)", borderRadius: 8, padding: "10px 12px", fontFamily: "inherit" }}>{preview}</pre> : null}
        </>
      )}
    </div>
  );
}

function AutoReconcilePanel({ jsonFetch, onNotice }) {
  const [status, setStatus] = useState(null);     // { status:{...}, auto_enabled, interval_min, folder }
  const [cov, setCov] = useState(null);           // { saved:[...], suppliers:[...] }
  const [running, setRunning] = useState(false);
  const [showMissing, setShowMissing] = useState(false);

  const loadStatus = useCallback(async () => {
    try { const r = await jsonFetch("/recon/auto-status"); if (r.ok) setStatus(await r.json()); } catch {}
  }, [jsonFetch]);
  const loadCov = useCallback(async () => {
    try { const r = await jsonFetch("/recon/coverage"); if (r.ok) setCov(await r.json()); } catch {}
  }, [jsonFetch]);
  useEffect(() => { loadStatus(); loadCov(); }, [loadStatus, loadCov]);

  // While a run is in progress (this tab, the daily job, or another session), keep refreshing the
  // status every few seconds so the list of reconciled suppliers grows live. A "running" status
  // whose timestamp is >12 min old is treated as a crashed/stale run, not active — stop polling it.
  useEffect(() => {
    const s = status?.status || {};
    const ageMin = s.at ? (Date.now() - new Date(s.at).getTime()) / 60000 : 999;
    if (!(s.running && ageMin < 12)) return;
    const t = setInterval(() => { loadStatus(); }, 3000);
    return () => clearInterval(t);
  }, [status?.status?.running, status?.status?.at, loadStatus]);

  // When a run finishes (running flips off), refresh the saved/coverage list so the new ones show.
  useEffect(() => {
    if (status && status.status && status.status.running === false) loadCov();
  }, [status?.status?.running, loadCov]);

  async function runNow() {
    setRunning(true);
    try {
      const r = await jsonFetch("/recon/auto-run", { method: "POST" });
      const d = await r.json();
      if (!(r.ok && d.started)) { onNotice({ kind: "warn", text: "Couldn’t start the run." }); setRunning(false); return; }
      onNotice({ kind: "ok", text: "Reconciling the whole folder in the background — this can take a few minutes." });
      let tries = 0;
      const poll = async () => {
        tries++;
        try {
          const sr = await jsonFetch("/recon/auto-status"); const sd = await sr.json();
          setStatus(sd);
          if (sd.status?.running && tries < 150) { setTimeout(poll, 4000); return; }
          setRunning(false); loadCov();
          const s = sd.status || {};
          onNotice(s.error
            ? { kind: "warn", text: `Reconcile finished with an error: ${s.error}` }
            : { kind: "ok", text: `Reconcile finished — ${s.reconciled ?? 0} reconciled${s.failed ? `, ${s.failed} failed` : ""}${s.need_vendor ? `, ${s.need_vendor} need a QuickBooks vendor` : ""}${s.skipped ? `, ${s.skipped} already done` : ""}.` });
        } catch { setRunning(false); }
      };
      setTimeout(poll, 3500);
    } catch (e) { if (String(e.message) !== "unauthorised") onNotice({ kind: "warn", text: String(e.message || e) }); setRunning(false); }
  }

  const st = status?.status || {};
  const norm = (s) => (s || "").toLowerCase().replace(/[^a-z0-9]/g, "");
  const savedNames = (cov?.saved || []).map((x) => norm(x.supplier)).filter(Boolean);
  const covered = (sup) => {
    const n = norm(sup); if (!n) return false;
    const w = n.slice(0, Math.min(5, n.length));
    return savedNames.some((sn) => sn && (sn.includes(w) || n.includes(sn.slice(0, 5))));
  };
  const _exclNames = new Set((cov?.excluded || []).map((e) => String(e.name || "").toLowerCase().replace(/[^a-z0-9]/g, "")).filter(Boolean));
  const missing = (cov?.suppliers || []).filter((s) => !covered(s) && !_exclNames.has(String(s).toLowerCase().replace(/[^a-z0-9]/g, ""))).sort((a, b) => String(a).localeCompare(String(b)));
  const stale = (cov?.saved || []).filter((x) => x.stale);

  async function chase(supplier, reason, lastDate) {
    const email = (cov?.emails || {})[norm(supplier)] || "";
    const msg = email
      ? `Email a statement request to ${supplier} at ${email} now? It sends straight from Accounts (saved to Sent).`
      : `Statement request for ${supplier}? No email is on file, so there's nothing to send to — add an accounts email first.`;
    if (!await uiConfirm(msg)) return;
    try {
      const res = await jsonFetch("/recon/chase-statement", { method: "POST", body: JSON.stringify({ supplier, email, reason, last_date: lastDate || "" }) });
      const d = await res.json();
      if (res.ok && d.ok) onNotice({ kind: d.sent ? "ok" : "warn", text: d.sent ? `Statement request emailed to ${d.email || supplier} (saved to Sent).` : d.draft_link ? `Couldn’t send — left a draft in Accounts for ${d.email || supplier}.` : `No email on file — add an accounts email to send the request.` });
      else onNotice({ kind: "warn", text: d.detail || "Couldn’t send it." });
    } catch (e) { if (String(e.message) !== "unauthorised") onNotice({ kind: "warn", text: String(e.message || e) }); }
  }

  return (
    <div className="card" style={{ padding: "12px 16px", marginBottom: 12 }}>
      <div style={{ display: "flex", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
        <div style={{ fontWeight: 700 }}>Auto-reconcile</div>
        <span className="sub" style={{ flex: 1, minWidth: 180 }}>
          Scans the <b>Statements</b> folder in accounts@, reconciles each, keeps the latest per supplier.
          {status ? <> Runs automatically {status.interval_min >= 1440 ? "once a day" : `every ${Math.round((status.interval_min || 1440) / 60)}h`}{status.auto_enabled === false ? " (off)" : ""}.</> : null}
        </span>
        <button className="btn primary" onClick={runNow} disabled={running}>{running ? "Reconciling…" : "Reconcile all now"}</button>
      </div>
      {(st.at || st.running || running) && (() => {
        const ageMin = st.at ? (Date.now() - new Date(st.at).getTime()) / 60000 : 999;
        const activeRun = running || (st.running && ageMin < 12);
        const stuckRun = st.running && ageMin >= 12 && !running;
        return (
        <div style={{ marginTop: 8 }}>
          <div className="sub">
            {activeRun
              ? <>⏳ Reconciling… <b>{st.done ?? 0}{st.total ? ` of ${st.total}` : ""}</b> done · {st.reconciled ?? 0} reconciled{st.need_vendor ? `, ${st.need_vendor} need a vendor` : ""}{st.failed ? `, ${st.failed} failed` : ""}</>
              : stuckRun
                ? <>⚠ A previous run didn’t finish (it got {st.reconciled ?? 0}). Hit <b>Reconcile all now</b> to restart — the done ones are saved.</>
                : <>Last run {String(st.at || "").slice(0, 16).replace("T", " ")}: <b>{st.reconciled ?? 0}</b> reconciled{st.need_vendor ? `, ${st.need_vendor} need a vendor` : ""}{st.failed ? `, ${st.failed} failed` : ""}{st.skipped ? `, ${st.skipped} already done` : ""}.</>}
          </div>
          {st.error ? <div className="route-msg warn" style={{ marginTop: 6 }}>{st.error}</div> : null}
          {(st.items || []).length > 0 && (
            <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginTop: 8 }}>
              {(st.items || []).map((it, i) => (
                <span key={i} className={`pill ${it.status === "reconciled" ? "green" : it.status === "need_vendor" ? "amber" : "red"}`} title={it.detail || ""}>
                  {it.supplier || it.subject || "statement"}
                  {it.status === "reconciled" && it.to_pay ? ` · ${money(it.to_pay)}` : ""}
                  {it.status === "need_vendor" ? " · needs vendor" : it.status !== "reconciled" ? ` · ${it.status || "failed"}` : ""}
                </span>
              ))}
            </div>
          )}
        </div>
        );
      })()}
      {cov && typeof cov.folder_waiting === "number" && cov.folder_waiting > 0 && (
        <div className="route-msg ok" style={{ marginTop: 8 }}>
          📥 <b>{cov.folder_waiting}</b> statement{cov.folder_waiting === 1 ? "" : "s"} waiting in the folder — hit <b>Reconcile all now</b> to process {cov.folder_waiting === 1 ? "it" : "them"}.
        </div>
      )}
      {cov && (
        <div style={{ marginTop: 10 }}>
          <div className="sub">
            <b>{(cov.saved || []).length}</b> supplier{(cov.saved || []).length === 1 ? "" : "s"} reconciled
            {stale.length ? <> · <span className="pill amber">{stale.length} stale (&gt;35 days)</span></> : null}
            {missing.length ? <> · <button className="linkish" onClick={() => setShowMissing(!showMissing)}>{missing.length} with no statement yet {showMissing ? "▾" : "▸"}</button></> : null}
          </div>
          {(cov.saved || []).length > 0 && (
            <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginTop: 6 }}>
              {[...(cov.saved || [])].sort((a, b) => String(a.supplier || "").localeCompare(String(b.supplier || ""))).map((s, i) => (
                <span key={i} className={`pill ${s.stale ? "amber" : "green"}`} title={`saved ${s.saved_at || "?"}${s.to_pay ? ` · ${money(s.to_pay)} ready` : ""}`}>{s.supplier}{s.stale ? " ⏱" : ""}</span>
              ))}
            </div>
          )}
          {stale.length > 0 && (
            <div style={{ marginTop: 10 }}>
              <div className="sub" style={{ marginBottom: 4 }}>Last statement over 35 days old — chase a fresh one:</div>
              <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
                {[...stale].sort((a, b) => String(a.supplier || "").localeCompare(String(b.supplier || ""))).map((s, i) => (
                  <span key={i} className="pill amber">{s.supplier} ⏱<button className="linkish" style={{ marginLeft: 6 }} onClick={() => chase(s.supplier, "stale", s.statement_date || s.saved_at)} title="Email a request for their latest statement (sends now, saved to Sent)">✉ chase</button></span>
                ))}
              </div>
            </div>
          )}
          {showMissing && missing.length > 0 && (
            <div style={{ marginTop: 8 }}>
              <div className="sub" style={{ marginBottom: 4 }}>No statement reconciled yet — chase, or drop one in the folder:</div>
              <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
                {missing.map((s, i) => (
                  <span key={i} className="pill grey">{s}<button className="linkish" style={{ marginLeft: 6 }} onClick={() => chase(s, "missing")} title="Email a request for their latest statement (sends now, saved to Sent)">✉ chase</button></span>
                ))}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

// Payment-plan settings: the default weekly amount + per-supplier threshold (how much to pay in one
// run) and cadence (weekly tops up to the threshold; monthly only covers what's actually due/overdue).
function PayPlanSettings({ jsonFetch, vendors, onSaved, onNotice }) {
  const [def_, setDef] = useState(5000);
  const [rows, setRows] = useState([]);           // [{name, threshold, cadence}]
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [pick, setPick] = useState("");

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const res = await jsonFetch("/recon/pay-plan-config");
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.ok) { setDef(d.default_threshold ?? 5000); setRows((d.suppliers || []).map((s) => ({ name: s.name || "", threshold: s.threshold ?? d.default_threshold ?? 5000, cadence: s.cadence || "weekly" }))); }
    } catch (e) { if (String(e.message) !== "locked") onNotice?.({ kind: "warn", text: String(e.message || e) }); }
    finally { setLoading(false); }
  }, [jsonFetch, onNotice]);
  useEffect(() => { load(); }, [load]);

  const setRow = (i, patch) => setRows((rs) => rs.map((r, j) => (j === i ? { ...r, ...patch } : r)));
  const removeRow = (i) => setRows((rs) => rs.filter((_, j) => j !== i));
  const addRow = () => {
    const name = (pick || "").trim();
    if (!name) return;
    if (rows.some((r) => r.name.toLowerCase() === name.toLowerCase())) { onNotice?.({ kind: "warn", text: `${name} is already in the list.` }); return; }
    setRows((rs) => [...rs, { name, threshold: def_, cadence: "weekly" }]);
    setPick("");
  };

  async function save() {
    setSaving(true);
    try {
      const suppliers = rows.filter((r) => (r.name || "").trim()).map((r) => ({ name: r.name.trim(), threshold: Number(r.threshold) || 0, cadence: r.cadence === "monthly" ? "monthly" : "weekly" }));
      const res = await jsonFetch("/recon/pay-plan-config", { method: "POST", body: JSON.stringify({ default_threshold: Number(def_) || 0, suppliers }) });
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.ok) { onNotice?.({ kind: "ok", text: `Saved — default £${(Number(def_) || 0).toLocaleString("en-GB")}, ${d.n_suppliers} supplier override${d.n_suppliers === 1 ? "" : "s"}.` }); onSaved?.(); }
      else onNotice?.({ kind: "warn", text: d.detail || `Couldn’t save (API ${res.status}).` });
    } catch (e) { if (String(e.message) !== "locked") onNotice?.({ kind: "warn", text: String(e.message || e) }); }
    finally { setSaving(false); }
  }

  // Suppliers not already overridden, for the add dropdown.
  const have = new Set(rows.map((r) => (r.name || "").toLowerCase()));
  const addable = (vendors || []).map((v) => v.name).filter((n) => n && !have.has(n.toLowerCase()));

  return (
    <div style={{ marginTop: 12, border: "1px solid rgba(127,127,127,0.25)", borderRadius: 10, padding: "12px 14px", background: "rgba(127,127,127,0.04)" }}>
      <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
        <b>Payment plan settings</b>
        <span className="sub" style={{ flex: 1 }}>How much to pay each supplier per run, and how often.</span>
      </div>
      {loading ? <div className="sub" style={{ marginTop: 10 }}>Loading…</div> : (
        <>
          <div style={{ marginTop: 10, display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
            <label className="sub">Default weekly amount (all other suppliers): £</label>
            <input className="search" type="number" min="0" step="100" style={{ maxWidth: 140, flex: "none" }} value={def_} onChange={(e) => setDef(e.target.value)} />
          </div>

          <table className="mini" style={{ marginTop: 10 }}>
            <thead><tr><th>Supplier</th><th className="num">Amount per run (£)</th><th>How often</th><th></th></tr></thead>
            <tbody>
              {rows.length === 0 && <tr><td colSpan={4} className="sub">No overrides — every supplier uses the default above.</td></tr>}
              {rows.map((r, i) => (
                <tr key={i}>
                  <td className="ono">{r.name}</td>
                  <td className="num"><input className="search" type="number" min="0" step="100" style={{ maxWidth: 120 }} value={r.threshold} onChange={(e) => setRow(i, { threshold: e.target.value })} /></td>
                  <td>
                    <select className="filter" style={{ maxWidth: 130, flex: "none" }} value={r.cadence} onChange={(e) => setRow(i, { cadence: e.target.value })}>
                      <option value="weekly">Weekly</option>
                      <option value="monthly">Monthly</option>
                    </select>
                  </td>
                  <td><button className="btn ghost" onClick={() => removeRow(i)} title="Remove this override (back to the default)">Remove</button></td>
                </tr>
              ))}
            </tbody>
          </table>

          <div style={{ marginTop: 10, display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
            {addable.length ? (
              <select className="filter" style={{ maxWidth: 240, flex: "none" }} value={pick} onChange={(e) => setPick(e.target.value)}>
                <option value="">Add a supplier override…</option>
                {addable.map((n) => <option key={n} value={n}>{n}</option>)}
              </select>
            ) : (
              <input className="search" style={{ maxWidth: 240, flex: "none" }} placeholder="Supplier name" value={pick} onChange={(e) => setPick(e.target.value)} />
            )}
            <button className="btn" onClick={addRow} disabled={!pick.trim()}>Add</button>
            <span style={{ flex: 1 }} />
            <button className="btn primary" onClick={save} disabled={saving}>{saving ? "Saving…" : "Save settings"}</button>
          </div>
          <div className="sub" style={{ marginTop: 8, fontSize: 12 }}>Weekly = pays down to that amount each run. Monthly = only covers what’s overdue or due this week (no routine top-up). A credit-limit breach always overrides and pays enough to get back under.</div>
        </>
      )}
    </div>
  );
}

// Payments awaiting a remittance — the ad-hoc payments logged on the planner. Shown on the remit side
// so Daniela can see what she still owes accounts a remittance for, and clear each once it's sent.
function ManualPaymentsToRemit({ jsonFetch, onNotice }) {
  const [rows, setRows] = useState([]);
  const [busy, setBusy] = useState({});
  const load = useCallback(async () => {
    try {
      const res = await jsonFetch("/recon/manual-payments?status=open");
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.ok) setRows(d.payments || []);
    } catch (e) { if (String(e.message) !== "locked") onNotice?.({ kind: "warn", text: String(e.message || e) }); }
  }, [jsonFetch, onNotice]);
  useEffect(() => { load(); }, [load]);

  async function act(id, path, okText) {
    setBusy((b) => ({ ...b, [id]: true }));
    try {
      const res = await jsonFetch(path, { method: "POST", body: JSON.stringify({ id }) });
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.ok) { setRows((xs) => xs.filter((x) => x.id !== id)); onNotice?.({ kind: "ok", text: okText }); }
      else onNotice?.({ kind: "warn", text: d.detail || `API ${res.status}` });
    } catch (e) { if (String(e.message) !== "locked") onNotice?.({ kind: "warn", text: String(e.message || e) }); }
    finally { setBusy((b) => { const n = { ...b }; delete n[id]; return n; }); }
  }

  if (!rows.length) return null;
  const total = rows.reduce((a, r) => a + (Number(r.amount) || 0), 0);
  return (
    <div className="card" style={{ padding: "10px 14px", marginBottom: 12 }}>
      <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap", marginBottom: 8 }}>
        <div className="tool-label" style={{ margin: 0 }}>🧾 Payments to remit</div>
        <span className="sub" style={{ flex: 1 }}>Quick payments you’ve made — still owe accounts a remittance for these.</span>
        <span className="chip amber"><b>{rows.length}</b> · {money(total)}</span>
      </div>
      <div className="saved-list">
        {rows.map((r) => (
          <div key={r.id} className="saved-row">
            <div><b>{r.vendor_name}</b> <span className="sub">· {money(r.amount)}{r.date ? ` · ${String(r.date).slice(0, 10)}` : ""}{r.reference ? ` · ${r.reference}` : ""}{r.note ? ` · ${r.note}` : ""}</span></div>
            <div className="saved-right">
              <button className="btn" disabled={busy[r.id]} onClick={() => act(r.id, "/recon/manual-payment/clear", `Marked ${r.vendor_name}'s ${money(r.amount)} as remitted.`)} title="Remittance sent to accounts — remove it from the owed/to-remit figures">Mark remitted</button>
              <button className="btn ghost" disabled={busy[r.id]} onClick={async () => { if (await uiConfirm(`Delete this logged payment (${r.vendor_name} ${money(r.amount)})? Use this only if it was entered by mistake.`)) act(r.id, "/recon/manual-payment/delete", "Deleted."); }} title="Entered by mistake — delete it">Delete</button>
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}

// Upcoming Payments planner — reads /recon/upcoming (live QB open bills + credit limits) and shows
// what's due, the credit headroom per supplier, a prepared oldest-first pay plan, and a nudge to
// approve invoices that are already due but not yet in QuickBooks. Read-only radar; paying still
// goes through the saved-statement pay flow (the "Open to pay" button jumps to it).
// Concise per-supplier ticksheet (reads /recon/ticksheet): who needs paying, last payment, last
// reconciled statement total vs credit (credit notes + limit/headroom). Tick suppliers off as you pay
// them — ticks persist in this browser.
function SupplierTicksheet({ jsonFetch, onNotice }) {
  const [rows, setRows] = useState(null);
  const [loading, setLoading] = useState(false);
  const [ticked, setTicked] = useState({});
  const TICK_KEY = "recon_ticksheet_ticked";
  const fD = (d) => { if (!d) return "—"; const x = new Date(String(d).slice(0, 10) + "T00:00:00"); return isNaN(x) ? String(d) : x.toLocaleDateString("en-GB", { day: "2-digit", month: "short", year: "2-digit" }); };

  useEffect(() => { try { setTicked(JSON.parse(localStorage.getItem(TICK_KEY) || "{}")); } catch {} }, []);
  const load = useCallback(async () => {
    setLoading(true);
    try { const r = await jsonFetch("/recon/ticksheet"); const d = await r.json(); setRows(d.rows || []); }
    catch (e) { onNotice && onNotice({ kind: "warn", text: "Couldn't load the ticksheet." }); }
    finally { setLoading(false); }
  }, [jsonFetch, onNotice]);
  useEffect(() => { load(); }, [load]);

  function toggle(id) {
    setTicked((m) => { const n = { ...m, [id]: !m[id] }; try { localStorage.setItem(TICK_KEY, JSON.stringify(n)); } catch {} return n; });
  }
  function clearTicks() { setTicked({}); try { localStorage.removeItem(TICK_KEY); } catch {} }

  const needCount = (rows || []).filter((r) => r.need_paying).length;
  const th = { padding: "6px 8px" };
  const thr = { padding: "6px 8px", textAlign: "right" };
  return (
    <div className="card" style={{ padding: "14px 16px" }}>
      <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap", marginBottom: 10 }}>
        <div className="tool-label" style={{ margin: 0 }}>✅ Supplier ticksheet</div>
        {rows && <span className="sub"><b>{needCount}</b> need paying · {rows.length} suppliers</span>}
        <span style={{ flex: 1 }} />
        <button className="btn ghost" onClick={clearTicks}>Clear ticks</button>
        <button className="btn ghost" onClick={load}>Refresh</button>
      </div>
      {loading && !rows ? <div className="sub">Loading…</div>
        : !rows || rows.length === 0 ? <div className="sub">Nothing to show.</div>
          : (
            <div style={{ overflowX: "auto" }}>
              <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 13 }}>
                <thead>
                  <tr style={{ textAlign: "left", borderBottom: "1px solid rgba(127,127,127,0.3)" }}>
                    <th style={th}>✓</th><th style={th}>Supplier</th><th style={thr}>Need paying</th>
                    <th style={th}>Last payment</th><th style={th}>Last statement</th>
                    <th style={thr}>Stmt total</th><th style={thr}>Credit notes</th><th style={thr}>Limit / left</th>
                  </tr>
                </thead>
                <tbody>
                  {rows.map((r) => {
                    const id = String(r.vendor_id || r.supplier);
                    const on = !!ticked[id];
                    return (
                      <tr key={id} style={{ borderBottom: "1px solid rgba(127,127,127,0.12)", opacity: on ? 0.5 : 1 }}>
                        <td style={th}><input type="checkbox" checked={on} onChange={() => toggle(id)} /></td>
                        <td style={{ ...th, fontWeight: 600, textDecoration: on ? "line-through" : "none" }}>{r.supplier}</td>
                        <td style={{ ...thr, color: r.need_paying ? "#b22828" : "#5a6068", fontWeight: r.need_paying ? 700 : 400 }}>
                          {r.need_paying ? money(r.outstanding) : "—"}{r.overdue ? <span className="sub"> ({money(r.overdue)} od)</span> : null}
                        </td>
                        <td style={th}>{fD(r.last_payment_date)}</td>
                        <td style={th}>{r.reconciled_at ? fD(r.statement_date || r.reconciled_at) : "—"}</td>
                        <td style={thr}>{r.statement_total != null ? money(r.statement_total) : "—"}</td>
                        <td style={{ ...thr, color: r.credit_notes ? "#245c34" : "#5a6068" }}>{r.credit_notes ? money(r.credit_notes) : "—"}</td>
                        <td style={thr}>{r.credit_limit != null ? <>{money(r.credit_limit)}{r.available != null ? <span className="sub"> / {money(r.available)}</span> : null}</> : "—"}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
    </div>
  );
}

function UpcomingPayments({ jsonFetch, saved, openSaved, onNotice, needPin, vendors, reloadKey }) {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState("");
  const [showAll, setShowAll] = useState(false);
  const [showSettings, setShowSettings] = useState(false);
  const [openV, setOpenV] = useState(() => new Set());   // vendor_ids whose bills are expanded
  const toggleV = (v) => setOpenV((s) => { const n = new Set(s); n.has(v) ? n.delete(v) : n.add(v); return n; });
  const [openMonth, setOpenMonth] = useState(null);      // which month's supplier breakdown is open
  const [showLog, setShowLog] = useState(false);          // the "log a quick payment" form
  const [logForm, setLogForm] = useState({ vendor_name: "", vendor_id: "", amount: "", date: "", reference: "", note: "" });
  const [logging, setLogging] = useState(false);

  const load = useCallback(async () => {
    if (needPin) return;
    setLoading(true); setErr("");
    try {
      const res = await jsonFetch("/recon/upcoming");
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.ok) setData(d);
      else setErr(d.detail || `Couldn’t load the plan (API ${res.status}).`);
    } catch (e) { if (String(e.message) !== "locked") setErr(String(e.message || e)); }
    finally { setLoading(false); }
  }, [jsonFetch, needPin]);
  useEffect(() => { load(); }, [load]);
  // Reload when a payment is recorded elsewhere on the page, so a just-paid bill drops off the planner
  // instead of lingering as still-owed (it reads live open bills from QuickBooks).
  useEffect(() => { if (reloadKey) load(); }, [reloadKey]);   // eslint-disable-line react-hooks/exhaustive-deps

  async function logPayment() {
    const amt = Number(logForm.amount);
    if (!logForm.vendor_name.trim()) { onNotice?.({ kind: "warn", text: "Pick a supplier for the payment." }); return; }
    if (!(amt > 0)) { onNotice?.({ kind: "warn", text: "Enter an amount greater than £0." }); return; }
    setLogging(true);
    try {
      const res = await jsonFetch("/recon/manual-payment", { method: "POST", body: JSON.stringify({ ...logForm, amount: amt }) });
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.ok) {
        onNotice?.({ kind: "ok", text: `Logged ${money(amt)} to ${logForm.vendor_name} — ${logForm.vendor_name}'s balance is down; it's on the "to remit" list.` });
        setLogForm({ vendor_name: "", vendor_id: "", amount: "", date: "", reference: "", note: "" });
        setShowLog(false);
        load();
      } else onNotice?.({ kind: "warn", text: d.detail || `Couldn’t log it (API ${res.status}).` });
    } catch (e) { if (String(e.message) !== "locked") onNotice?.({ kind: "warn", text: String(e.message || e) }); }
    finally { setLogging(false); }
  }

  async function hide(vendorId, hidden) {
    try {
      const res = await jsonFetch("/recon/upcoming-hide", { method: "POST", body: JSON.stringify({ vendor_id: vendorId, hidden }) });
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.ok) load();
      else onNotice?.({ kind: "warn", text: d.detail || `API ${res.status}` });
    } catch (e) { if (String(e.message) !== "locked") onNotice?.({ kind: "warn", text: String(e.message || e) }); }
  }

  const savedByVid = {};
  (saved || []).forEach((s) => { if (s.vid) savedByVid[String(s.vid)] = s; });

  if (needPin) return null;
  const t = data?.totals;
  const suppliers = data?.suppliers || [];
  const urgent = suppliers.filter((s) => s.over_limit || s.overdue_total > 0 || s.due_window_total > 0);
  const shown = showAll ? suppliers : urgent;

  // Concise stat: a small label + value, inline.
  const stat = (label, val, cls) => (
    <div style={{ display: "flex", flexDirection: "column", gap: 2, padding: "8px 12px",
      background: "rgba(127,127,127,0.05)", border: "1px solid rgba(127,127,127,0.16)", borderRadius: 9 }}>
      <span className="sub" style={{ fontSize: 10.5, textTransform: "uppercase", letterSpacing: 0.4, whiteSpace: "nowrap" }}>{label}</span>
      <span style={{ fontSize: 17, fontWeight: 700 }} className={cls}>{val}</span>
    </div>
  );
  const fmtD = (d) => { if (!d) return ""; const x = new Date(String(d).slice(0, 10) + "T00:00:00"); return isNaN(x) ? String(d) : x.toLocaleDateString("en-GB", { day: "2-digit", month: "short" }); };

  return (
    <div className="card" style={{ padding: "14px 16px", marginBottom: 12 }}>
      <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
        <div className="tool-label" style={{ margin: 0 }}>💷 Upcoming payments</div>
        <span className="sub" style={{ flex: 1 }}>{data ? `prepared ${String(data.generated_at || "").slice(0, 16).replace("T", " ")} · due within ${data.due_window} days` : ""}</span>
        <button className="btn" onClick={load} disabled={loading} title="Re-read live open bills from QuickBooks — use this after paying so a just-paid bill drops off">{loading ? "Refreshing…" : "↻ Refresh"}</button>
        <button className="btn" onClick={() => setShowLog((v) => !v)} title="Record a quick payment you made outside the remittance flow">＋ Log a payment</button>
        <button className="btn ghost" onClick={() => setShowSettings((v) => !v)} title="Set how much to pay each supplier per run, and how often">⚙ Settings</button>
        <button className="btn ghost" onClick={load} disabled={loading}>{loading ? "…" : "↻"}</button>
      </div>

      {showSettings && <PayPlanSettings jsonFetch={jsonFetch} vendors={vendors} onNotice={onNotice} onSaved={() => { setShowSettings(false); load(); }} />}

      {showLog && (
        <div style={{ marginTop: 12, border: "1px solid rgba(127,127,127,0.25)", borderRadius: 10, padding: "12px 14px", background: "rgba(127,127,127,0.04)" }}>
          <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
            <b>Log a quick payment</b>
            <span className="sub" style={{ flex: 1 }}>A payment you made on the go (no remittance yet). It brings the account down now and lands on the “to remit” list.</span>
          </div>
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center", marginTop: 10 }}>
            <select className="filter" style={{ maxWidth: 220, flex: "none" }} value={logForm.vendor_id}
              onChange={(e) => { const v = (vendors || []).find((x) => String(x.id) === e.target.value); setLogForm((f) => ({ ...f, vendor_id: e.target.value, vendor_name: v ? v.name : f.vendor_name })); }}>
              <option value="">Supplier…</option>
              {(vendors || []).map((v) => <option key={v.id} value={v.id}>{v.name}</option>)}
            </select>
            <span style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>£<input className="search" type="number" min="0" step="0.01" style={{ maxWidth: 110 }} placeholder="Amount" value={logForm.amount} onChange={(e) => setLogForm((f) => ({ ...f, amount: e.target.value }))} /></span>
            <input className="search" type="date" style={{ maxWidth: 150, flex: "none" }} value={logForm.date} onChange={(e) => setLogForm((f) => ({ ...f, date: e.target.value }))} title="Payment date (defaults to today)" />
            <input className="search" style={{ maxWidth: 160, flex: "none" }} placeholder="Reference (optional)" value={logForm.reference} onChange={(e) => setLogForm((f) => ({ ...f, reference: e.target.value }))} />
            <input className="search" style={{ flex: 1, minWidth: 140 }} placeholder="Note (optional)" value={logForm.note} onChange={(e) => setLogForm((f) => ({ ...f, note: e.target.value }))} />
            <button className="btn primary" onClick={logPayment} disabled={logging}>{logging ? "Saving…" : "Log payment"}</button>
          </div>
        </div>
      )}

      {err && <div className="route-msg warn" style={{ marginTop: 10 }}>{err}</div>}
      {!data && !err && <div className="sub" style={{ marginTop: 10 }}>{loading ? "Building the plan from QuickBooks…" : ""}</div>}

      {t && (
        <>
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(108px, 1fr))", gap: 8, marginTop: 12 }}>
            {stat("Overdue", money(t.overdue_total), t.overdue_total > 0 ? "th-red" : "")}
            {stat("Due 7d", money(t.due7_total), "")}
            {stat(`Due ${data.due_window}d`, money(t.due_window_total), "")}
            {stat("Owed", money(t.open_total), "")}
            {stat("Over limit", `${t.n_over_limit}`, t.n_over_limit > 0 ? "th-red" : "")}
            {t.manual_open_total > 0 ? stat("On account", money(t.manual_open_total), "") : null}
          </div>

          {Array.isArray(data.by_month) && data.by_month.length > 0 && (
            <div style={{ marginTop: 14 }}>
              <div className="sub" style={{ fontSize: 10.5, textTransform: "uppercase", letterSpacing: 0.4, marginBottom: 6 }}>
                Due by month <span style={{ textTransform: "none", letterSpacing: 0, opacity: 0.7 }}>— overdue months in red; click a month to see which suppliers</span>
              </div>
              <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                {data.by_month.map((m) => {
                  const isOpen = openMonth === m.month;
                  return (
                  <button key={m.month} type="button"
                    onClick={() => setOpenMonth(isOpen ? null : m.month)}
                    title="Click to see the suppliers in this month"
                    style={{
                      display: "flex", flexDirection: "column", gap: 2, padding: "8px 12px", minWidth: 118,
                      borderRadius: 9, cursor: "pointer", textAlign: "left", font: "inherit",
                      background: isOpen ? "rgba(127,127,127,0.14)" : (m.overdue ? "rgba(229,72,77,0.08)" : "rgba(127,127,127,0.05)"),
                      border: m.overdue ? "1px solid rgba(229,72,77,0.45)" : (m.is_current ? "1px solid rgba(127,127,127,0.35)" : "1px solid rgba(127,127,127,0.16)"),
                      outline: isOpen ? "2px solid rgba(127,127,127,0.45)" : "none",
                    }}>
                    <span className="sub" style={{ fontSize: 10.5, textTransform: "uppercase", letterSpacing: 0.4, whiteSpace: "nowrap" }}>
                      {m.label}{m.is_current ? " · now" : ""} <span style={{ opacity: 0.6 }}>{isOpen ? "▾" : "▸"}</span>
                    </span>
                    <span style={{ fontSize: 17, fontWeight: 700 }} className={m.overdue ? "th-red" : ""}>{money(m.total)}</span>
                    {m.overdue_total > 0 ? (
                      <span className="th-red" style={{ fontSize: 11, fontWeight: 600 }}>{m.fully_overdue ? "all overdue" : `${money(m.overdue_total)} overdue`}</span>
                    ) : null}
                    <span className="sub" style={{ fontSize: 10.5 }}>{m.n_bills} invoice{m.n_bills === 1 ? "" : "s"}</span>
                  </button>
                  );
                })}
              </div>
              {openMonth && (() => {
                const mm = data.by_month.find((x) => x.month === openMonth);
                const sups = (mm && mm.suppliers) || [];
                if (!mm) return null;
                return (
                  <div style={{ marginTop: 8, border: "1px solid rgba(127,127,127,0.22)", borderRadius: 10, padding: "10px 12px", background: "rgba(127,127,127,0.04)" }}>
                    <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 6 }}>
                      <b>{mm.label}</b>
                      <span className="sub">{sups.length} supplier{sups.length === 1 ? "" : "s"} · {money(mm.total)}{mm.overdue_total > 0 ? <> · <span className="th-red">{money(mm.overdue_total)} overdue</span></> : null}</span>
                      <span style={{ flex: 1 }} />
                      <button className="btn ghost" onClick={() => setOpenMonth(null)}>Close</button>
                    </div>
                    <div style={{ overflowX: "auto" }}>
                      <table className="mini">
                        <thead><tr><th>Supplier</th><th className="num">Invoices</th><th className="num">Due</th><th className="num">Overdue</th></tr></thead>
                        <tbody>
                          {sups.map((sp) => (
                            <tr key={sp.vendor_id || sp.vendor_name}>
                              <td><b>{sp.vendor_name || "—"}</b></td>
                              <td className="num">{sp.n_bills}</td>
                              <td className="num">{money(sp.total)}</td>
                              <td className="num">{sp.overdue_total > 0 ? <span className="th-red">{money(sp.overdue_total)}</span> : "—"}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>
                );
              })()}
            </div>
          )}

          {t.n_to_approve > 0 && (
            <div className="route-msg warn" style={{ marginTop: 12 }}>
              <div><b>{t.n_to_approve} invoice{t.n_to_approve === 1 ? "" : "s"}</b> ({money(t.to_approve_total)}) are already due but <b>not yet approved to QuickBooks</b> — approve them so they join the pay run.</div>
              <div style={{ marginTop: 6, display: "flex", gap: 10, flexWrap: "wrap" }}>
                {(data.to_approve || []).slice(0, 8).map((a) => (
                  <span key={a.sub_id} className="chip amber" title={`${a.supplier || ""} · order ${a.order_no || ""}${a.invoice_date ? ` · ${a.invoice_date}` : (a.logged ? ` · logged ${String(a.logged).slice(0,10)}` : "")}`}>{a.invoice_no} · {money(a.total)}</span>
                ))}
                {data.to_approve && data.to_approve.length > 8 ? <span className="sub">+{data.to_approve.length - 8} more</span> : null}
              </div>
              <div style={{ marginTop: 8 }}><a className="btn" href="/invoices">Open the invoice checker →</a></div>
            </div>
          )}

          <div style={{ display: "flex", alignItems: "center", gap: 10, marginTop: 14 }}>
            <div className="tool-label" style={{ margin: 0 }}>{showAll ? "All suppliers with a balance" : "Needs attention"}</div>
            <span className="sub" style={{ flex: 1 }}>{shown.length} supplier{shown.length === 1 ? "" : "s"}{!showAll && suppliers.length > urgent.length ? ` · ${suppliers.length - urgent.length} more settled/not urgent` : ""}</span>
            <button className="btn ghost" onClick={() => setShowAll((v) => !v)}>{showAll ? "Show urgent only" : "Show all"}</button>
          </div>

          {shown.length === 0 && <div className="sub" style={{ marginTop: 10 }}>Nothing urgent — no overdue bills and nothing due within {data.due_window} days. 🎉</div>}

          <div className="pay-grid" style={{ marginTop: 10 }}>
            {shown.map((s) => {
              const limit = typeof s.credit_limit === "number" ? s.credit_limit : null;
              const used = limit ? Math.min(1, s.outstanding / limit) : 0;
              const srow = savedByVid[String(s.vendor_id)];
              const p = s.plan || {};
              const open = openV.has(s.vendor_id);
              return (
                <div key={s.vendor_id} style={{ border: `1px solid ${s.over_limit ? "rgba(214,69,69,0.5)" : "rgba(127,127,127,0.2)"}`, borderRadius: 12,
                  padding: "10px 12px", background: s.over_limit ? "rgba(224,90,0,0.06)" : "rgba(127,127,127,0.03)",
                  display: "flex", flexDirection: "column", gap: 6 }}>
                  {/* name + owed */}
                  <div style={{ display: "flex", alignItems: "baseline", gap: 8 }}>
                    <b style={{ fontSize: 14, flex: 1, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }} title={s.vendor_name}>{s.vendor_name || "—"}</b>
                    <span style={{ fontSize: 16, fontWeight: 700 }} className={s.over_limit ? "th-red" : ""}>{money(s.outstanding)}</span>
                    <button className="linkish" style={{ fontSize: 15, lineHeight: 1, color: "#999", padding: "0 2px" }} title="Hide this supplier from the planner" onClick={() => hide(s.vendor_id, true)}>✕</button>
                  </div>
                  <div className="sub" style={{ fontSize: 11, marginTop: -4 }}>owed · {s.n_bills} bill{s.n_bills === 1 ? "" : "s"}{s.cadence === "monthly" ? " · monthly" : ""}{s.statement_based ? <span title={`Balance taken from the latest reconciled statement (to ${fmtD(s.statement_date)}); ${s.superseded_bills} older QB bill${s.superseded_bills === 1 ? "" : "s"} (${money(s.superseded_value)}) superseded by it`}> · 📋 from statement</span> : null}</div>

                  {/* reconciled + last paid dates */}
                  <div className="sub" style={{ fontSize: 11, display: "flex", gap: 12, flexWrap: "wrap", marginTop: -2 }}>
                    <span title={s.reconciled_at ? `Statement reconciled ${s.reconciled_at}${s.statement_date ? ` · statement dated ${s.statement_date}` : ""}` : "No statement reconciled yet"}>
                      📋 {s.reconciled_at ? <>recon <b>{fmtD(s.reconciled_at)}</b>{s.statement_date ? ` (stmt ${fmtD(s.statement_date)})` : ""}</> : <span style={{ color: "#c0392b" }}>not reconciled</span>}
                    </span>
                    <span title={s.last_payment_date ? `Last payment to this supplier ${s.last_payment_date}` : "No payment to this supplier on record"}>
                      💷 {s.last_payment_date ? <>paid <b>{fmtD(s.last_payment_date)}</b></> : "—"}
                    </span>
                  </div>

                  {/* status chips */}
                  {(s.overdue_total > 0 || s.due7_total > 0 || s.over_limit || s.near_limit || s.paid_on_account > 0) && (
                    <div style={{ display: "flex", gap: 5, flexWrap: "wrap" }}>
                      {s.overdue_total > 0 && <span className="chip red">{money(s.overdue_total)} overdue</span>}
                      {s.due7_total > 0 && <span className="chip amber">{money(s.due7_total)} ≤7d</span>}
                      {s.over_limit && <span className="chip red">over limit</span>}
                      {!s.over_limit && s.near_limit && <span className="chip amber">near limit</span>}
                      {s.paid_on_account > 0 && <span className="chip green" title={`${money(s.paid_on_account)} paid on account, awaiting a remittance`}>{money(s.paid_on_account)} on acct</span>}
                    </div>
                  )}

                  {/* credit headroom bar */}
                  {limit != null ? (
                    <div>
                      <div style={{ height: 6, borderRadius: 4, background: "rgba(127,127,127,0.18)", overflow: "hidden" }}>
                        <div style={{ width: `${Math.round(used * 100)}%`, height: "100%", background: s.over_limit ? "#d64545" : (s.near_limit ? "#e6a400" : "#1a9d57") }} />
                      </div>
                      <div className="sub" style={{ marginTop: 2, fontSize: 11 }}>
                        {s.over_limit ? <span className="th-red"><b>{money(Math.abs(s.available))}</b> over {money(limit)} limit</span> : <>{money(s.available)} left of {money(limit)}</>}
                      </div>
                    </div>
                  ) : <div className="sub" style={{ fontSize: 11 }}>No credit limit on file</div>}

                  {/* suggested plan */}
                  <div className="sub" style={{ fontSize: 12 }}>
                    {p.need_under_limit > 0
                      ? <><span className="th-red">Pay <b>{money(p.need_under_limit)}</b> to clear limit</span> · plan {money(p.suggested_total)}</>
                      : <>Plan: <b>{money(p.suggested_total)}</b> ({(p.suggested_ids || []).length})</>}
                  </div>

                  {/* actions */}
                  <div style={{ display: "flex", gap: 6, marginTop: 2, alignItems: "center" }}>
                    <button className="btn ghost" style={{ padding: "3px 8px", fontSize: 12 }} onClick={() => toggleV(s.vendor_id)}>{open ? "Hide" : "Bills"}</button>
                    <span style={{ flex: 1 }} />
                    {srow
                      ? <button className="btn primary" style={{ padding: "3px 10px", fontSize: 12 }} onClick={() => openSaved(srow.key)} title="Open this supplier's statement to pay">Pay →</button>
                      : <span className="sub" style={{ fontSize: 11 }} title="No statement reconciled yet">no statement</span>}
                  </div>

                  {open && (
                    <div style={{ marginTop: 2, borderTop: "1px solid rgba(127,127,127,0.18)", paddingTop: 6, display: "flex", flexDirection: "column", gap: 3, maxHeight: 190, overflowY: "auto" }}>
                      {s.bills.map((b) => (
                        <div key={b.id} style={{ display: "flex", gap: 6, alignItems: "baseline", fontSize: 12 }}>
                          <span className="ono" style={{ flex: 1, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }} title={b.is_statement ? `Statement balance — supersedes ${b.superseded_bills} older QB bill${b.superseded_bills === 1 ? "" : "s"} (${money(b.superseded_value)}) dated up to the statement` : (b.doc_no || "")}>{b.is_statement ? `📋 ${b.doc_no}${b.superseded_bills ? ` (replaces ${b.superseded_bills} QB bill${b.superseded_bills === 1 ? "" : "s"})` : ""}` : (b.doc_no || "—")}</span>
                          <span className="sub" style={{ fontSize: 11 }} title={`due ${(b.due || "").slice(0, 10) || "—"}`}>{b.overdue ? <span className="th-red">overdue</span> : ((b.due || "").slice(0, 10) || "—")}</span>
                          <span style={{ fontWeight: 600 }}>{money(b.balance)}</span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              );
            })}
          </div>

          {(data.hidden || []).length > 0 && (
            <div style={{ marginTop: 12, borderTop: "1px solid rgba(127,127,127,0.18)", paddingTop: 8, display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center" }}>
              <span className="sub" style={{ fontSize: 12 }}>Hidden ({data.hidden.length}):</span>
              {data.hidden.map((h) => (
                <span key={h.vendor_id} className="pill grey" style={{ fontSize: 11 }}>{h.vendor_name || "—"}
                  <button className="linkish" style={{ marginLeft: 5 }} title="Show this supplier again" onClick={() => hide(h.vendor_id, false)}>show</button>
                </span>
              ))}
            </div>
          )}
        </>
      )}
    </div>
  );
}

export default function Recon() {
  const [accessKey, setAccessKey] = useState(null);
  const [needKey, setNeedKey] = useState(false);
  const [keyInput, setKeyInput] = useState("");
  const [err, setErr] = useState("");

  const [pin, setPin] = useState("");            // Statements passcode (separate from access code)
  const [needPin, setNeedPin] = useState(false);
  const [pinInput, setPinInput] = useState("");
  const [pinErr, setPinErr] = useState("");

  const [qb, setQb] = useState(null);
  const [qbUrl, setQbUrl] = useState("");
  const [supplier, setSupplier] = useState("");
  const [vendors, setVendors] = useState([]);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState(null);
  const [openKey, setOpenKey] = useState(null);  // key of the currently-open saved reconciliation
  const [refreshing, setRefreshing] = useState(false);
  const [notice, setNotice] = useState(null);
  const [payNonce, setPayNonce] = useState(0);   // bumped on a payment → reloads the Upcoming planner
  const [tab, setTab] = useState("upcoming");   // "upcoming" (payments planner) | "reconcile" (statements & pay)
  const [approving, setApproving] = useState({});
  const [saved, setSaved] = useState([]);
  const [excluded, setExcluded] = useState([]);   // never-reconcile skip-list [{vid, name}]
  const [exclPick, setExclPick] = useState("");
  const [exclOpen, setExclOpen] = useState(false); // collapsed by default
  const fileRef = useRef(null);
  const [picked, setPicked] = useState(null);   // the chosen statement file (click or drag-drop)
  const [drag, setDrag] = useState(false);
  // Recon-side invoice checking / fix-margins / flag (the same actions as the Invoice Checker, per row)
  const [rChecks, setRChecks] = useState({});      // sub_id -> check result
  const [rChecking, setRChecking] = useState({});  // sub_id -> bool
  const [rFixing, setRFixing] = useState({});      // sub_id -> bool
  const [fixingAll, setFixingAll] = useState(false);
  const [rFlagging, setRFlagging] = useState({});  // sub_id -> "working" | "flagged" | "err"
  const [rOpen, setROpen] = useState(() => new Set()); // sub_ids whose check detail is expanded
  function rToggle(id) { setROpen((s) => { const n = new Set(s); n.has(id) ? n.delete(id) : n.add(id); return n; }); }

  useEffect(() => {
    let k = null, p = "";
    try { k = localStorage.getItem(KEY_STORE); } catch {}
    try { p = localStorage.getItem(PIN_STORE) || ""; } catch {}
    if (p) setPin(p);
    if (k) setAccessKey(k);   // optional — kept if present; Statements is gated by the 6-digit passcode only
  }, []);

  const jsonFetch = useCallback(async (path, opts = {}) => {
    const res = await fetch(`${API}${path}`, {
      ...opts, cache: "no-store",
      headers: { "Content-Type": "application/json", "X-TradeHub-Key": accessKey || "",
        "X-TradeHub-Statements-Key": pin || "", ...(opts.headers || {}) },
    });
    // Statements is gated by the 6-digit passcode only, so ANY auth failure (401/403) re-prompts for
    // the passcode — there's no separate access-code screen here. Only show the "didn't work" message
    // when a passcode was actually entered (avoids a scary error on the very first load).
    if (res.status === 401 || res.status === 403) {
      try { localStorage.removeItem(PIN_STORE); } catch {}
      setNeedPin(true); setPinErr(pin ? "That passcode didn’t work — try again." : ""); setPin("");
      throw new Error("locked");
    }
    return res;
  }, [accessKey, pin]);

  // Is the Statements section passcode-protected? If so and we have no PIN yet, prompt for it.
  useEffect(() => {
    fetch(`${API}/recon/lock-status`, { cache: "no-store" })
      .then((r) => r.ok && r.json())
      .then((d) => { if (d && d.locked && !pin) setNeedPin(true); })
      .catch(() => {});
  }, [pin]);

  useEffect(() => {
    if (needPin) return;
    jsonFetch("/recon/status").then((r) => r.ok && r.json()).then((d) => d && setQb(d)).catch(() => {});
    jsonFetch("/recon/vendors").then((r) => r.ok && r.json()).then((d) => d && setVendors(d.vendors || [])).catch(() => {});
  }, [needPin, jsonFetch]);

  // When QuickBooks is disconnected, fetch the connect link so we can show a "Connect" button here.
  useEffect(() => {
    if (qb && qb.qbo_connected === false && !qbUrl && !needPin) {
      jsonFetch("/recon/qbo-connect-url").then((r) => r.ok && r.json()).then((d) => d && d.url && setQbUrl(d.url)).catch(() => {});
    }
  }, [qb, qbUrl, needPin, jsonFetch]);

  const recheckQb = useCallback(() => {
    jsonFetch("/recon/status").then((r) => r.ok && r.json()).then((d) => { if (d) { setQb(d); if (d.qbo_connected) { setNotice({ kind: "ok", text: "QuickBooks connected ✓" }); jsonFetch("/recon/vendors").then((r2) => r2.ok && r2.json()).then((v) => v && setVendors(v.vendors || [])).catch(() => {}); } } }).catch(() => {});
  }, [jsonFetch]);

  const loadSaved = useCallback(() => {
    if (needPin) return;
    jsonFetch("/recon/saved").then((r) => r.ok && r.json()).then((d) => d && setSaved(d.saved || [])).catch(() => {});
  }, [needPin, jsonFetch]);

  const loadExcluded = useCallback(() => {
    if (needPin) return;
    jsonFetch("/recon/coverage").then((r) => r.ok && r.json()).then((d) => d && setExcluded(d.excluded || [])).catch(() => {});
  }, [needPin, jsonFetch]);
  useEffect(() => { loadExcluded(); }, [loadExcluded]);

  async function addExcludePick() {
    const v = vendors.find((x) => String(x.id) === String(exclPick));
    if (!v) return;
    try {
      const res = await jsonFetch("/recon/exclude", { method: "POST", body: JSON.stringify({ vid: String(v.id), supplier: v.name || "" }) });
      const d = await res.json();
      if (res.ok && d.ok) { setExcluded(d.excluded || []); setSaved((xs) => xs.filter((x) => String(x.vid) !== String(v.id))); setExclPick(""); setNotice({ kind: "ok", text: `${v.name} added to the never-reconcile list.` }); }
      else setNotice({ kind: "warn", text: d.detail || "Couldn’t add it." });
    } catch (e) { if (String(e.message) !== "unauthorised") setNotice({ kind: "warn", text: String(e.message || e) }); }
  }

  async function removeExclude(vid) {
    try {
      const res = await jsonFetch("/recon/unexclude", { method: "POST", body: JSON.stringify({ vid: String(vid) }) });
      const d = await res.json();
      if (res.ok && d.ok) { setExcluded(d.excluded || []); setNotice({ kind: "ok", text: "Allowed again — it'll reconcile on the next run." }); }
    } catch (e) { if (String(e.message) !== "unauthorised") setNotice({ kind: "warn", text: String(e.message || e) }); }
  }
  useEffect(() => { loadSaved(); }, [loadSaved]);

  async function dismissSaved(s) {
    if (!await uiConfirm(`Remove the saved ${s.supplier} statement from the list? (It won't touch QuickBooks or any payments.)`)) return;
    try {
      const res = await jsonFetch("/recon/dismiss", { method: "POST", body: JSON.stringify({ key: s.key, vid: s.vid }) });
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.ok) { setSaved((xs) => xs.filter((x) => x.key !== s.key)); setNotice({ kind: "ok", text: `Removed ${s.supplier}.` }); }
      else setNotice({ kind: "warn", text: d.detail || "Couldn’t remove it." });
    } catch (e) { if (String(e.message) !== "unauthorised") setNotice({ kind: "warn", text: String(e.message || e) }); }
  }

  async function excludeSupplier(vid, supplier) {
    if (!vid) { setNotice({ kind: "warn", text: "No QuickBooks vendor id for this supplier." }); return; }
    if (!await uiConfirm(`Never auto-reconcile ${supplier || "this supplier"} again? It'll be removed from the list and skipped on future runs. (You can allow it again any time.)`)) return;
    try {
      const res = await jsonFetch("/recon/exclude", { method: "POST", body: JSON.stringify({ vid: String(vid), supplier: supplier || "" }) });
      const d = await res.json();
      if (res.ok && d.ok) { setSaved((xs) => xs.filter((x) => String(x.vid) !== String(vid))); setExcluded(d.excluded || []); setNotice({ kind: "ok", text: `${supplier || "Supplier"} added to the never-reconcile list.` }); }
      else setNotice({ kind: "warn", text: d.detail || "Couldn’t add it." });
    } catch (e) { if (String(e.message) !== "unauthorised") setNotice({ kind: "warn", text: String(e.message || e) }); }
  }

  async function openSaved(key, { scroll = true, quiet = false, live = false } = {}) {
    try {
      setOpenKey(key);
      const res = await jsonFetch(`/recon/open?key=${encodeURIComponent(key)}${live ? "&refresh=1" : ""}`);
      if (!res.ok) throw new Error(`API ${res.status}`);
      setResult(await res.json());
      if (scroll) { try { window.scrollTo(0, 0); } catch {} }
      if (!quiet) setNotice(null);
    } catch (e) {
      if (String(e.message) !== "unauthorised") setNotice({ kind: "warn", text: String(e.message || e) });
    }
  }

  // Re-run the live check on the open reconciliation — re-reads QuickBooks so a just-approved invoice
  // flips from "Not in QuickBooks" to ready, and refreshes Monday stage/margin.
  async function refreshResult() {
    const key = openKey || (result && (result.vid || result.vendor_id) ? `v${result.vid || result.vendor_id}` : null);
    if (!key) return;
    setRefreshing(true);
    try { await openSaved(key, { scroll: false, quiet: true, live: true }); loadSaved(); setNotice({ kind: "ok", text: "Refreshed against QuickBooks." }); }
    finally { setRefreshing(false); }
  }

  function submitKey(e) {
    e.preventDefault();
    const k = keyInput.trim(); if (!k) return;
    try { localStorage.setItem(KEY_STORE, k); } catch {}
    setAccessKey(k); setNeedKey(false); setKeyInput(""); setErr("");
  }

  function submitPin(e) {
    e.preventDefault();
    const p = pinInput.trim(); if (!p) return;
    try { localStorage.setItem(PIN_STORE, p); } catch {}
    setPin(p); setNeedPin(false); setPinInput(""); setPinErr("");
  }

  async function reconcile() {
    const f = picked || fileRef.current?.files?.[0];
    if (!f) { setNotice({ kind: "warn", text: "Choose a statement file first." }); return; }
    setBusy(true); setResult(null);
    setNotice({ kind: "ok", text: "Reconciling… big statements (e.g. Travis Perkins) can take a minute — it runs in the background so it won't time out." });
    const authHdr = { "X-TradeHub-Key": accessKey || "", "X-TradeHub-Statements-Key": pin || "" };
    try {
      const fd = new FormData();
      fd.append("file", f);
      if (supplier.trim()) fd.append("supplier", supplier.trim());
      const res = await fetch(`${API}/recon`, { method: "POST", cache: "no-store", headers: authHdr, body: fd });
      if (res.status === 401 || res.status === 403) { try { localStorage.removeItem(PIN_STORE); } catch {} setPin(""); setNeedPin(true); setPinErr("That passcode didn’t work — try again."); return; }
      if (!res.ok) { const ed = await res.json().catch(() => ({})); throw new Error(ed.detail || `API ${res.status}`); }
      const start = await res.json();
      // Older API returned the full result inline — handle that too.
      if (!start.job) {
        if (start.ok === false && start.need_vendor) setNotice({ kind: "warn", text: start.detail || "No QuickBooks vendor match." });
        else { setResult(start); setNotice(null); loadSaved(); }
        return;
      }
      // Poll the background job until it finishes (it also SAVES the result, so even a slow one shows
      // up in the Statements list afterwards).
      const deadline = Date.now() + 5 * 60 * 1000;
      while (Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 2500));
        let sd;
        try {
          const sr = await fetch(`${API}/recon/upload-status?job=${encodeURIComponent(start.job)}`, { cache: "no-store", headers: authHdr });
          if (!sr.ok) continue;
          sd = await sr.json();
        } catch { continue; }
        if (sd && sd.pending === false) {
          const r = sd.result;
          if (r && r.need_vendor) setNotice({ kind: "warn", text: r.detail || "No QuickBooks vendor match." });
          else if (sd.ok === false || sd.error) setNotice({ kind: "warn", text: "Couldn’t reconcile — " + (sd.error || (r && r.detail) || "failed") });
          else if (r) { setResult(r); setNotice(null); loadSaved(); }
          return;
        }
      }
      setNotice({ kind: "warn", text: "Still reconciling — it's taking a while. It saves when done, so check the Statements list in a moment." });
      loadSaved();
    } catch (e) {
      setNotice({ kind: "warn", text: "Couldn’t reconcile — " + String(e.message || e) });
    } finally { setBusy(false); }
  }

  function downloadCsv() {
    if (!result) return;
    const esc = (v) => { const s = v == null ? "" : String(v); return /[",\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s; };
    const header = ["Invoice", "Order", "Inv date", "Amount", "Unpaid", "Due", "Margin %", "Monday stage", "vs QuickBooks"];
    const rows = (result.rows || []).map((raw) => [
      raw.invoice || raw.inv || "",
      raw.order_no || raw.order || raw.order_ref || "",
      raw.inv_date || raw.date || "",
      raw.amount != null ? raw.amount : raw.amt,
      raw.unpaid != null ? raw.unpaid : (raw.balance != null ? raw.balance : raw.amt),
      raw.due_date || raw.stmt_due || "",
      raw.margin == null ? "" : raw.margin,
      raw.monday_status || "",
      statusPill(raw.status).label,
    ]);
    const credits = (result.credits || []).map((c) => ["CN " + (c.ref || ""), "", c.date || "", c.amount, "", "", "", "", "Credit note"]);
    const csv = [header, ...rows, ...credits].map((row) => row.map(esc).join(",")).join("\r\n");
    const blob = new Blob(["﻿" + csv], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const sup = (result.vendor_name || result.supplier || "statement").replace(/[^A-Za-z0-9]+/g, "_");
    const stamp = (result.statement_date || "").replace(/[^0-9]/g, "") || "export";
    const a = document.createElement("a");
    a.href = url; a.download = `Reconciliation_${sup}_${stamp}.csv`; a.click();
    URL.revokeObjectURL(url);
  }

  async function doApprove(row) {
    const inv = row.invoice;
    if (!await uiConfirm(`Create a QuickBooks bill for invoice ${inv}? This posts it to QuickBooks.`)) return;
    setApproving((a) => ({ ...a, [inv]: "working" }));
    try {
      const res = await jsonFetch("/recon/approve", { method: "POST", body: JSON.stringify({ invoice_no: inv, inv_date: row.inv_date || null }) });
      if (!res.ok) throw new Error(`API ${res.status}`);
      const d = await res.json();
      if (d.ok) {
        setApproving((a) => ({ ...a, [inv]: "done" }));
        setResult((prev) => prev ? { ...prev, rows: (prev.rows || []).map((x) => x.invoice === inv ? { ...x, status: "ready" } : x) } : prev);
        setNotice({ kind: "ok", text: `${inv}: ${d.detail}` });
        loadSaved();
      } else {
        setApproving((a) => ({ ...a, [inv]: "err" }));
        setNotice({ kind: "warn", text: `${inv}: ${d.detail || "couldn’t approve"}` });
      }
    } catch (e) {
      setApproving((a) => ({ ...a, [inv]: "err" }));
      if (String(e.message) !== "unauthorised") setNotice({ kind: "warn", text: String(e.message || e) });
    }
  }

  // ---- Recon-side invoice checking / fix-margins / flag (reuse the checker's endpoints) ----
  async function rowCheck(row) {
    const id = row.sub_id; if (!id) return;
    setRChecking((c) => ({ ...c, [id]: true }));
    try {
      const res = await jsonFetch(`/invoices/${id}/check`, { method: "POST" });
      const d = await res.json().catch(() => ({ ok: false }));
      if (res.ok && d && d.ok !== false) {
        setRChecks((c) => ({ ...c, [id]: d }));
        setROpen((s) => new Set(s).add(id));
      } else {
        const why = (d && d.detail) || "couldn’t check this invoice";
        setNotice({ kind: "warn", text: /not found in needs review/i.test(why)
          ? `${row.invoice} isn’t in the review queue (it’s already approved or paid), so there’s nothing to re-check.`
          : `${row.invoice}: ${why}` });
      }
    } catch (e) { if (String(e.message) !== "locked") setNotice({ kind: "warn", text: String(e.message || e) }); }
    finally { setRChecking((c) => ({ ...c, [id]: false })); }
  }

  async function rowFixMargins(row) {
    const id = row.sub_id; if (!id) return;
    if (!await uiConfirm(`Fix the order margin for ${row.invoice}? This fills any invoice totals missing from the order on Monday (corrects a wrong ~98% margin). It won't double-count.`)) return;
    setRFixing((f) => ({ ...f, [id]: true }));
    try {
      const fmBody = row.order_item_id ? { order_item_ids: [String(row.order_item_id)] } : { sub_ids: [id] };
      const res = await jsonFetch("/invoices/fix-margins", { method: "POST", body: JSON.stringify(fmBody) });
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.ok) {
        const changed = d.filled || d.cleared || d.repriced;
        setNotice({ kind: "ok", text: changed ? `Fixed ${row.invoice}’s order margin (INV slots / Total Cost / £ to us) — refreshing…` : `${row.invoice}: margin already up to date.` });
        if (changed) refreshResult();
      } else setNotice({ kind: "warn", text: d.detail || "Couldn’t fix the margin." });
    } catch (e) { if (String(e.message) !== "locked") setNotice({ kind: "warn", text: String(e.message || e) }); }
    finally { setRFixing((f) => ({ ...f, [id]: false })); }
  }

  // Fix the order margin on EVERY linked order on the open statement in one go — uses order_item_id
  // (works for approved/paid invoices too, not just Needs Review), deduped by order on the server.
  async function fixAllMargins() {
    const rows = result?.rows || [];
    const oids = [...new Set(rows.map((x) => x.order_item_id).filter(Boolean).map(String))];
    const subs = [...new Set(rows.filter((x) => !x.order_item_id && x.sub_id).map((x) => String(x.sub_id)))];
    if (!oids.length && !subs.length) { setNotice({ kind: "warn", text: "No linked orders on this statement to fix." }); return; }
    if (!await uiConfirm(`Fix the order margin on all ${oids.length + subs.length} linked order(s) on this statement? This fills any invoice totals missing from each order on Monday (corrects wrong ~98% margins). It won't double-count.`)) return;
    setFixingAll(true);
    try {
      const res = await jsonFetch("/invoices/fix-margins", { method: "POST", body: JSON.stringify({ order_item_ids: oids, sub_ids: subs }) });
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.ok) {
        const bits = [];
        if (d.filled) bits.push(`added ${d.filled} missing total(s)`);
        if (d.cleared) bits.push(`cleared Total Cost on ${d.cleared}`);
        if (d.repriced) bits.push(`matched £ to us to Shopify on ${d.repriced}`);
        const changed = d.filled || d.cleared || d.repriced;
        setNotice({ kind: "ok", text: changed ? `Fixed ${d.orders} order(s) — ${bits.join(", ")}. Refreshing margins…` : `Checked ${d.orders} order(s) — margins already up to date.` });
        if (changed) refreshResult();
      } else setNotice({ kind: "warn", text: d.detail || "Couldn’t fix margins." });
    } catch (e) { if (String(e.message) !== "locked") setNotice({ kind: "warn", text: String(e.message || e) }); }
    finally { setFixingAll(false); }
  }

  async function rowFlag(row, emailAccounts) {
    const id = row.sub_id; if (!id) return;
    const r = rChecks[id];
    const reason = (r && r.discrepancy_reason) || "Discrepancy — see invoice";
    const msg = emailAccounts
      ? `Email ${row.supplier || (r && r.supplier) || "the supplier"}’s accounts the query for ${row.invoice} and mark it Discrepancy on Monday? It’s sent from the Accounts mailbox.`
      : `Flag ${row.invoice} as a Discrepancy on Monday? It moves out of Needs Review into the discrepancy queue.`;
    if (!await uiConfirm(msg)) return;
    setRFlagging((f) => ({ ...f, [id]: "working" }));
    try {
      const body = emailAccounts
        ? { reason, email_accounts: true, supplier: row.supplier || (r && r.supplier), invoice_no: row.invoice, order_no: row.order_no || row.order }
        : { reason };
      const res = await jsonFetch(`/invoices/${id}/flag`, { method: "POST", body: JSON.stringify(body) });
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.ok) {
        setRFlagging((f) => ({ ...f, [id]: "flagged" }));
        const txt = d.emailed ? `Emailed ${d.email} and flagged ${row.invoice}.` : d.drafted ? `Draft left in Accounts for ${d.email}. Flagged ${row.invoice}.` : `Flagged ${row.invoice} as a Discrepancy.`;
        setNotice({ kind: emailAccounts && !d.emailed ? "warn" : "ok", text: txt });
      } else { setRFlagging((f) => ({ ...f, [id]: "err" })); setNotice({ kind: "warn", text: d.detail || "Couldn’t flag it." }); }
    } catch (e) { if (String(e.message) !== "locked") setNotice({ kind: "warn", text: String(e.message || e) }); }
  }

  if (needKey) {
    return (
      <div className="wrap">
        <div className="login">
          <img src="/tradehub-logo.png" alt="TradeHub" className="login-logo" /><div className="wordmark">Trade<b>Hub</b><span className="sec">Statements</span></div>
          <p className="sub">Enter the shared access code to continue.</p>
          <form onSubmit={submitKey} className="loginform">
            <input className="input" type="password" value={keyInput} autoFocus onChange={(e) => setKeyInput(e.target.value)} placeholder="Access code" />
            <button className="btn primary" type="submit">Enter</button>
          </form>
          {err && <p className="state err">{err}</p>}
        </div>
      </div>
    );
  }

  if (needPin) {
    return (
      <div className="wrap">
        <div className="login">
          <img src="/tradehub-logo.png" alt="TradeHub" className="login-logo" /><div className="wordmark">Trade<b>Hub</b><span className="sec">Statements</span></div>
          <p className="sub">🔒 This section is passcode-protected. Enter the Statements passcode.</p>
          <form onSubmit={submitPin} className="loginform">
            <input className="input" type="password" value={pinInput} autoFocus onChange={(e) => setPinInput(e.target.value)} placeholder="Statements passcode" />
            <button className="btn primary" type="submit">Unlock</button>
          </form>
          {pinErr && <p className="state err">{pinErr}</p>}
        </div>
      </div>
    );
  }

  const r = result;
  return (
    <div className="wrap">
      <ConfirmHost />
      <div className="topbar">
        <div className="pagetitle">Statements</div>
        <div className="right">
          <span className="count">{qb ? (qb.qbo_connected ? <>QuickBooks: <b>{qb.company || "connected"}</b></> : "QuickBooks not connected") : ""}</span>
        </div>
      </div>

      {qb && qb.qbo_connected === false && (
        <div className="route-msg warn" style={{ marginBottom: 12 }}>
          <div>⚠ <b>QuickBooks is disconnected</b> — reconciling, the supplier list and approvals all read from it, so they won’t work until it’s reconnected.</div>
          <div style={{ marginTop: 8, display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
            {qbUrl
              ? <a className="btn primary" href={qbUrl} target="_blank" rel="noreferrer">Connect QuickBooks</a>
              : <span className="sub">Loading the connect link…</span>}
            <button className="btn" onClick={recheckQb}>I’ve connected — re-check</button>
            <span className="sub">Opens QuickBooks to sign in &amp; approve (read-only). Then come back and hit “re-check”.</span>
          </div>
        </div>
      )}
      {qb && qb.qbo_connected && qb.company && (
        <div className="route-msg ok" style={{ marginBottom: 12 }}>QuickBooks connected — <b>{qb.company}</b>.</div>
      )}

      {/* Sub-nav for the Statements section: the payments planner vs reconcile & pay */}
      {!needPin && (
        <div className="subnav" style={{ display: "flex", gap: 8, marginBottom: 12, flexWrap: "wrap" }}>
          <button className={`btn ${tab === "upcoming" ? "primary" : "ghost"}`} onClick={() => setTab("upcoming")}>💷 Upcoming payments</button>
          <button className={`btn ${tab === "reconcile" ? "primary" : "ghost"}`} onClick={() => setTab("reconcile")}>📄 Reconcile &amp; pay</button>
          <button className={`btn ${tab === "ticksheet" ? "primary" : "ghost"}`} onClick={() => setTab("ticksheet")}>✅ Ticksheet</button>
        </div>
      )}

      {notice && <div className={`route-msg ${notice.kind}`} style={{ marginBottom: 12 }}>{notice.text}</div>}

      {tab === "upcoming" && (
        !needPin && qb && qb.qbo_connected !== false
          ? <UpcomingPayments jsonFetch={jsonFetch} saved={saved} openSaved={(key) => { setTab("reconcile"); openSaved(key); }} onNotice={setNotice} needPin={needPin} vendors={vendors} reloadKey={payNonce} />
          : <div className="sub">{qb && qb.qbo_connected === false ? "Connect QuickBooks above to see the payments plan." : "Loading…"}</div>
      )}

      {tab === "ticksheet" && (
        !needPin && qb && qb.qbo_connected !== false
          ? <SupplierTicksheet jsonFetch={jsonFetch} onNotice={setNotice} />
          : <div className="sub">{qb && qb.qbo_connected === false ? "Connect QuickBooks above to see the ticksheet." : "Loading…"}</div>
      )}

      {tab === "reconcile" && <>
      <div className="card" style={{ padding: "14px 16px", marginBottom: 12 }}>
        <input ref={fileRef} type="file" accept=".pdf,.csv,.txt,.xlsx,.xlsm,.xls" style={{ display: "none" }}
          onChange={(e) => setPicked(e.target.files?.[0] || null)} />
        <div
          onClick={() => fileRef.current?.click()}
          onDragOver={(e) => { e.preventDefault(); if (!drag) setDrag(true); }}
          onDragLeave={(e) => { e.preventDefault(); setDrag(false); }}
          onDrop={(e) => {
            e.preventDefault(); setDrag(false);
            const f = e.dataTransfer.files?.[0];
            if (f) { setPicked(f); try { fileRef.current.files = e.dataTransfer.files; } catch {} }
          }}
          role="button" tabIndex={0}
          onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fileRef.current?.click(); } }}
          style={{
            border: `2px dashed ${drag ? "#e05a00" : "rgba(127,127,127,0.4)"}`,
            background: drag ? "rgba(224,90,0,0.07)" : "rgba(127,127,127,0.05)",
            borderRadius: 12, padding: "34px 20px", textAlign: "center", cursor: "pointer",
            transition: "border-color .15s ease, background .15s ease",
          }}
        >
          <div style={{ fontSize: 22, lineHeight: 1 }}>{picked ? "📄" : "⬆"}</div>
          <div style={{ fontSize: 15, fontWeight: 600, marginTop: 8 }}>
            {picked ? picked.name : (drag ? "Drop to upload" : "Drop a supplier statement here")}
          </div>
          <div className="sub" style={{ marginTop: 4 }}>
            {picked ? "Click to choose a different file" : "or click to browse — PDF, Excel or CSV"}
          </div>
        </div>
        <div className="recon-upload" style={{ marginTop: 12 }}>
          {vendors.length ? (
            <select className="filter" style={{ maxWidth: 280, flex: "none" }} value={supplier} onChange={(e) => setSupplier(e.target.value)} title="Pick the QuickBooks supplier (or leave on auto-detect)">
              <option value="">Auto-detect supplier from statement</option>
              {vendors.map((v) => <option key={v.id} value={v.name}>{v.name}</option>)}
            </select>
          ) : (
            <input className="search" style={{ maxWidth: 240, flex: "none" }} placeholder="Supplier (optional override)" value={supplier} onChange={(e) => setSupplier(e.target.value)} />
          )}
          <button className="btn primary" onClick={reconcile} disabled={busy}>{busy ? "Reconciling…" : "Reconcile"}</button>
        </div>
        <div className="sub" style={{ marginTop: 8 }}>It’s parsed and matched against QuickBooks — read-only for now (no payments).</div>
      </div>

      {!needPin && <ManualPaymentsToRemit jsonFetch={jsonFetch} onNotice={setNotice} />}

      {!needPin && <AutoReconcilePanel jsonFetch={jsonFetch} onNotice={setNotice} />}

      {saved.length > 0 && (
        <div className="card" style={{ padding: "10px 14px", marginBottom: 12 }}>
          <div className="tool-label" style={{ marginBottom: 8 }}>Saved statements</div>
          <div className="saved-list">
            {[...saved].sort((a, b) => String(a.supplier || "").localeCompare(String(b.supplier || ""))).map((s) => (
              <div key={s.key} className={`saved-row${s.settled ? " settled" : ""}`}>
                <div><b>{s.supplier}</b> <span className="sub">{s.statement_date ? `· ${s.statement_date} ` : ""}{s.saved_at ? `· saved ${s.saved_at}` : ""}</span></div>
                <div className="saved-right">
                  {s.settled ? <span className="chip grey">settled ✓</span> : <span className="chip amber"><b>{s.n_pay}</b> ready · {money(s.to_pay)}</span>}
                  {s.n_missing ? <span className="chip red">{s.n_missing} not in QB</span> : null}
                  <button className="btn" onClick={() => openSaved(s.key)}>Open</button>
                  <button className="btn ghost" onClick={() => dismissSaved(s)} title="Remove this saved statement from the list">Remove</button>
                  <button className="btn ghost" onClick={() => excludeSupplier(s.vid, s.supplier)} title="Never auto-reconcile this supplier again (removes it and skips it on future runs)">Don’t reconcile</button>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      <div className="card" style={{ padding: "10px 14px", marginBottom: 12 }}>
        <button className="linkish" onClick={() => setExclOpen(!exclOpen)} style={{ fontWeight: 600 }}>
          {exclOpen ? "▾" : "▸"} Never reconcile these suppliers{excluded.length ? ` (${excluded.length})` : ""}
        </button>
        {exclOpen && (
          <div style={{ marginTop: 8 }}>
            <div style={{ display: "flex", flexWrap: "wrap", gap: 6, alignItems: "center" }}>
              {excluded.length === 0 && <span className="sub">None — the sweep reconciles every supplier in the folder.</span>}
              {[...excluded].sort((a, b) => String(a.name || "").localeCompare(String(b.name || ""))).map((e) => (
                <span key={e.vid} className="pill grey">{e.name || `vendor ${e.vid}`}
                  <button className="linkish" style={{ marginLeft: 6 }} onClick={() => removeExclude(e.vid)} title="Allow this supplier to reconcile again">allow</button>
                </span>
              ))}
            </div>
            <div className="recon-upload" style={{ marginTop: 10 }}>
              <select className="filter" style={{ maxWidth: 280, flex: "none" }} value={exclPick} onChange={(e) => setExclPick(e.target.value)} title="Pick a QuickBooks supplier to never auto-reconcile">
                <option value="">Add a supplier to skip…</option>
                {vendors.map((v) => <option key={v.id} value={v.id}>{v.name}</option>)}
              </select>
              <button className="btn" onClick={addExcludePick} disabled={!exclPick}>Add to skip-list</button>
            </div>
            <div className="sub" style={{ marginTop: 6 }}>Skipped suppliers aren’t reconciled by the daily run or “Reconcile all now”, and their statements are archived out of the folder.</div>
          </div>
        )}
      </div>

      {r && (
        <div className="card">
          <div className="recon-head">
            <div>
              <div className="dh-ono">{r.vendor_name || r.supplier}</div>
              <div className="sub">{r.statement_date ? `Statement ${r.statement_date}` : ""}{r.filename ? ` · ${r.filename}` : ""}</div>
            </div>
            <div className="recon-chips">
              <span className="chip amber"><b>{r.n_pay}</b> ready · {money(r.to_pay)}</span>
              {r.n_missing ? <span className="chip red"><b>{r.n_missing}</b> not in QB</span> : null}
              {r.n_paid ? <span className="chip green"><b>{r.n_paid}</b> paid</span> : null}
              <span className="chip grey">Statement {money(r.stmt_total)}</span>
              <button className="btn ghost" onClick={refreshResult} disabled={refreshing} title="Re-check against QuickBooks — picks up invoices you've just approved">{refreshing ? "Refreshing…" : "↻ Refresh"}</button>
              <button className="btn ghost" onClick={fixAllMargins} disabled={fixingAll} title="Fix the order margin on every linked order on this statement (fills any invoice totals missing from Monday that cause a wrong ~98% margin)">{fixingAll ? "Fixing…" : "⚖ Fix all margins"}</button>
              <button className="btn ghost" onClick={downloadCsv} title="Download the whole reconciliation as a CSV">⬇ CSV</button>
              <button className="btn ghost" onClick={() => { setResult(null); setOpenKey(null); }} title="Close this reconciliation">✕ Close</button>
            </div>
          </div>
          {(() => {
            // Neat status summary across this statement's invoices — from each row's Monday stage
            // and QuickBooks state. "Need approving" = on Monday but no QuickBooks bill yet.
            const t = { approve: 0, matched: 0, disc: 0 };
            (r.rows || []).forEach((raw) => {
              const ms = (raw.monday_status || "").toLowerCase();
              if (raw.status === "missing" && (raw.monday_status || "").trim()) t.approve++;
              if (ms.includes("matched")) t.matched++;
              if (ms.includes("discrep")) t.disc++;
            });
            return (
              <div className="recon-summary" style={{ display: "flex", flexWrap: "wrap", gap: 8, margin: "2px 0 12px", alignItems: "center" }}>
                <span className="sub" style={{ fontWeight: 600 }}>Summary:</span>
                <span className="chip amber"><b>{t.approve}</b> need approving</span>
                <span className="chip grey"><b>{t.matched}</b> matched</span>
                <span className={`chip ${t.disc ? "red" : "grey"}`}><b>{t.disc}</b> discrepanc{t.disc === 1 ? "y" : "ies"}</span>
                <span className="chip green"><b>{r.n_pay || 0}</b> ready to pay</span>
                {r.n_paid ? <span className="chip green"><b>{r.n_paid}</b> paid</span> : null}
              </div>
            );
          })()}
          <div style={{ overflowX: "auto" }}>
          <table>
            <thead><tr>
              <th>Invoice</th><th>Order</th><th>Inv date</th><th className="num">Amount</th>
              <th className="num">Unpaid</th><th>Due</th><th className="num">Margin</th>
              <th>Monday stage</th><th>vs QuickBooks</th><th></th>
            </tr></thead>
            <tbody>
              {(r.rows || []).map((raw, i) => {
                // Tolerate older saved snapshots whose rows used legacy keys (inv/amt/date).
                const row = raw.invoice ? raw : {
                  ...raw,
                  invoice: raw.invoice || raw.inv || "",
                  order: raw.order || raw.order_ref || "",
                  inv_date: raw.inv_date || raw.date || "",
                  amount: raw.amount != null ? raw.amount : raw.amt,
                  unpaid: raw.unpaid != null ? raw.unpaid : (raw.balance != null ? raw.balance : raw.amt),
                  due_date: raw.due_date || raw.stmt_due || "",
                };
                const p = statusPill(row.status);
                const st = approving[row.invoice];
                const canApprove = row.status === "missing" && !!row.monday_status && st !== "done";
                const mClass = row.margin == null ? "" : row.margin < 8 ? "mred" : row.margin < 15 ? "mamber" : "mgreen";
                const overdue = row.overdue || isOverdue(row.inv_date);
                const cr = row.sub_id ? rChecks[row.sub_id] : null;
                const showDetail = row.sub_id && cr && rOpen.has(row.sub_id);
                return (
                  <Fragment key={i}>
                  <tr className={overdue ? "od" : ""}>
                    <td className="ono">{row.invoice}{overdue ? <span className="pill red" style={{ marginLeft: 6 }}>overdue</span> : null}</td>
                    <td>{row.order_no || row.order || "—"}{row.is_split ? <span className="pill grey" style={{ marginLeft: 6 }}>split</span> : null}</td>
                    <td className="sub">{row.inv_date || "—"}</td>
                    <td className="num">{money(row.amount)}</td>
                    <td className="num">{money(row.unpaid)}</td>
                    <td className="sub">{row.due_date || "—"}</td>
                    <td className={`num ${mClass}`}>{row.margin == null ? "—" : `${row.margin}%`}</td>
                    <td>{mondayStagePill(row.monday_status)}</td>
                    <td><span className={`pill ${p.cls}`}>{p.label}</span>{row.paid_ref ? <span className="sub"> {row.paid_ref}</span> : null}</td>
                    <td style={{ whiteSpace: "nowrap" }}>
                      {st === "done" ? <span className="pill green">approved ✓</span>
                        : canApprove ? <button className="btn" onClick={() => doApprove(row)} disabled={st === "working"}>{st === "working" ? "…" : "Approve → QB"}</button>
                          : null}
                      {row.sub_id ? (
                        <>
                          <button className="btn ghost" onClick={() => (cr ? rToggle(row.sub_id) : rowCheck(row))} disabled={rChecking[row.sub_id]} title="Check this invoice against the order & pricelist">{rChecking[row.sub_id] ? "…" : cr ? (rOpen.has(row.sub_id) ? "Hide ▾" : "Check ▸") : "Check"}</button>
                          <button className="btn ghost" onClick={() => rowFixMargins(row)} disabled={rFixing[row.sub_id]} title="Fill any missing invoice totals into the order so the margin is right">{rFixing[row.sub_id] ? "…" : "Fix margin"}</button>
                          {rFlagging[row.sub_id] === "flagged" ? <span className="pill red" style={{ marginLeft: 4 }}>flagged</span> : null}
                        </>
                      ) : null}
                    </td>
                  </tr>
                  {showDetail ? (
                    <tr className="recon-check-row">
                      <td colSpan={10} style={{ background: "rgba(127,127,127,0.05)" }}>
                        {cr.ok === false ? <div className="sub">Couldn’t check: {cr.detail || "no result"}.</div> : (() => {
                          const probs = [];
                          (cr.lines || []).forEach((l) => (l.issues || []).filter((x) => x[0] !== "name").forEach((x) => probs.push(`${l.sku || l.desc || "line"}: ${x[1]}`)));
                          (cr.missing || []).forEach((m) => probs.push(`On the order but not invoiced: ${m}`));
                          return (
                            <div style={{ padding: "4px 2px" }}>
                              <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center", marginBottom: (probs.length || cr.over_invoiced) ? 6 : 0 }}>
                                {cr.matched ? <span className="pill green">matches — ready to approve</span> : <span className="pill red">{(cr.n_issues || probs.length) || ""} issue{(cr.n_issues || probs.length) === 1 ? "" : "s"}</span>}
                                {cr.margin != null ? <span className={`pill ${cr.margin < 8 ? "red" : cr.margin < 15 ? "amber" : "green"}`}>margin {cr.margin}%</span> : null}
                                {cr.no_pdf ? <span className="pill grey">no PDF — checked on order margin</span> : null}
                              </div>
                              {cr.over_invoiced ? <div className="route-msg warn" style={{ marginBottom: 6 }}>Possible double-charge: {cr.over_invoiced.n} invoices total {money(cr.over_invoiced.billed)} vs a sell of {money(cr.over_invoiced.sell)} — only {cr.over_invoiced.projected_margin}% margin. Check them against each other before paying.</div> : null}
                              {probs.length ? <ul style={{ margin: "0 0 6px 18px" }}>{probs.map((s, j) => <li key={j} className="sub">{s}</li>)}</ul> : <div className="sub">All lines match the order &amp; pricelist.</div>}
                              {!cr.matched && rFlagging[row.sub_id] !== "flagged" ? (
                                <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginTop: 4 }}>
                                  <button className="btn" onClick={() => rowFlag(row, false)} disabled={rFlagging[row.sub_id] === "working"} title="Flag as a discrepancy on Monday (no email)">Flag</button>
                                  <button className="btn primary" onClick={() => rowFlag(row, true)} disabled={rFlagging[row.sub_id] === "working"} title="Email the supplier’s accounts the query and mark it Discrepancy">Email accounts &amp; flag</button>
                                </div>
                              ) : null}
                            </div>
                          );
                        })()}
                      </td>
                    </tr>
                  ) : null}
                  </Fragment>
                );
              })}
              {(!r.rows || !r.rows.length) && <tr><td colSpan={10}><div className="state">No invoice lines found on the statement.</div></td></tr>}
            </tbody>
          </table>
          </div>
          {r.credits?.length ? (
            <div className="totals" style={{ display: "block" }}>
              <b>Credit notes:</b> {r.credits.map((c, i) => <span key={i} className="sub"> {c.ref || "credit"} {money(c.amount)}{i < r.credits.length - 1 ? " ·" : ""}</span>)}
            </div>
          ) : null}
          <ReconNotesPanel r={r} jsonFetch={jsonFetch} onNotice={setNotice} />
          <MissingPanel r={r} jsonFetch={jsonFetch} onNotice={setNotice} />
          <PayPanel r={r} jsonFetch={jsonFetch} onNotice={setNotice}
            onPaid={(invs) => { setResult((prev) => prev ? { ...prev, rows: (prev.rows || []).map((x) => invs.includes(x.invoice) ? { ...x, status: "paid" } : x), pay_lines: (prev.pay_lines || []).filter((l) => !invs.includes(l.inv)) } : prev); loadSaved(); setPayNonce((n) => n + 1); }} />
        </div>
      )}
      </>}
    </div>
  );
}
