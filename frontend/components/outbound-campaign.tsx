"use client";

import Link from "next/link";
import { useRef, useState, type FormEvent } from "react";
import { api, label, useResource } from "../lib/dashboard";
import { json, message, type Agent } from "../lib/studio";
import { CallStudio } from "./call-studio";
import { Notice } from "./dashboard";

type Contact = {
  id: string;
  extension: string;
  name: string;
  scenario: "answer" | "no_answer" | "retry_once";
  status: "queued" | "retry" | "waiting" | "in_progress" | "completed" | "failed" | "cancelled";
  attempts: number;
  call_id: string | null;
};
type Campaign = {
  status: "draft" | "running" | "paused" | "stopped" | "completed";
  mode: "scripted" | "voice";
  agent_id: string | null;
  max_attempts: number;
  contacts: Contact[];
};

const path = "/outbound";
const scenarios = { answer: "Answer", no_answer: "No answer", retry_once: "Answer on retry" };
const states: Partial<Record<Contact["status"], string>> = { retry: "Retry scheduled", waiting: "Waiting for browser" };

function statusLabel(status: string) {
  return status[0].toUpperCase() + label(status).slice(1);
}

export function OutboundCampaignPanel({ agents }: { agents: Agent[] }) {
  const source = useResource<Campaign>(path, 1500);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [callingMode, setCallingMode] = useState<"local" | "sip" | "voice">("local");
  const realCall = callingMode !== "local";
  const availableAgents = agents.filter(agent => agent.active && !agent.archived_at);
  const campaign = source.data;

  async function run(endpoint: string, method: "POST" | "DELETE", data?: object) {
    setBusy(true);
    setError("");
    try {
      await api(path + endpoint, json(method, data));
      source.reload();
      return true;
    } catch (reason) {
      setError(message(reason));
      return false;
    } finally {
      setBusy(false);
    }
  }

  function add(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    void run("/contacts", "POST", Object.fromEntries(new FormData(form))).then(ok => { if (ok) form.reset(); });
  }

  function start(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!campaign) return;
    const fields = new FormData(event.currentTarget);
    void run("/start", "POST", {
      agent_id: fields.get("agent_id") ?? campaign.agent_id,
      mode: fields.get("mode") ?? campaign.mode,
      max_attempts: Number(fields.get("max_attempts") ?? campaign.max_attempts),
    });
  }

  if (!campaign) return <Notice error={source.error} retry={source.reload} />;
  const settingsLocked = campaign.status === "running" || campaign.status === "paused";
  const active = campaign.contacts.find(contact => contact.status === "waiting" || contact.status === "in_progress");
  const voiceAgent = agents.find(agent => agent.id === campaign.agent_id);
  const queued = campaign.contacts.filter(contact => contact.status === "queued" || contact.status === "retry").length;
  const joinable = active && voiceAgent && (campaign.status === "running" || active.status === "in_progress");
  return <section className="dash-card">
    <div className="dashboard-heading">
      <h2>Outbound campaign</h2>
      <span className="dash-pill" role="status">{statusLabel(campaign.status)} · {queued} in queue</span>
    </div>
    <label>Calling mode <select value={callingMode} onChange={event => setCallingMode(event.target.value as typeof callingMode)}>
      <option value="local">Mock / Browser Test</option><option value="sip">SIP test · real call</option>
      <option value="voice">Vobiz Voice API · real call</option>
    </select></label>
    <p className="scope-note">{realCall
      ? "A real-call test uses the next queue slot and calls only the server-configured test mobile."
      : "Use four-digit mock extensions. Browser Test requires someone to join as the recipient."}</p>
    {error && <p className="dash-error" role="alert">{error}</p>}
    {realCall ? <RealCallControls key={callingMode} mode={callingMode} agents={availableAgents} contact={campaign.contacts.find(row => row.status === "queued")}
      reload={source.reload} blocked={settingsLocked} /> : <>
    <form className="studio-form" onSubmit={start} key={campaign.agent_id + ":" + campaign.mode + ":" + campaign.max_attempts}>
      <div className="studio-fields">
        <label>Calling agent<select name="agent_id" required disabled={settingsLocked} defaultValue={campaign.agent_id ?? ""}>
          <option value="" disabled>Choose an agent</option>
          {settingsLocked && voiceAgent && !availableAgents.includes(voiceAgent) &&
            <option value={voiceAgent.id}>{voiceAgent.name}</option>}
          {availableAgents.map(agent => <option key={agent.id} value={agent.id}>{agent.name}</option>)}
        </select></label>
        <label>Simulation<select name="mode" disabled={settingsLocked} defaultValue={campaign.mode}>
          <option value="scripted">Automatic scripted calls</option>
          <option value="voice">Browser voice and recording</option>
        </select></label>
        <label>Maximum attempts per contact<input name="max_attempts" type="number" min={1} max={4}
          required disabled={settingsLocked} defaultValue={campaign.max_attempts} /></label>
      </div>
      <div className="record-actions">
        {campaign.status !== "running" && <button className="primary" type="submit"
          disabled={busy || (campaign.status !== "paused" && (!queued || !availableAgents.length))}>
          {campaign.status === "paused" ? "Resume campaign" : "Start campaign"}
        </button>}
        {campaign.status === "running" && <button type="button" className="secondary" disabled={busy}
          onClick={() => void run("/pause", "POST")}>Pause campaign</button>}
        {settingsLocked && <button type="button" className="danger" disabled={busy}
          onClick={() => void run("/stop", "POST")}>Stop campaign</button>}
      </div>
    </form>
    {joinable && <CallStudio key={active.id} target={voiceAgent} embedded outboundContact={active.id} />}
    </>}
    <form className="studio-form" onSubmit={add}>
      <h3>Mock contacts</h3>
      <div className="studio-fields">
        <label>Mock extension<input name="extension" inputMode="numeric" required pattern="[0-9]{4}" maxLength={4}
          placeholder="4101" /></label>
        <label>Contact name<input name="name" maxLength={100} /></label>
        <label>Mock outcome<select name="scenario">
          {Object.entries(scenarios).map(([value, name]) => <option key={value} value={value}>{name}</option>)}
        </select></label>
      </div>
      <button className="secondary" disabled={busy}>Add mock contact</button>
    </form>
    {campaign.contacts.length ? <div className="table-scroll"><table>
      <thead><tr>{["Extension", "Contact", "Mock outcome", "Status", "Attempts", "Latest call", "Actions"].map(field =>
        <th key={field} scope="col">{field}</th>)}</tr></thead>
      <tbody>{campaign.contacts.map(contact => <tr key={contact.id}>
        <td>{contact.extension}</td><td>{contact.name || "—"}</td><td>{scenarios[contact.scenario]}</td>
        <td>{states[contact.status] ?? statusLabel(contact.status)}</td><td>{contact.attempts}</td>
        <td>{contact.call_id ? <Link href={"/dashboard/calls/" + contact.call_id}>View call</Link> : "—"}</td>
        <td><button className="secondary" disabled={busy || active?.id === contact.id}
          aria-label={"Remove mock extension " + contact.extension} onClick={() => void run("/contacts/" + contact.id, "DELETE")}>
          Remove
        </button></td>
      </tr>)}</tbody>
    </table></div> : <Notice>Add a mock extension to queue your first simulated call.</Notice>}
  </section>;
}


type SipCall = { call_id: string; status: string; reason?: string };

function RealCallControls({ agents, contact, reload, blocked, mode }: {
  mode: "sip" | "voice"; agents: Agent[]; contact?: Contact; reload: () => void; blocked: boolean;
}) {
  const route = "/outbound/" + mode;
  const title = mode === "sip" ? "SIP" : "Voice API";
  const readiness = useResource<{ready:boolean; message:string}>(route + "/readiness");
  const latest = useResource<SipCall | null>(route + "/current", 1500);
  const [accepted, setAccepted] = useState<SipCall>();
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const requestId = useRef<string | undefined>(undefined);
  const current = (latest.data?.call_id === accepted?.call_id ? latest.data : accepted) ?? latest.data;
  const open = current && ["dialing", "ringing", "answered"].includes(current.status);

  async function dial(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!contact || !confirmed || busy || !readiness.data?.ready || open) return;
    requestId.current ??= crypto.randomUUID();
    const fields = new FormData(event.currentTarget);
    setBusy(true);
    setError("");
    try {
      const result = await api<SipCall>(route + "/start", json("POST", {
        contact_id: contact.id, agent_id: fields.get("agent_id"),
        request_id: requestId.current, confirm_real_call: true,
      }));
      setAccepted(result);
      setConfirmed(false);
      requestId.current = undefined;
      latest.reload();
      reload();
    } catch (reason) {
      setError(message(reason));
    } finally {
      setBusy(false);
    }
  }

  async function hangup(id: string) {
    setBusy(true);
    setError("");
    try {
      setAccepted(await api<SipCall>(route + "/calls/" + id + "/hangup", json("POST")));
      latest.reload();
      reload();
    } catch (reason) {
      setError(message(reason));
    } finally {
      setBusy(false);
    }
  }

  return <form className="studio-form" onSubmit={dial}>
    <p role="status">{readiness.data?.message ?? readiness.error ?? "Checking " + title + " readiness…"}</p>
    {error && <p className="dash-error" role="alert">{error}</p>}
    <label>{title} calling agent<select name="agent_id" required>
      {agents.map(agent => <option key={agent.id} value={agent.id}>{agent.name}</option>)}
    </select></label>
    {blocked && <p>Stop or finish the local campaign before starting a real-call test.</p>}
    <p>{contact ? "Next queue slot: " + contact.extension : "Add a mock extension to reserve a queue slot."}</p>
    <label className="studio-checkbox"><input type="checkbox" checked={confirmed}
      onChange={event => setConfirmed(event.target.checked)} /> Place one real call to my configured test mobile</label>
    <div className="record-actions">
      <button className="primary" disabled={busy || blocked || !confirmed || !contact || !agents.length || !readiness.data?.ready || Boolean(open)}>
        Start Calling
      </button>
      {open && <button type="button" className="danger" disabled={busy} onClick={() => void hangup(current.call_id)}>Hang up</button>}
      <button type="button" className="secondary" onClick={readiness.reload}>Check {title} readiness</button>
    </div>
    {current && <p role="status">{title} test {statusLabel(current.status)} · <Link href={"/dashboard/calls/" + current.call_id}>Call details</Link>
      {current.reason && " · " + label(current.reason.replace(/^sip_/, ""))}</p>}
  </form>;
}
