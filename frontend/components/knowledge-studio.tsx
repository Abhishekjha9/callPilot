"use client";

import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useState, type FormEvent } from "react";
import { api, formatDate, useResource } from "../lib/dashboard";
import { json, message, textKnowledge, type Agent, type Source } from "../lib/studio";
import { EditorMode } from "./editor-mode";
import { Heading, Notice, useActiveOrganization } from "./dashboard";

const home = "/dashboard/knowledge";
type SourceDetail = Source & { preview: string; agent_ids: string[] };

export function KnowledgeDirectory() {
  const sources = useResource<Source[]>("/knowledge");
  const [show, setShow] = useState(false);
  const canEdit = useActiveOrganization()?.role !== "member";
  return <>
    <div className="studio-heading">
      <Heading title="Knowledge base" description="Add business documents and FAQs to ground agent answers." />
      {canEdit && <button className="primary" onClick={() => setShow(!show)} aria-expanded={show}>{show ? "Close form" : "Add knowledge"}</button>}
    </div>
    {show && <UploadSource />}
    {!sources.data ? <Notice error={sources.error} retry={sources.reload} /> : sources.data.length ?
      <div className="studio-cards">{sources.data.map(source => <section key={source.id} className="dash-card">
        <div className="dashboard-heading">
          <h2><Link href={home + "/" + source.id}>{source.name}</Link></h2>
          <span className="dash-pill">{source.status}</span>
        </div>
        <p>{source.kind.toUpperCase()} · Updated {formatDate(source.updated_at)}</p>
      </section>)}</div> : <section className="dash-card"><h2>No knowledge yet</h2>
        <p>Start with opening hours, services, or questions callers ask often.</p>
        {canEdit && !show && <button className="secondary" onClick={() => setShow(true)}>Write your first source</button>}
      </section>}
  </>;
}

function UploadSource({ initial, onSaved }: { initial?: Source; onSaved?: () => void }) {
  const router = useRouter();
  const [advanced, setAdvanced] = useState(false);
  const [kind, setKind] = useState(initial && initial.kind !== "faq" ? "file" : "faq");
  const faq = !advanced || kind === "faq";
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function upload(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const name = String(form.get("name") ?? "");
    const contents = form.get("file");
    if (!faq && (!(contents instanceof File) || !contents.name)) {
      setError("Choose a PDF, Markdown, or TXT file.");
      return;
    }
    const method = initial ? "PUT" : "POST";
    const request = faq ? textKnowledge(String(form.get("faq") ?? ""), method)
      : { method, body: contents as File, signal: AbortSignal.timeout(25000) };
    if (request.body instanceof Blob && request.body.size > 8 * 1024 * 1024) {
      setError("Select a file under 8 MiB.");
      return;
    }
    const filename = faq ? "faq.txt" : (contents as File).name;
    const params = new URLSearchParams({ name, filename, faq: String(faq) });
    setBusy(true);
    setError("");
    try {
      const saved = await api<Source>("/knowledge" + (initial ? "/" + initial.id : "") + "?" + params, request);
      if (onSaved) onSaved();
      else router.push(home + "/" + saved.id);
    } catch (reason) {
      setError(message(reason));
    } finally {
      setBusy(false);
    }
  }

  return <form className="dash-card studio-form" onSubmit={upload}>
    <h2>{initial ? "Replace source" : "Add knowledge source"}</h2>
    <label>Source name<input name="name" required maxLength={150} defaultValue={initial?.name} /></label>
    <EditorMode advanced={advanced} onChange={setAdvanced} />
    {advanced && <label>Content type<select value={kind} onChange={event => setKind(event.target.value)}>
      <option value="file">Document</option><option value="faq">Manual FAQ or plain text</option>
    </select></label>}
    <div hidden={faq}><label>Document<input name="file" required={!faq} disabled={faq} type="file" accept=".pdf,.txt,.md,.markdown" /></label></div>
    <div hidden={!faq}><label>Business information or FAQs<textarea name="faq" required={faq} disabled={!faq} rows={7}
      maxLength={300000} placeholder="Example: What are your opening hours? We’re open Monday to Friday, 9 am to 5 pm." /></label></div>
    {error && <p role="alert" className="dash-error">{error}</p>}
    {busy && <p role="status">Processing source…</p>}
    <button className="primary" disabled={busy} type="submit">{initial ? "Save replacement" : "Add source"}</button>
  </form>;
}

export function KnowledgeDetail() {
  const { id } = useParams<{ id: string }>();
  const router = useRouter();
  const path = "/knowledge/" + encodeURIComponent(id);
  const source = useResource<SourceDetail>(path);
  const agents = useResource<Agent[]>("/agents");
  const [replacing, setReplacing] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function action(method: "PUT" | "DELETE", agentIds?: string[]) {
    setBusy(true);
    setError("");
    try {
      if (method === "DELETE") {
        await api(path, json("DELETE"));
        router.push(home);
      } else {
        await api(path + "/agents", json("PUT", { agent_ids: agentIds }));
        setStatus("Agent associations saved.");
        source.reload();
      }
    } catch (reason) {
      setError(message(reason));
    } finally {
      setBusy(false);
    }
  }

  if (!source.data) return <Notice error={source.error} retry={source.reload} />;
  const entry = source.data;
  const available = agents.data?.filter(agent => !agent.archived_at);
  return <>
    <Link href={home}>← Knowledge base</Link>
    <Heading title={entry.name} description={entry.filename + " · Revision " + entry.revision} />
    <div className="studio-toolbar">
      <span className="dash-pill">{entry.status}</span>
      <button className="secondary" onClick={() => setReplacing(!replacing)} aria-expanded={replacing}>Replace source</button>
      <button className="danger" onClick={() => setConfirm(true)} disabled={busy}>Delete source</button>
    </div>
    {error && <p role="alert" className="dash-error">{error}</p>}
    {status && <p role="status" className="saved-notice">{status}</p>}
    {confirm && <section className="dash-card">
      <p>Delete this source and all its revisions? Agents will lose access to its content.</p>
      <div className="record-actions"><button className="danger" disabled={busy} onClick={() => void action("DELETE")}>Confirm deletion</button>
        <button className="secondary" onClick={() => setConfirm(false)}>Cancel</button></div>
    </section>}
    {replacing && <UploadSource initial={entry} onSaved={() => { setReplacing(false); setStatus("Replacement saved."); source.reload(); }} />}
    <section className="dash-card">
      <h2>Source preview</h2>
      <p className="preserve-text scope-note">{entry.preview}</p>
    </section>
    <form className="dash-card studio-form" key={entry.agent_ids.join(",")} onSubmit={event => {
      event.preventDefault();
      void action("PUT", new FormData(event.currentTarget).getAll("agents").map(String));
    }}>
      <h2>Associated agents</h2>
      {!available ? <Notice error={agents.error} retry={agents.reload} /> : available.map(agent => <label className="studio-checkbox" key={agent.id}>
        <input type="checkbox" name="agents" value={agent.id} defaultChecked={entry.agent_ids.includes(agent.id)} />
        {agent.name}
      </label>)}
      <button className="primary" type="submit" disabled={busy || !available}>Save associations</button>
    </form>
  </>;
}
