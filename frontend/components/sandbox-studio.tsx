"use client";

import Link from "next/link";
import { useState, type FormEvent } from "react";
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
  return <section className="dash-card">
    <div className="dashboard-heading"><h2>FreJun sandbox</h2>
      <span className="dash-pill" data-status={source.data?.calling_enabled ? "completed" : "blocked"}>
        {source.data ? source.data.calling_enabled ? "Sandbox calling on" : "Sandbox calling off" : "Sandbox"}</span></div>
    {source.data && campaigns.data ? <><div className="metric-grid sandbox-metrics">
      <div className="metric"><p>Eligible contacts</p><strong>{source.data.eligible_destinations} / {source.data.contacts}</strong></div>
      <div className="metric"><p>Verified numbers (account)</p><strong>{source.data.verified_destinations} / {source.data.max_verified_destinations}</strong></div>
      <div className="metric"><p>Active call</p><strong>{count("claimed", "accepted")} / {source.data.max_concurrent_calls}</strong></div>
      <div className="metric"><p>Campaign calls finished</p><strong>{count("completed")}</strong></div>
      <div className="metric"><p>Queued</p><strong>{count("queued")}</strong></div>
      <div className="metric"><p>Failed or blocked</p><strong>{count("failed", "blocked")}</strong></div>
    </div><p className="scope-note">Campaign counts come from saved campaign targets. Whether each call became an AI conversation is shown in <Link href="/dashboard/calls?channel=telephone">Call history</Link>. Reference number: {source.data.reference_number ?? "set in server settings"}. Caller ID: {source.data.caller_id ?? "see FreJun console"}. <a href={source.data.console_url} target="_blank" rel="noreferrer">Check sandbox credits in FreJun ↗</a></p></>
      : <Notice error={source.error ?? campaigns.error} retry={() => { source.reload(); campaigns.reload(); }} />}
  </section>;
}

export function SandboxContacts() {
  const source = useResource<Destination[]>("/sandbox/contacts", 5000);
  const capabilities = useResource<Capabilities>("/sandbox/capabilities", 5000);
  const { run, error, busy } = useAction(() => { source.reload(); capabilities.reload(); });
  const canEdit = useActiveOrganization()?.role !== "member";
  const [query, setQuery] = useState("");
  const [editing, setEditing] = useState<{ id: string; name: string } | null>(null);
  const [removing, setRemoving] = useState<string | null>(null);
  const [notice, setNotice] = useState("");
  const caps = capabilities.data;
  const rows = (source.data ?? []).filter(row => (row.name + " " + row.phone).toLowerCase().includes(query.trim().toLowerCase()));

  function add(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    void run("/sandbox/contacts", { phone: data.get("phone"), name: data.get("name") }).then(result => {
      if (result) { form.reset(); setNotice("Contact saved as unverified. Confirm it after FreJun shows it verified."); }
    });
  }
  async function importConfigured() {
    const result = await run("/sandbox/contacts/import-configured") as { created: boolean } | null;
    if (result) setNotice(result.created ? "Configured test number added. It starts unverified and without consent."
      : "The configured test number is already in your contacts.");
  }
  async function rename(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (editing && await run(`/sandbox/contacts/${editing.id}`, { name: editing.name }, "PATCH")) setEditing(null);
  }

  return <>
    <section className="dash-card">
      <div className="dashboard-heading"><h2>Sandbox destinations</h2>
        {caps && <span className="dash-pill">{caps.eligible_destinations} eligible · {caps.verified_destinations} / {caps.max_verified_destinations} verified</span>}</div>
      <details className="verify-steps"><summary>How to verify a number in FreJun</summary><ol className="event-list">
        <li>Open the <a href={caps?.console_url ?? "https://platform.frejun.ai"} target="_blank" rel="noreferrer">FreJun console ↗</a> and go to <strong>Sandbox → Developers → Verified numbers</strong>.</li>
        <li>Add the number. FreJun calls it and reads a voice OTP; enter the code in the console.</li>
        <li>When FreJun shows the number as verified, choose <strong>Confirm in console</strong> here. This is an administrator record; a completed sandbox call later upgrades it to provider-confirmed.</li>
        <li>Record the recipient&apos;s consent separately. Verification alone never makes a contact eligible.</li>
        <li>The sandbox allows five verified numbers per FreJun account. CallPilot cannot read FreJun&apos;s verified list or perform the OTP step.</li>
      </ol></details>
      {caps?.configured_destination && caps.configured_destination_imported === false && canEdit &&
        <div className="callout"><p><strong>Configured test number {caps.configured_destination}</strong> is used in server settings{caps.historical_teler_calls ? ` and received ${caps.historical_teler_calls} earlier Teler sandbox calls` : ""}, but it is not in your contacts.</p>
          <button className="secondary" disabled={busy} onClick={() => void importConfigured()}>Add configured number</button></div>}
      {notice && <p className="saved-notice" role="status">{notice}</p>}
      {error && <p className="dash-error" role="alert">{error}</p>}
      {canEdit && <form className="studio-form" onSubmit={add}><div className="studio-fields">
        <label>Phone number<input name="phone" type="tel" required placeholder="+919000000001" /></label>
        <label>Name<input name="name" maxLength={100} /></label>
      </div><div className="record-actions"><button className="primary" disabled={busy}>Add contact</button>
        <details><summary>Import a small CSV</summary><p className="scope-note">Use columns <code>phone,name</code>. Imported numbers begin unverified and without consent.</p>
          <label>CSV file<input type="file" accept=".csv,text/csv" disabled={busy} onChange={event => {
            const file = event.target.files?.[0];
            if (file) void file.text().then(csv_text => run("/sandbox/contacts/import", { csv_text }));
            event.target.value = "";
          }} /></label></details></div></form>}
      <div className="call-filters"><label>Search contacts<input value={query} onChange={event => setQuery(event.target.value)} placeholder="Name or number" /></label></div>
      {!source.data ? <Notice error={source.error} retry={source.reload} /> : !source.data.length
        ? <Notice>No contacts yet. Add a number you have verified in the FreJun console.</Notice>
        : !rows.length ? <Notice>No contacts match “{query}”.</Notice>
        : <div className="table-scroll"><table><thead><tr>{["Contact", "Verification", "Consent", "Do not call", "Campaign calls", ...(canEdit ? ["Actions"] : [])].map(h => <th key={h}>{h}</th>)}</tr></thead><tbody>
        {rows.map(contact => <tr key={contact.id}>
          <td>{editing?.id === contact.id ? <form className="inline-edit" onSubmit={rename}>
              <input aria-label="Contact name" autoFocus maxLength={100} value={editing.name} onChange={event => setEditing({ ...editing, name: event.target.value })} />
              <button className="secondary" disabled={busy}>Save</button><button type="button" className="secondary" onClick={() => setEditing(null)}>Cancel</button></form>
            : <>{contact.name || "Unnamed"}{contact.configured && <span className="dash-pill tag">Configured</span>}</>}
            <small className="cell-note">{contact.phone}</small></td>
          <td><span className="dash-pill" data-status={contact.state}>{contact.state}</span>
            <small className="cell-note">{contact.provider_rejected ? "FreJun rejected this number; verify it again in the console" : verificationText[contact.verification_source]}{contact.verified_at ? " · " + formatDate(contact.verified_at) : ""}</small></td>
          <td>{contact.consent ? <>Recorded<small className="cell-note">{contact.consent_at && formatDate(contact.consent_at)}</small></> : "Missing"}</td>
          <td>{contact.do_not_call ? "Blocked" : "No"}</td>
          <td>{contact.campaign_calls}{contact.last_call_id && <small className="cell-note"><Link href={`/dashboard/calls/${contact.last_call_id}`}>Latest call</Link></small>}</td>
          {canEdit && <td><div className="record-actions">
            <button className="secondary" disabled={busy} onClick={() => void run(`/sandbox/contacts/${contact.id}/confirm`, { enabled: contact.verification_source === "unverified" })}>{contact.verification_source === "unverified" ? "Confirm in console" : "Revoke verification"}</button>
            <button className="secondary" disabled={busy} onClick={() => void run(`/sandbox/contacts/${contact.id}/consent`, { enabled: !contact.consent })}>{contact.consent ? "Revoke consent" : "Record consent"}</button>
            <button className="secondary" disabled={busy} onClick={() => void run(`/sandbox/contacts/${contact.id}/do-not-call`, { enabled: !contact.do_not_call })}>{contact.do_not_call ? "Remove DNC" : "Mark DNC"}</button>
            <button className="secondary" disabled={busy} onClick={() => setEditing({ id: contact.id, name: contact.name })}>Rename</button>
            {removing === contact.id
              ? <><button className="danger" disabled={busy} onClick={() => void run(`/sandbox/contacts/${contact.id}`, undefined, "DELETE").then(() => setRemoving(null))}>Confirm delete</button>
                <button className="secondary" onClick={() => setRemoving(null)}>Keep</button></>
              : <button className="danger" disabled={busy} onClick={() => setRemoving(contact.id)}>Delete</button>}
          </div></td>}
        </tr>)}
      </tbody></table></div>}
    </section>
  </>;
}

export function SandboxCampaigns({ agents }: { agents: Agent[] }) {
  const campaigns = useResource<Campaign[]>("/sandbox/campaigns", 1500);
  const contacts = useResource<Destination[]>("/sandbox/contacts", 5000);
  const capabilities = useResource<Capabilities>("/sandbox/capabilities", 5000);
  const [selected, setSelected] = useState<string>("");
  const [selectedContacts, setSelectedContacts] = useState<string[]>([]);
  const { run, error, busy } = useAction(campaigns.reload);
  const current = campaigns.data?.find(c => c.id === selected) ?? campaigns.data?.[0];
  const eligible = contacts.data?.filter(c => c.eligible) ?? [];
  const maxDestinations = capabilities.data?.max_verified_destinations ?? 0;
  function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    if (!selectedContacts.length) return;
    void run("/sandbox/campaigns", { name: fields.get("name"), agent_id: fields.get("agent_id"),
      destination_ids: selectedContacts, max_duration_seconds: Number(fields.get("max_duration_seconds")),
      max_calls: Number(fields.get("max_calls")), max_usage_seconds: Number(fields.get("max_usage_seconds"))
    }).then(result => { if (result) { setSelected((result as Campaign).id); setSelectedContacts([]); } });
  }
  const agentName = agents.find(a => a.id === current?.agent_id)?.name ?? "Unknown agent";
  return <section className="dash-card campaign-card">
    <div className="dashboard-heading"><h2>Outbound campaigns</h2><span className="dash-pill">One call at a time · no retries</span></div>
    <p className="scope-note">Select one to five eligible destinations. Calls use the sandbox reference number; the virtual number appears as caller ID.</p>
    {error && <p className="dash-error" role="alert">{error}</p>}
    {!campaigns.data ? <Notice error={campaigns.error} retry={campaigns.reload} /> : current && <div className="campaign-current">
      <div className="campaign-picker">
        <label>Campaign<select value={current.id} onChange={event => setSelected(event.target.value)}>
          {campaigns.data.map(c => <option key={c.id} value={c.id}>{c.name} · {c.status}</option>)}</select></label>
        <dl className="campaign-facts">
          <div><dt>Agent</dt><dd>{agentName}</dd></div>
          <div><dt>Status</dt><dd><span className="dash-pill" data-status={current.status}>{current.status}</span></dd></div>
          <div><dt>Progress</dt><dd>{current.targets.filter(t => t.status === "completed").length} / {current.targets.length} completed · {current.targets.filter(t => t.status === "queued").length} pending</dd></div>
          <div><dt>Usage</dt><dd>{current.usage_seconds} / {current.max_usage_seconds} s</dd></div>
        </dl>
      </div>
      <div className="record-actions">
        {current.status === "draft" && <button className="primary" disabled={busy} onClick={() => void run(`/sandbox/campaigns/${current.id}/start`)}>Start Calling</button>}
        {current.status === "running" && <button className="secondary" disabled={busy} onClick={() => void run(`/sandbox/campaigns/${current.id}/pause`)}>Pause</button>}
        {current.status === "paused" && <button className="primary" disabled={busy} onClick={() => void run(`/sandbox/campaigns/${current.id}/resume`)}>Resume</button>}
        {["draft", "running", "paused"].includes(current.status) && <button className="danger" disabled={busy} onClick={() => void run(`/sandbox/campaigns/${current.id}/stop`)}>Stop</button>}
      </div>
      <div className="table-scroll"><table><thead><tr>{["Destination", "Status", "Attempt", "Outcome"].map(h => <th key={h}>{h}</th>)}</tr></thead><tbody>{current.targets.map(t => <tr key={t.id}><td>{t.destination.name || t.destination.phone}<small className="cell-note">{t.destination.phone}</small></td><td><span className="dash-pill" data-status={t.status}>{t.status}</span></td><td>{t.attempts} / 1</td><td>{t.call_id ? <Link href={`/dashboard/calls/${t.call_id}`}>View conversation</Link> : t.error ?? "—"}</td></tr>)}</tbody></table></div>
    </div>}
    <form className="studio-form campaign-create" onSubmit={create}><h3>Create test campaign</h3><div className="studio-fields studio-fields-3">
      <label>Name<input name="name" required maxLength={100} placeholder="Brand discovery" /></label>
      <label>AI agent<select name="agent_id" required defaultValue=""><option value="" disabled>Select an agent</option>{agents.filter(a => a.active && !a.archived_at).map(a => <option key={a.id} value={a.id}>{a.name}</option>)}</select></label>
      <label>Maximum calls<input key={maxDestinations} name="max_calls" type="number" min={1} max={maxDestinations} defaultValue={maxDestinations || 1} required /></label>
      <label>Maximum duration per call (s)<input name="max_duration_seconds" type="number" min={30} max={600} defaultValue={120} required /></label>
      <label>Spending limit · total usage (s)<input name="max_usage_seconds" type="number" min={30} max={3600} defaultValue={600} required /></label>
    </div><fieldset className="destination-list"><legend>Destinations ({selectedContacts.length} / {maxDestinations || "—"})</legend>{eligible.length ? eligible.map(c => <label key={c.id} className="destination-chip" data-selected={selectedContacts.includes(c.id)}><input type="checkbox" checked={selectedContacts.includes(c.id)} disabled={!selectedContacts.includes(c.id) && selectedContacts.length >= maxDestinations} onChange={event => setSelectedContacts(old => event.target.checked ? [...old, c.id] : old.filter(id => id !== c.id))} /> {c.name || c.phone}<small>{c.phone}</small></label>) : <p className="scope-note">No eligible destinations yet. Verify a number and record consent in <Link href="/dashboard/contacts">Contacts</Link>.</p>}</fieldset>
      <button className="primary" disabled={busy || !selectedContacts.length || !agents.length || !maxDestinations}>Create campaign</button>
    </form>
  </section>;
}
