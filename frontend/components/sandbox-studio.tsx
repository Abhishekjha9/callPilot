"use client";

import Link from "next/link";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { api, formatDate, useResource } from "../lib/dashboard";
import type { Agent } from "../lib/studio";
import { Notice, useActiveOrganization } from "./dashboard";

type Destination = { id: string; phone: string; name: string; state: "verified" | "unverified" | "blocked";
  verification_source: "manual" | "provider" | "unverified"; consent: boolean; do_not_call: boolean;
  provider_rejected: boolean; eligible: boolean; verified_at: string | null; consent_at: string | null;
  configured: boolean; campaign_calls: number; last_call_id: string | null };
type Target = { id: string; destination: Destination; status: string; attempts: number; call_id: string | null; error: string | null };
type Campaign = { id: string; name: string; agent_id: string; status: string; transport: "teler" | "mock";
  max_duration_seconds: number; max_calls: number; max_usage_seconds: number; usage_seconds: number; targets: Target[] };
type Capabilities = { mode: "sandbox"; max_verified_destinations: number; verified_destinations: number;
  max_concurrent_calls: number; credit_api_available: boolean; console_url: string; reference_number: string | null;
  caller_id: string | null; contacts: number; eligible_destinations: number; configured_destination: string | null;
  configured_destination_imported: boolean | null; historical_teler_calls: number; calling_enabled: boolean;
  teler_available: boolean; mock_available: boolean };

const verificationText = {
  manual: "Confirmed in FreJun console by an administrator",
  provider: "Confirmed by FreJun (a sandbox call completed)",
  unverified: "Not verified: complete the voice OTP in FreJun first",
};

function useAction(reload: () => void) {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function run(path: string, body?: object, method: "POST" | "PATCH" | "DELETE" = "POST") {
    setBusy(true); setError("");
    try {
      const result = await api<unknown>(path, { method, headers: body ? { "Content-Type": "application/json" } : undefined,
        body: body ? JSON.stringify(body) : undefined });
      reload();
      return result;
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "The request failed.");
      return null;
    } finally { setBusy(false); }
  }
  return { run, error, busy };
}

export function SandboxIndicator() {
  const source = useResource<Capabilities>("/sandbox/capabilities", 5000);
  const campaigns = useResource<Campaign[]>("/sandbox/campaigns", 2500);
  const targets = campaigns.data?.flatMap(c => c.targets) ?? [];
  const count = (...states: string[]) => targets.filter(t => states.includes(t.status)).length;
  return <section className="dash-card sandbox-status">
    <div className="dashboard-heading"><h2>Sandbox status</h2>
      <span className="dash-pill" data-status={source.data?.calling_enabled ? "completed" : "blocked"}>
        {source.data ? source.data.calling_enabled ? "Calling on" : "Calling off" : "Sandbox"}</span></div>
    {source.data && campaigns.data ? <><div className="sandbox-status-line">
      <span><strong>{source.data.eligible_destinations}</strong> ready to call</span>
      <span><strong>{source.data.verified_destinations} / {source.data.max_verified_destinations}</strong> verified numbers</span>
      <span><strong>{count("claimed", "accepted")} / {source.data.max_concurrent_calls}</strong> active calls</span>
    </div><details><summary>Provider details</summary><p className="scope-note">{count("completed")} completed · {count("queued")} waiting · {count("failed", "blocked")} failed or blocked. A connected call is not necessarily an AI conversation; see <Link href="/dashboard/calls?channel=telephone">Call history</Link>. Reference number: {source.data.reference_number ?? "set in server settings"}. Caller ID: {source.data.caller_id ?? "see FreJun console"}. <a href={source.data.console_url} target="_blank" rel="noreferrer">Check credits in FreJun ↗</a></p></details></>
      : <Notice error={source.error ?? campaigns.error} retry={() => { source.reload(); campaigns.reload(); }} />}
  </section>;
}

export function SandboxContacts() {
  const source = useResource<Destination[]>("/sandbox/contacts", 5000);
  const capabilities = useResource<Capabilities>("/sandbox/capabilities", 5000);
  const { run, error, busy } = useAction(() => { source.reload(); capabilities.reload(); });
  const canEdit = useActiveOrganization()?.role !== "member";
  const [query, setQuery] = useState("");
  const [modal, setModal] = useState<"add" | Destination | null>(null);
  const [removing, setRemoving] = useState<Destination | null>(null);
  const [notice, setNotice] = useState("");
  const caps = capabilities.data;
  const rows = (source.data ?? []).filter(row => (row.name + " " + row.phone).toLowerCase().includes(query.trim().toLowerCase()));
  useEffect(() => {
    if (!modal && !removing) return;
    function close(event: KeyboardEvent) { if (event.key === "Escape") { setModal(null); setRemoving(null); } }
    window.addEventListener("keydown", close);
    return () => window.removeEventListener("keydown", close);
  }, [modal, removing]);

  function saveContact(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const editing = modal && modal !== "add" ? modal : null;
    void run(editing ? `/sandbox/contacts/${editing.id}` : "/sandbox/contacts",
      editing ? { name: data.get("name") } : { phone: data.get("phone"), name: data.get("name") },
      editing ? "PATCH" : "POST").then(result => {
      if (result) { setModal(null); setNotice(editing ? "Contact updated." : "Contact added. Verification and consent are still required."); }
    });
  }
  async function importConfigured() {
    const result = await run("/sandbox/contacts/import-configured") as { created: boolean } | null;
    if (result) setNotice(result.created ? "Personal test number added. It starts unverified and without consent."
      : "The configured test number is already in your contacts.");
  }
  return <>
    <section className="dash-card contacts-panel">
      <div className="dashboard-heading contacts-heading"><div><h2>Telephone contacts</h2>
        <p className="scope-note">{caps ? `${caps.eligible_destinations} ready to call · ${caps.verified_destinations} of ${caps.max_verified_destinations} sandbox numbers verified` : "FreJun sandbox"}</p></div>
        {canEdit && <div className="contacts-toolbar"><button className="primary" onClick={() => setModal("add")}>Add contact</button>
          <details className="csv-import"><summary>Import CSV</summary><p className="scope-note">Columns: <code>phone,name</code>. Imported numbers need separate verification and consent.</p>
            <input aria-label="Import contacts CSV" type="file" accept=".csv,text/csv" disabled={busy} onChange={event => {
              const file = event.target.files?.[0];
              if (file) void file.text().then(csv_text => run("/sandbox/contacts/import", { csv_text }));
              event.target.value = "";
            }} /></details></div>}</div>
      <p className="contact-verification-note">Verify numbers by voice OTP in the <a href={caps?.console_url ?? "https://platform.frejun.ai"} target="_blank" rel="noreferrer">FreJun console ↗</a>. CallPilot records an administrator&apos;s confirmation; it does not synchronize FreJun&apos;s verified list. Consent is recorded separately.</p>
      <details className="verify-steps"><summary>Verification steps</summary><ol className="event-list">
        <li>Open the <a href={caps?.console_url ?? "https://platform.frejun.ai"} target="_blank" rel="noreferrer">FreJun console ↗</a> and go to <strong>Sandbox → Developers → Verified numbers</strong>.</li>
        <li>Add the number. FreJun calls it and reads a voice OTP; enter the code in the console.</li>
        <li>When FreJun shows the number as verified, choose <strong>Confirm verification</strong> here. This is an administrator record; a completed sandbox call later upgrades it to provider-confirmed.</li>
        <li>Record the recipient&apos;s consent separately. Verification alone never makes a contact eligible.</li>
        <li>The sandbox allows five verified numbers per FreJun account. CallPilot cannot read FreJun&apos;s verified list or perform the OTP step.</li>
      </ol></details>
      {caps?.configured_destination && caps.configured_destination_imported === false && canEdit &&
        <div className="callout"><p><strong>Personal test number {caps.configured_destination}</strong> is used in server settings{caps.historical_teler_calls ? ` and received ${caps.historical_teler_calls} earlier Teler sandbox calls` : ""}, but it is not in your contacts.</p>
          <button className="secondary" disabled={busy} onClick={() => void importConfigured()}>Add configured number</button></div>}
      {notice && <p className="saved-notice" role="status">{notice}</p>}
      {error && <p className="dash-error" role="alert">{error}</p>}
      <div className="contact-search"><input aria-label="Search contacts" value={query} onChange={event => setQuery(event.target.value)} placeholder="Search name or number" /></div>
      {!source.data ? <Notice error={source.error} retry={source.reload} /> : !source.data.length
        ? <Notice>No contacts yet. Add a number you have verified in the FreJun console.</Notice>
        : !rows.length ? <Notice>No contacts match “{query}”.</Notice>
        : <div className="contact-table-wrap"><table className="contact-table"><thead><tr>{["Contact", "Verification", "Consent", "Eligibility", "Calls", ...(canEdit ? ["Actions"] : [])].map(h => <th key={h}>{h}</th>)}</tr></thead><tbody>
        {rows.map(contact => <tr key={contact.id}>
          <td className="contact-identity"><strong>{contact.name || (contact.configured ? "Personal test number" : "Unnamed contact")}</strong><span>{contact.phone}</span></td>
          <td data-label="Verification"><span className="dash-pill" data-status={contact.state} title={`${contact.provider_rejected ? "FreJun rejected this number. " : ""}${verificationText[contact.verification_source]}${contact.verified_at ? ` · ${formatDate(contact.verified_at)}` : ""}`}>{contact.verification_source === "provider" ? "Provider verified" : contact.verification_source === "manual" ? "Admin confirmed" : "Unverified"}</span></td>
          <td data-label="Consent"><span className="dash-pill" data-status={contact.consent ? "completed" : "blocked"} title={contact.consent_at ? `Recorded ${formatDate(contact.consent_at)}` : "Recipient consent has not been recorded"}>{contact.consent ? "Recorded" : "Missing"}</span></td>
          <td data-label="Eligibility"><span className="dash-pill" data-status={contact.eligible ? "completed" : "blocked"} title={contact.do_not_call ? "Do not call" : contact.provider_rejected ? "Provider rejected verification" : contact.eligible ? "Eligible for sandbox calls" : "Verification and consent are both required"}>{contact.eligible ? "Ready" : contact.do_not_call ? "DNC" : "Blocked"}</span></td>
          <td data-label="Calls">{contact.last_call_id ? <Link href={`/dashboard/calls/${contact.last_call_id}`}>{contact.campaign_calls} · View latest</Link> : contact.campaign_calls}</td>
          {canEdit && <td className="contact-actions"><details className="contact-menu"><summary aria-label={`Actions for ${contact.name || contact.phone}`} title="Contact actions">···</summary><div className="contact-menu-list" onClickCapture={event => event.currentTarget.closest("details")?.removeAttribute("open")}>
            <button disabled={busy} onClick={() => setModal(contact)}>Edit</button>
            <button disabled={busy} onClick={() => void run(`/sandbox/contacts/${contact.id}/consent`, { enabled: !contact.consent })}>{contact.consent ? "Revoke consent" : "Record consent"}</button>
            <button disabled={busy} onClick={() => void run(`/sandbox/contacts/${contact.id}/confirm`, { enabled: contact.verification_source === "unverified" })}>{contact.verification_source === "unverified" ? "Confirm verification" : "Revoke verification"}</button>
            <button disabled={busy} onClick={() => void run(`/sandbox/contacts/${contact.id}/do-not-call`, { enabled: !contact.do_not_call })}>{contact.do_not_call ? "Remove DNC" : "Mark DNC"}</button>
            <button disabled={busy} onClick={() => setRemoving(contact)}>Delete</button>
          </div></details></td>}
        </tr>)}
      </tbody></table></div>}
    </section>
    {modal && <div className="contact-modal-backdrop" onMouseDown={event => { if (event.target === event.currentTarget) setModal(null); }}><section className="contact-modal" role="dialog" aria-modal="true" aria-labelledby="contact-modal-title">
      <div className="dashboard-heading"><h2 id="contact-modal-title">{modal === "add" ? "Add contact" : "Edit contact"}</h2><button type="button" className="secondary" onClick={() => setModal(null)} aria-label="Close contact dialog">×</button></div>
      <form className="studio-form" onSubmit={saveContact}>
        <label>Contact name<input name="name" maxLength={100} defaultValue={modal === "add" ? "" : modal.name} placeholder="Name or label" autoFocus /></label>
        {modal === "add" ? <label>Telephone number<input name="phone" type="tel" required placeholder="+919000000001" /></label>
          : <p className="scope-note">{modal.phone} · Add a new contact to use a different number.</p>}
        <div className="record-actions"><button className="primary" disabled={busy} type="submit">{modal === "add" ? "Add contact" : "Save changes"}</button><button type="button" className="secondary" onClick={() => setModal(null)}>Cancel</button></div>
      </form></section></div>}
    {removing && <div className="contact-modal-backdrop" onMouseDown={event => { if (event.target === event.currentTarget) setRemoving(null); }}><section className="contact-modal" role="dialog" aria-modal="true" aria-labelledby="delete-contact-title">
      <h2 id="delete-contact-title">Delete {removing.name || removing.phone}?</h2><p>Contacts used in call history cannot be deleted. Mark them do-not-call instead.</p>
      <div className="record-actions"><button className="danger" disabled={busy} onClick={() => void run(`/sandbox/contacts/${removing.id}`, undefined, "DELETE").then(result => { if (result) setRemoving(null); })}>Delete contact</button><button className="secondary" onClick={() => setRemoving(null)}>Cancel</button></div>
    </section></div>}
  </>;
}

export function SandboxCampaigns({ agents }: { agents: Agent[] }) {
  const campaigns = useResource<Campaign[]>("/sandbox/campaigns", 1500);
  const contacts = useResource<Destination[]>("/sandbox/contacts", 5000);
  const capabilities = useResource<Capabilities>("/sandbox/capabilities", 5000);
  const [selected, setSelected] = useState<string>("");
  const [selectedContacts, setSelectedContacts] = useState<string[]>([]);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const starting = useRef(false);
  const current = campaigns.data?.find(c => c.id === selected) ?? campaigns.data?.[0];
  const eligible = contacts.data?.filter(c => c.eligible) ?? [];
  const maxDestinations = capabilities.data?.max_verified_destinations ?? 0;
  const availableAgents = agents.filter(a => a.active && !a.archived_at);
  const canEdit = useActiveOrganization()?.role !== "member";
  async function control(action: "start" | "pause" | "resume" | "stop") {
    if (!current || busy) return;
    setBusy(true); setError("");
    try {
      await api(`/sandbox/campaigns/${current.id}/${action}`, { method: "POST" });
      campaigns.reload();
    } catch (cause) { setError(cause instanceof Error ? cause.message : "The request failed."); }
    finally { setBusy(false); }
  }
  async function startWorkflow(event: FormEvent<HTMLFormElement>, mode: "quick" | "automated") {
    event.preventDefault();
    if (starting.current || busy) return;
    const fields = new FormData(event.currentTarget);
    const ids = mode === "quick" ? [String(fields.get("destination_id") || "")] : selectedContacts;
    if (!ids.length || ids.some(id => !eligible.some(contact => contact.id === id))) {
      setError("Select eligible contacts before starting."); return;
    }
    const duration = Number(fields.get("max_duration_seconds") || 120);
    const maxCalls = mode === "quick" ? 1 : Number(fields.get("max_calls") || ids.length);
    const usage = mode === "quick" ? duration : Number(fields.get("max_usage_seconds") || Math.min(3600, duration * maxCalls));
    const contact = eligible.find(row => row.id === ids[0]);
    starting.current = true;
    setBusy(true); setError("");
    let createdId: string | null = null;
    try {
      const created = await api<Campaign>("/sandbox/campaigns", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: mode === "quick" ? `Quick call · ${contact?.name || contact?.phone}` : String(fields.get("name") || `Outbound calls · ${new Date().toLocaleDateString()}`),
          agent_id: fields.get("agent_id"), destination_ids: ids, max_duration_seconds: duration,
          max_calls: maxCalls, max_usage_seconds: usage }),
      });
      createdId = created.id;
      setSelected(created.id);
      campaigns.reload();
      await api(`/sandbox/campaigns/${created.id}/start`, { method: "POST" });
      setSelectedContacts([]);
      campaigns.reload();
    } catch (cause) {
      setError((cause instanceof Error ? cause.message : "The call could not start.") +
        (createdId ? " The draft is saved below and can be started manually." : ""));
      campaigns.reload();
    } finally { starting.current = false; setBusy(false); }
  }
  const agentName = agents.find(a => a.id === current?.agent_id)?.name ?? "Unknown agent";
  return <section className="dash-card calling-panel" id="outbound-calls">
    <div className="dashboard-heading"><div><h2>Make an AI call</h2><p className="scope-note">FreJun sandbox · verified contacts with consent only · one call at a time</p></div>
      <span className="dash-pill" data-status={capabilities.data?.calling_enabled ? "completed" : "blocked"}>{capabilities.data?.calling_enabled ? "Sandbox ready" : "Calling unavailable"}</span></div>
    {error && <p className="dash-error" role="alert">{error}</p>}
    <div className="calling-modes">
      <form className="calling-mode" onSubmit={event => void startWorkflow(event, "quick")}><div><h3>Quick Call</h3><p>One contact, one AI agent.</p></div>
        <label>Contact<select name="destination_id" required defaultValue=""><option value="" disabled>Select a contact</option>{eligible.map(contact => <option key={contact.id} value={contact.id}>{contact.name || contact.phone} · {contact.phone}</option>)}</select></label>
        <label>AI agent<select name="agent_id" required defaultValue=""><option value="" disabled>Select an agent</option>{availableAgents.map(agent => <option key={agent.id} value={agent.id}>{agent.name}</option>)}</select></label>
        <button className="primary" type="submit" disabled={busy || !canEdit || !eligible.length || !availableAgents.length || !capabilities.data?.calling_enabled || !capabilities.data?.teler_available}>{busy ? "Starting…" : "Start Call"}</button>
      </form>
      <form className="calling-mode" onSubmit={event => void startWorkflow(event, "automated")}><div><h3>Automated Calling</h3><p>Call selected contacts in order, one at a time.</p></div>
        <label>AI agent<select name="agent_id" required defaultValue=""><option value="" disabled>Select an agent</option>{availableAgents.map(agent => <option key={agent.id} value={agent.id}>{agent.name}</option>)}</select></label>
        <fieldset className="destination-list"><legend>Contacts ({selectedContacts.length} selected)</legend>{eligible.length ? eligible.map(contact => <label className="destination-chip" data-selected={selectedContacts.includes(contact.id)} key={contact.id}><input type="checkbox" checked={selectedContacts.includes(contact.id)} disabled={!selectedContacts.includes(contact.id) && selectedContacts.length >= maxDestinations} onChange={event => setSelectedContacts(old => event.target.checked ? [...old, contact.id] : old.filter(id => id !== contact.id))} />{contact.name || contact.phone}</label>) : <p className="scope-note">No contacts are ready. <Link href="/dashboard/contacts">Check verification and consent</Link>.</p>}</fieldset>
        {selectedContacts.length === 1 && <p className="scope-note">Choose one more contact, or use Quick Call for a single contact.</p>}
        <details className="calling-options"><summary>Call limits and name</summary><div className="studio-fields">
          <label>Name (optional)<input name="name" maxLength={100} placeholder="Outbound calls" /></label>
          <label>Maximum calls<input name="max_calls" type="number" min={1} max={maxDestinations || 1} placeholder={String(selectedContacts.length || 1)} /></label>
          <label>Maximum duration per call (seconds)<input name="max_duration_seconds" type="number" min={30} max={600} defaultValue={120} required /></label>
          <label>Total usage limit (seconds)<input name="max_usage_seconds" type="number" min={30} max={3600} placeholder={String(Math.min(3600, 120 * (selectedContacts.length || 1)))} /></label>
        </div></details>
        <button className="primary" type="submit" disabled={busy || !canEdit || selectedContacts.length < 2 || !availableAgents.length || !capabilities.data?.calling_enabled || !capabilities.data?.teler_available}>{busy ? "Starting…" : "Start Calling"}</button>
      </form>
    </div>
    {!eligible.length && <p className="scope-note">Add and verify a contact in FreJun, then record consent in <Link href="/dashboard/contacts">Contacts</Link>.</p>}
    {!campaigns.data ? <Notice error={campaigns.error} retry={campaigns.reload} /> : current && <div className="campaign-current">
      <div className="campaign-picker">
        <label>Call queue<select value={current.id} onChange={event => setSelected(event.target.value)}>
          {campaigns.data.map(c => <option key={c.id} value={c.id}>{c.name} · {c.status}</option>)}</select></label>
        <dl className="campaign-facts">
          <div><dt>Agent</dt><dd>{agentName}</dd></div>
          <div><dt>Status</dt><dd><span className="dash-pill" data-status={current.status}>{current.status}</span></dd></div>
          <div><dt>Progress</dt><dd>{current.targets.filter(t => !["queued", "claimed", "accepted"].includes(t.status)).length} / {current.targets.length} finished</dd></div>
          <div><dt>Usage</dt><dd>{current.usage_seconds} / {current.max_usage_seconds} s</dd></div>
        </dl>
      </div>
      <div className="record-actions">
        {current.status === "draft" && <button className="primary" disabled={busy || !canEdit} onClick={() => void control("start")}>Start Calling</button>}
        {current.status === "running" && <button className="secondary" disabled={busy || !canEdit} onClick={() => void control("pause")}>Pause</button>}
        {current.status === "paused" && <button className="primary" disabled={busy || !canEdit} onClick={() => void control("resume")}>Resume</button>}
        {["draft", "running", "paused"].includes(current.status) && <button className="danger" disabled={busy || !canEdit} onClick={() => void control("stop")}>Stop</button>}
      </div>
      <div className="table-scroll"><table><thead><tr>{["Contact", "Status", "Attempt", "Conversation"].map(h => <th key={h}>{h}</th>)}</tr></thead><tbody>{current.targets.map(t => <tr key={t.id}><td>{t.destination.name || t.destination.phone}<small className="cell-note">{t.destination.phone}</small></td><td><span className="dash-pill" data-status={t.status}>{t.status === "accepted" ? "On call" : t.status}</span></td><td>{t.attempts} / 1</td><td>{t.call_id ? <Link href={`/dashboard/calls/${t.call_id}`}>Transcript &amp; summary</Link> : t.error ?? "—"}</td></tr>)}</tbody></table></div>
    </div>}
  </section>;
}
