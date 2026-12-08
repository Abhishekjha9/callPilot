"use client";

import { useParams } from "next/navigation";
import { useEffect, useState, type FormEvent } from "react";
import { api, formatDate, useResource } from "../lib/dashboard";
import { json, message, type Agent, type Source } from "../lib/studio";
import { Heading, Notice, useActiveOrganization } from "./dashboard";

type Detail = Source & { content: string; preview: string; agent_ids: string[] };
type Form = { name: string; category: string; content: string; enabled: boolean; agent_ids: string[] };
const blank = (): Form => ({ name: "", category: "General", content: "", enabled: true, agent_ids: [] });

export function KnowledgeDirectory() { return <Workspace />; }
export function KnowledgeDetail() {
  const { id } = useParams<{ id: string }>();
  return <Workspace initialId={id} />;
}

function Workspace({ initialId }: { initialId?: string }) {
  const [query, setQuery] = useState("");
  const [search, setSearch] = useState("");
  useEffect(() => {
    const timer = setTimeout(() => setSearch(query.trim()), 250);
    return () => clearTimeout(timer);
  }, [query]);
  // Searching matches titles, categories and full document text through the same PostgreSQL index agents use.
  const sources = useResource<Source[]>(search ? "/knowledge?q=" + encodeURIComponent(search) : "/knowledge");
  const agents = useResource<Agent[]>("/agents");
  const [selected, setSelected] = useState<string | null>(initialId ?? null);
  const detail = useResource<Detail>(selected ? "/knowledge/" + selected : "/knowledge/none");
  const [form, setForm] = useState<Form>(blank);
  const [category, setCategory] = useState("");
  const [busy, setBusy] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const canEdit = useActiveOrganization()?.role !== "member";
  useEffect(() => {
    if (!selected || detail.data?.id !== selected) return;
    const data = detail.data;
    const frame = requestAnimationFrame(() => setForm({ name: data.name, category: data.category,
      content: data.content, enabled: data.enabled, agent_ids: data.agent_ids }));
    return () => cancelAnimationFrame(frame);
  }, [selected, detail.data]);
  const categories = [...new Set(sources.data?.map(item => item.category) ?? [])].sort();
  const filtered = (sources.data ?? []).filter(item => !category || item.category === category);

  async function save(event: FormEvent) {
    event.preventDefault(); setBusy(true); setError(""); setNotice("");
    try {
      const saved = await api<Source>(selected ? "/knowledge/" + selected + "/entry" : "/knowledge/entries",
        json(selected ? "PUT" : "POST", form));
      await api("/knowledge/" + saved.id + "/agents", json("PUT", { agent_ids: form.agent_ids }));
      setSelected(saved.id); sources.reload(); detail.reload(); setNotice("Knowledge saved and search index updated.");
    } catch (reason) { setError(message(reason)); }
    finally { setBusy(false); }
  }

  async function remove() {
    if (!selected) return;
    setBusy(true); setError("");
    try {
      await api("/knowledge/" + selected, json("DELETE"));
      setSelected(null); setForm(blank()); setConfirm(false); sources.reload(); setNotice("Knowledge deleted.");
    } catch (reason) { setError(message(reason)); }
    finally { setBusy(false); }
  }

  return <>
    <div className="studio-heading"><Heading title="Knowledge base" description="Business facts your agents can use during a conversation." />
      {canEdit && <button className="primary" onClick={() => { setSelected(null); setForm(blank()); setConfirm(false); }}>New document</button>}
    </div>
    {notice && <p className="saved-notice" role="status">{notice}</p>}
    {error && <p className="dash-error" role="alert">{error}</p>}
    <div className="knowledge-layout">
      <aside className="knowledge-list dash-card">
        <div className="knowledge-search"><input aria-label="Search knowledge" placeholder="Search titles and content" value={query}
          onChange={event => setQuery(event.target.value)} />
          <select aria-label="Filter category" value={category} onChange={event => setCategory(event.target.value)}>
            <option value="">All categories</option>{categories.map(item => <option key={item}>{item}</option>)}</select></div>
        {!sources.data ? <Notice error={sources.error} retry={sources.reload} /> : filtered.length ? filtered.map(item =>
          <button className="knowledge-item" data-selected={selected === item.id} key={item.id}
            onClick={() => { setSelected(item.id); setConfirm(false); }}>
            <strong>{item.name}</strong><span>{item.category} · {item.enabled ? "Enabled" : "Disabled"}</span>
            <small>Updated {formatDate(item.updated_at)}</small>
          </button>) : <p className="scope-note">No matching documents.</p>}
      </aside>
      <form className="knowledge-editor dash-card studio-form" onSubmit={save}>
        <div className="dashboard-heading"><h2>{selected ? "Edit document" : "New document"}</h2></div>
        {selected && !detail.data ? <Notice error={detail.error} retry={detail.reload} /> : <>
          <div className="studio-fields"><label>Title<input required maxLength={150} disabled={!canEdit} value={form.name}
            onChange={event => setForm({ ...form, name: event.target.value })} /></label>
            <label>Category<input required maxLength={80} disabled={!canEdit} value={form.category}
              onChange={event => setForm({ ...form, category: event.target.value })} /></label></div>
          <label>Content · plain text or Markdown<textarea required rows={18} maxLength={300000} disabled={!canEdit}
            value={form.content} onChange={event => setForm({ ...form, content: event.target.value })}
            placeholder="Write opening hours, services, policies, and answers here." /></label>
          <label className="studio-checkbox"><input type="checkbox" disabled={!canEdit} checked={form.enabled}
            onChange={event => setForm({ ...form, enabled: event.target.checked })} /> Enable in agent retrieval</label>
          <h3>Assigned agents</h3>
          <div className="studio-options">{agents.data?.filter(agent => !agent.archived_at).map(agent =>
            <label className="studio-checkbox" key={agent.id}><input type="checkbox" disabled={!canEdit}
              checked={form.agent_ids.includes(agent.id)} onChange={event => setForm({ ...form,
                agent_ids: event.target.checked ? [...form.agent_ids, agent.id] : form.agent_ids.filter(id => id !== agent.id) })} />{agent.name}</label>)}</div>
          <div className="record-actions">{canEdit && <button className="primary" type="submit" disabled={busy}>{busy ? "Saving…" : "Save document"}</button>}
            {selected && canEdit && <button type="button" className="danger" onClick={() => setConfirm(true)} disabled={busy}>Delete</button>}</div>
          {selected && detail.data && <p className="scope-note">Revision {detail.data.revision} · Last updated {formatDate(detail.data.updated_at)}</p>}
        </>}
        {confirm && <div className="confirm-inline"><p>Delete this document and remove it from assigned agents?</p>
          <button type="button" className="danger" disabled={busy} onClick={() => void remove()}>Confirm delete</button>
          <button type="button" className="secondary" onClick={() => setConfirm(false)}>Cancel</button></div>}
      </form>
    </div>
  </>;
}
