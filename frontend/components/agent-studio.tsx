"use client";

import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useRef, useState, type FormEvent } from "react";
import { API, api, formatDate, useResource } from "../lib/dashboard";
import { json, message, receptionistInstructions, toolOptions, type Agent, type AgentInput, type Source, type ToolName } from "../lib/studio";
import { CallStudio } from "./call-studio";
import { Heading, Notice, useActiveOrganization } from "./dashboard";

const home = "/dashboard/agents";

function agentStatus(agent: Agent) {
  return agent.archived_at ? "Archived" : agent.active ? "Active" : "Inactive";
}

export function AgentDirectory() {
  const agents = useResource<Agent[]>("/agents");
  const canEdit = useActiveOrganization()?.role !== "member";
  return <>
    <div className="studio-heading"><Heading title="Agent Studio" description="Configure voice assistants and test them in the browser." />
      {canEdit && <Link className="primary studio-action" href={home + "/new"}>Create agent</Link>}</div>
    {!agents.data ? <Notice error={agents.error} retry={agents.reload} /> : !agents.data.length ? <section className="dash-card">
      <h2>No agents yet</h2><p>Your receptionists will appear here.</p>
      {canEdit && <Link href="/dashboard/setup">Set up your first receptionist</Link>}
    </section> : <div className="studio-cards">
      {agents.data.map(agent => <section className="dash-card" key={agent.id}>
        <div className="dashboard-heading">
          <h2><Link href={home + "/" + agent.id}>{agent.name}</Link></h2>
          <span className="dash-pill">{agentStatus(agent)}</span>
        </div>
        <p>{agent.organization}</p>
        {agent.description && <p className="scope-note">{agent.description}</p>}
        <div className="record-actions">
          {!agent.archived_at && <Link className="secondary" href={home + "/" + agent.id + "/test"}>Test agent</Link>}
          <Link href={"/dashboard/calls?agent=" + agent.id}>View calls</Link>
        </div>
      </section>)}
    </div>}
  </>;
}

export function NewAgent() {
  return <AgentEditor />;
}

export function AgentEditPage() {
  const { id } = useParams<{ id: string }>();
  const source = useResource<Agent>("/agents/" + encodeURIComponent(id));
  if (!source.data) return <Notice error={source.error} retry={source.reload} />;
  if (source.data.archived_at) return <Notice>This agent is archived. Duplicate it to make an editable copy.</Notice>;
  return <AgentEditor key={id} initial={source.data} />;
}

function AgentEditor({ initial }: { initial?: Agent }) {
  const router = useRouter();
  const voices = useResource<string[]>("/agents/voices");
  const cloudVoices = useResource<{ id: string; name: string; gender: string; style: string }[]>("/agents/cloud-voices");
  const knowledge = useResource<Source[]>("/knowledge");
  const [saving, setSaving] = useState(false);
  const [selectedVoice, setSelectedVoice] = useState(initial?.voice ?? "aura-2-thalia-en");
  const [previewing, setPreviewing] = useState("");
  const [previewError, setPreviewError] = useState("");
  const [previewUrl, setPreviewUrl] = useState("");
  const previewCache = useRef(new Map<string, string>());
  const [error, setError] = useState("");

  async function preview(voice: string) {
    setPreviewError("");
    setPreviewing(voice);
    try {
      let url = previewCache.current.get(voice);
      if (!url) {
        const response = await fetch(API + "/api/agents/voice-preview", { method: "POST", credentials: "include",
          headers: { "Content-Type": "application/json" }, body: JSON.stringify({ voice }) });
        if (!response.ok) throw new Error("Voice preview is unavailable. Please try again.");
        url = URL.createObjectURL(await response.blob());
        previewCache.current.set(voice, url);
      }
      setPreviewUrl(url);
      try { await new Audio(url).play(); }
      catch { setPreviewError("Preview is ready. Press play below to listen."); }
    } catch (reason) { setPreviewError(message(reason)); }
    finally { setPreviewing(""); }
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const text = (key: string) => String(data.get(key) ?? "");
    const payload: AgentInput = {
      name: text("name"), organization: text("organization"), description: text("description"),
      system_prompt: text("system_prompt"), tone: text("tone"), objectives: text("objectives"),
      voice: selectedVoice, greeting: text("greeting"), language: "en",
      max_duration_seconds: Number(text("max_duration_seconds")), active: initial?.is_default || data.has("active"),
      knowledge_ids: data.getAll("knowledge").map(String),
      tools: data.getAll("tools").map(String) as ToolName[],
    };
    setSaving(true);
    setError("");
    try {
      const agent = await api<Agent>("/agents" + (initial ? "/" + initial.id : ""), json(initial ? "PUT" : "POST", payload));
      router.push(home + "/" + agent.id + "?saved=1");
    } catch (reason) {
      setError(message(reason));
    } finally {
      setSaving(false);
    }
  }

  return <>
    <Link href={initial ? home + "/" + initial.id : home}>← {initial ? initial.name : "Agent Studio"}</Link>
    <Heading title={initial ? "Edit " + initial.name : "Create agent"} description="Changes apply to new calls after you save." />
    {error && <p className="dash-error" role="alert">{error}</p>}
    <form onSubmit={save} className="studio-form">
      <fieldset className="dash-card"><legend>Identity</legend>
        <div className="studio-fields">
          <label>Name<input name="name" required maxLength={80} defaultValue={initial?.name} /></label>
          <label>Business name<input name="organization" required maxLength={120} defaultValue={initial?.organization} /></label>
        </div>
        <label>Description<textarea name="description" rows={2} maxLength={2000} defaultValue={initial?.description} /></label>
      </fieldset>
      <fieldset className="dash-card"><legend>Receptionist behavior</legend>
        <label>First greeting<textarea name="greeting" required rows={2} maxLength={500} defaultValue={initial?.greeting} /></label>
        <label>System instructions<textarea name="system_prompt" required rows={7} maxLength={8000}
          defaultValue={initial?.system_prompt ?? receptionistInstructions} /></label>
        <label>Personality and response style<input name="tone" maxLength={120} defaultValue={initial?.tone} placeholder="Warm, concise, and curious" /></label>
        <label>Conversation objective<textarea name="objectives" rows={3} maxLength={3000} defaultValue={initial?.objectives} /></label>
      </fieldset>
      <fieldset className="dash-card"><legend>Voice</legend>
        <p className="scope-note">Deepgram Aura-2 voices are used for browser and Teler conversations in cloud mode. A local Piper voice is used only when inference runs locally; with cloud inference it falls back to the default Deepgram voice, and in local mode an Aura voice falls back to the default Piper voice.</p>
        {!cloudVoices.data ? <Notice error={cloudVoices.error} retry={cloudVoices.reload} /> : <div className="voice-options">
          {cloudVoices.data.map(voice => <div className="voice-card" data-selected={selectedVoice === voice.id} key={voice.id}>
            <label><input type="radio" name="voice" value={voice.id} checked={selectedVoice === voice.id} onChange={() => setSelectedVoice(voice.id)} />
              <strong>{voice.name}</strong><span>{voice.gender} · {voice.style}</span></label>
            <button className="secondary" type="button" disabled={!!previewing} onClick={() => void preview(voice.id)}>
              {previewing === voice.id ? "Loading…" : "Preview voice"}</button>
          </div>)}
        </div>}
        {previewError && <p role="alert" className="dash-error">{previewError}</p>}
        {previewUrl && <audio aria-label="Voice preview" controls src={previewUrl} />}
        {voices.data && <label>Local Piper voice<select value={selectedVoice.startsWith("aura-") ? "" : selectedVoice}
          onChange={event => setSelectedVoice(event.target.value)}><option value="">Choose a local voice</option>
          {voices.data.map(voice => <option value={voice} key={voice}>{voice}</option>)}
        </select></label>}
      </fieldset>
      <fieldset className="dash-card"><legend>Knowledge</legend>
        {knowledge.data ? knowledge.data.length ? <div className="studio-options">
          {knowledge.data.map(source => <label key={source.id} className="studio-checkbox">
            <input type="checkbox" name="knowledge" value={source.id} defaultChecked={initial?.knowledge_ids.includes(source.id)} />
            {source.name}
          </label>)}
        </div> : <p>No sources yet. <Link href="/dashboard/knowledge">Add knowledge</Link></p>
          : <Notice error={knowledge.error} retry={knowledge.reload} />}
      </fieldset>
      <fieldset className="dash-card"><legend>Business tools</legend>
        <p className="scope-note">Tools run on the backend with validated inputs. Bookings are made only after the agent reads
          the details back and the caller clearly says yes. Set working hours on the agent&apos;s scheduling page.</p>
        <div className="studio-options">
          {toolOptions.map(tool => <label key={tool.name} className="studio-checkbox">
            <input type="checkbox" name="tools" value={tool.name} defaultChecked={initial?.tools?.includes(tool.name)} />
            {tool.label}{tool.requires && <small className="tool-requires">needs {toolOptions.find(t => t.name === tool.requires)?.label.toLowerCase()}</small>}
          </label>)}
        </div>
      </fieldset>
      <fieldset className="dash-card"><legend>Call settings</legend>
        <label>Maximum conversation duration in seconds<input type="number" name="max_duration_seconds" required min={30} max={7200}
          defaultValue={initial?.max_duration_seconds ?? 900} /></label>
        <label className="studio-checkbox"><input type="checkbox" name="active" defaultChecked={initial?.active ?? true}
          disabled={initial?.is_default} /> Active and available for calls</label>
      </fieldset>
      <button className="primary" disabled={saving || !cloudVoices.data || !knowledge.data} type="submit">
        {saving ? "Saving…" : "Save agent"}
      </button>
    </form>
  </>;
}

export function AgentDetail({ saved }: { saved?: boolean }) {
  const { id } = useParams<{ id: string }>();
  const router = useRouter();
  const path = "/agents/" + encodeURIComponent(id);
  const source = useResource<Agent>(path);
  const knowledge = useResource<Source[]>("/knowledge");
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function action(operation: "duplicate" | "archive") {
    setError("");
    setBusy(true);
    try {
      const updated = await api<Agent>(path + "/" + operation, json("POST"));
      if (operation === "duplicate") router.push(home + "/" + updated.id + "/edit");
      else {
        setConfirm(false);
        source.reload();
      }
    } catch (reason) {
      setError(message(reason));
    } finally {
      setBusy(false);
    }
  }

  if (!source.data) return <Notice error={source.error} retry={source.reload} />;
  const agent = source.data;
  return <>
    <Link href={home}>← Agent Studio</Link>
    <Heading title={agent.name} description={agent.organization} />
    {saved && <p role="status" className="saved-notice">Agent saved.</p>}
    {error && <p role="alert" className="dash-error">{error}</p>}
    <div className="studio-toolbar">
      {!agent.archived_at && <>
        <Link className="primary studio-action" href={home + "/" + id + "/test"}>Test agent</Link>
        <Link className="secondary" href={home + "/" + id + "/edit"}>Edit agent</Link>
      </>}
      <button className="secondary" disabled={busy} onClick={() => void action("duplicate")}>Duplicate</button>
      <Link className="secondary" href={"/dashboard/calls?agent=" + id}>View associated calls</Link>
      <Link className="secondary" href={home + "/" + id + "/scheduling"}>Scheduling</Link>
      {!agent.archived_at && !agent.is_default && <button className="danger" disabled={busy} onClick={() => setConfirm(true)}>Archive</button>}
    </div>
    {confirm && <section className="dash-card"><p>Archive this agent? Its call history will remain available.</p>
      <div className="record-actions"><button className="danger" disabled={busy} onClick={() => void action("archive")}>Confirm archive</button>
        <button className="secondary" onClick={() => setConfirm(false)}>Cancel</button></div>
    </section>}
    <section className="dash-card">
      <h2>Configuration</h2>
      <dl className="detail-grid">
        <div><dt>Status</dt><dd>{agentStatus(agent)}</dd></div>
        <div><dt>Voice</dt><dd>{agent.voice}</dd></div>
        <div><dt>Language</dt><dd>English</dd></div>
        <div><dt>Call limit</dt><dd>{agent.max_duration_seconds} seconds</dd></div>
        <div><dt>Updated</dt><dd>{formatDate(agent.updated_at)}</dd></div>
      </dl>
      {agent.description && <p className="scope-note">{agent.description}</p>}
      <h3>Greeting</h3><p>{agent.greeting}</p>
      <h3>System prompt</h3><p className="preserve-text">{agent.system_prompt}</p>
      {agent.objectives && <><h3>Objectives</h3><p>{agent.objectives}</p></>}
      {agent.tone && <><h3>Tone</h3><p>{agent.tone}</p></>}
      <h3>Tools</h3>
      {agent.tools.length ? <ul>{agent.tools.map(tool => <li key={tool}>
        {toolOptions.find(option => option.name === tool)?.label ?? tool}
      </li>)}</ul> : <p>No tools enabled.</p>}
      <h3>Knowledge sources</h3>
      {agent.knowledge_ids.length ? <ul>
        {agent.knowledge_ids.map(sourceId => <li key={sourceId}><Link href={"/dashboard/knowledge/" + sourceId}>
          {knowledge.data?.find(item => item.id === sourceId)?.name ?? "Knowledge source"}
        </Link></li>)}
      </ul> : <p>No sources associated.</p>}
    </section>
  </>;
}

export function AgentTest() {
  const { id } = useParams<{ id: string }>();
  const source = useResource<Agent>("/agents/" + encodeURIComponent(id));
  if (!source.data) return <Notice error={source.error} retry={source.reload} />;
  if (source.data.archived_at) return <Notice>This agent is archived.</Notice>;
  return <>
    <Link href={home + "/" + id}>← {source.data.name}</Link>
    <CallStudio target={source.data} embedded />
  </>;
}
