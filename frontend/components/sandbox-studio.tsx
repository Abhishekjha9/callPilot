"use client";

import Link from "next/link";
import { useState, type FormEvent } from "react";
import { api, useResource } from "../lib/dashboard";
import type { Agent } from "../lib/studio";
import { Notice } from "./dashboard";

type Destination = { id: string; phone: string; name: string; state: "verified" | "unverified" | "blocked";
  verification_source: "manual" | "provider" | "unverified"; consent: boolean; do_not_call: boolean;
  provider_rejected: boolean; eligible: boolean };
type Target = { id: string; destination: Destination; status: string; attempts: number; call_id: string | null; error: string | null };
type Campaign = { id: string; name: string; agent_id: string; status: string; max_duration_seconds: number;
  max_calls: number; max_usage_seconds: number; usage_seconds: number; targets: Target[] };
type Capabilities = { mode: "sandbox"; max_verified_destinations: number; verified_destinations: number;
  max_concurrent_calls: number; credit_api_available: boolean; console_url: string; reference_number: string | null;
  caller_id: string | null };

function useAction(reload: () => void) {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function run(path: string, body?: object) {
    setBusy(true); setError("");
    try {
      const result = await api<unknown>(path, { method: "POST", headers: body ? { "Content-Type": "application/json" } : undefined,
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
  const active = campaigns.data?.reduce((count, c) => count + c.targets.filter(t => t.status === "claimed" || t.status === "accepted").length, 0) ?? 0;
  return <section className="dash-card">
    <div className="dashboard-heading"><h2>FreJun sandbox</h2><span className="dash-pill">Sandbox mode</span></div>
    {source.data ? <><div className="metric-grid sandbox-metrics">
      <div className="metric"><p>Verified destinations</p><strong>{source.data.verified_destinations} / {source.data.max_verified_destinations}</strong></div>
      <div className="metric"><p>Active call</p><strong>{active} / {source.data.max_concurrent_calls}</strong></div>
      <div className="metric"><p>Completed</p><strong>{campaigns.data?.flatMap(c => c.targets).filter(t => t.status === "completed").length ?? 0}</strong></div>
      <div className="metric"><p>Pending</p><strong>{campaigns.data?.flatMap(c => c.targets).filter(t => t.status === "queued").length ?? 0}</strong></div>
      <div className="metric"><p>Blocked</p><strong>{campaigns.data?.flatMap(c => c.targets).filter(t => t.status === "blocked").length ?? 0}</strong></div>
      <div className="metric"><p>Failed</p><strong>{campaigns.data?.flatMap(c => c.targets).filter(t => t.status === "failed").length ?? 0}</strong></div>
    </div><p className="scope-note">Reference number: {source.data.reference_number ?? "Set in server settings"}. Caller ID: {source.data.caller_id ?? "See FreJun console"}. <a href={source.data.console_url} target="_blank" rel="noreferrer">Check sandbox credits in FreJun ↗</a></p></>
      : <Notice error={source.error} retry={source.reload} />}
  </section>;
}

export function SandboxContacts() {
  const source = useResource<Destination[]>("/sandbox/contacts", 2500);
  const capabilities = useResource<Capabilities>("/sandbox/capabilities", 5000);
  const { run, error, busy } = useAction(() => { source.reload(); capabilities.reload(); });
  function add(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    void run("/sandbox/contacts", { phone: data.get("phone"), name: data.get("name") }).then(result => { if (result) form.reset(); });
  }
  return <>
    <section className="dash-card">
      <div className="dashboard-heading"><h2>Sandbox destinations</h2><span className="dash-pill">{capabilities.data?.verified_destinations ?? 0} / {capabilities.data?.max_verified_destinations ?? "—"} verified</span></div>
      <p>Verify each number in <a href="https://platform.frejun.ai" target="_blank" rel="noreferrer">FreJun console ↗</a> under <strong>Sandbox → Developers → Verified numbers</strong>. FreJun calls the number and reads a voice OTP. After it shows verified, confirm that observation here. CallPilot cannot perform the OTP step.</p>
      <p>Confirmation here is an administrator record, not a live provider verification. Recipient consent is a separate requirement.</p>
      <form className="studio-form" onSubmit={add}><div className="studio-fields">
        <label>Phone number<input name="phone" type="tel" required placeholder="+919000000001" /></label>
        <label>Name<input name="name" maxLength={100} /></label>
      </div><button className="secondary" disabled={busy}>Add destination</button></form>
      <details><summary>Import a small CSV</summary><p>Use columns <code>phone,name</code>. Imported numbers begin unverified and without consent.</p>
        <label>CSV file<input type="file" accept=".csv,text/csv" disabled={busy} onChange={event => {
          const file = event.target.files?.[0];
          if (file) void file.text().then(csv_text => run("/sandbox/contacts/import", { csv_text }));
          event.target.value = "";
        }} /></label></details>
      {error && <p className="dash-error" role="alert">{error}</p>}
      {source.data?.length ? <div className="table-scroll"><table><thead><tr>{["Destination", "Verification", "Consent", "Do not call", "Actions"].map(h => <th key={h}>{h}</th>)}</tr></thead><tbody>
        {source.data.map(contact => <tr key={contact.id}><td>{contact.name || "Unnamed"}<small className="cell-note">{contact.phone}</small></td>
          <td><span className="dash-pill" data-status={contact.state}>{contact.state}</span><small className="cell-note">{contact.verification_source === "manual" ? "Confirmed from console by admin" : contact.verification_source === "provider" ? "Confirmed by provider" : contact.provider_rejected ? "Provider rejected; reconfirm in console" : "Voice OTP required"}</small></td>
          <td>{contact.consent ? "Recorded" : "Missing"}</td><td>{contact.do_not_call ? "Blocked" : "No"}</td>
          <td><div className="record-actions">
            <button className="secondary" disabled={busy} onClick={() => void run(`/sandbox/contacts/${contact.id}/confirm`, { enabled: contact.verification_source === "unverified" })}>{contact.verification_source === "unverified" ? "Confirm in console" : "Revoke verification"}</button>
            <button className="secondary" disabled={busy} onClick={() => void run(`/sandbox/contacts/${contact.id}/consent`, { enabled: !contact.consent })}>{contact.consent ? "Revoke consent" : "Record consent"}</button>
            <button className="secondary" disabled={busy} onClick={() => void run(`/sandbox/contacts/${contact.id}/do-not-call`, { enabled: !contact.do_not_call })}>{contact.do_not_call ? "Remove DNC" : "Mark DNC"}</button>
          </div></td></tr>)}
      </tbody></table></div> : <Notice error={source.error} retry={source.reload}>Add a verified sandbox destination to begin.</Notice>}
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
