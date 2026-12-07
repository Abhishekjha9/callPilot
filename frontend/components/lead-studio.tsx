"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useState, type FormEvent } from "react";
import { api, formatDate, label, useResource, type Call } from "../lib/dashboard";
import { json, leadStatuses, message, type Agent, type Lead } from "../lib/studio";
import { CallTable, Heading, Notice } from "./dashboard";

type LeadPage = { items: Lead[]; total: number; page: number; page_size: number };

export function LeadDirectory() {
  const [filters, setFilters] = useState(new URLSearchParams());
  const [page, setPage] = useState(1);
  const agents = useResource<Agent[]>("/agents");
  const source = useResource<LeadPage>("/leads?" + new URLSearchParams({
    ...Object.fromEntries(filters), page: String(page),
  }), 10000);

  function filter(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const params = new URLSearchParams();
    new FormData(event.currentTarget).forEach((value, name) => { if (value) params.set(name, String(value)); });
    setPage(1);
    setFilters(params);
  }

  return <>
    <Heading title="Leads" description="Review customer needs and follow-up information from completed calls." />
    <section className="dash-card">
      <form className="call-filters" onSubmit={filter} onReset={() => { setPage(1); setFilters(new URLSearchParams()); }}>
        <label>Search<input name="q" placeholder="Name, service, or contact" /></label>
        <label>Status<select name="status"><option value="">All statuses</option>
          {leadStatuses.map(status => <option value={status} key={status}>{label(status)}</option>)}
        </select></label>
        <label>Agent<select name="agent_id"><option value="">All agents</option>
          {agents.data?.map(agent => <option key={agent.id} value={agent.id}>{agent.name}</option>)}
        </select></label>
        <label>Sort<select name="sort"><option value="newest">Newest first</option><option value="oldest">Oldest first</option>
          <option value="updated">Recently updated</option>
        </select></label>
        <button className="primary" type="submit">Apply filters</button>
        <button className="secondary" type="reset">Reset</button>
      </form>
      {!source.data ? <Notice error={source.error} retry={source.reload} /> : <>
        {source.data.items.length ? <div className="table-scroll"><table>
          <thead><tr>{["Lead", "Service", "Agent", "Status", "Follow-up", "Updated"].map(title => <th key={title} scope="col">{title}</th>)}</tr></thead>
          <tbody>{source.data.items.map(lead => <tr key={lead.id}>
            <td><Link href={"/dashboard/leads/" + lead.id}>{lead.name || lead.company || "Lead " + lead.id.slice(0, 8)}</Link></td>
            <td>{lead.service || "—"}</td><td>{lead.agent_name}</td>
            <td><span className="dash-pill">{label(lead.status)}</span></td>
            <td>{lead.follow_up_required ? "Required" : "—"}</td><td>{formatDate(lead.updated_at)}</td>
          </tr>)}</tbody>
        </table></div> : <Notice>No leads match the selected filters.</Notice>}
        <div className="pagination"><p>{source.data.total} leads · Page {page}</p>
          <button className="secondary" disabled={page === 1} onClick={() => setPage(page - 1)}>Previous</button>
          <button className="secondary" disabled={page * source.data.page_size >= source.data.total} onClick={() => setPage(page + 1)}>Next</button>
        </div>
      </>}
    </section>
  </>;
}

const fields = [
  ["name", "Name", "text", 120], ["email", "Email", "email", 254], ["phone", "Phone", "tel", 60],
  ["company", "Company", "text", 140], ["service", "Interested service", "text", 240],
  ["budget", "Budget", "text", 160], ["timeline", "Timeline", "text", 160],
] as const;

export function LeadDetail() {
  const { id } = useParams<{ id: string }>();
  const path = "/leads/" + encodeURIComponent(id);
  const result = useResource<Lead>(path);
  const calls = useResource<Call[]>(path + "/calls");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState(false);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const entries = Object.fromEntries(fields.map(([key]) => [key, String(data.get(key) ?? "").trim() || null]));
    setBusy(true);
    setError("");
    setSaved(false);
    try {
      await api(path, json("PUT", {
        ...entries, status: data.get("status"), follow_up_required: data.has("follow_up_required"),
        requirements: String(data.get("requirements") ?? "").trim() || null,
        summary: String(data.get("summary") ?? ""), notes: String(data.get("notes") ?? ""),
      }));
      setSaved(true);
      result.reload();
    } catch (reason) {
      setError(message(reason));
    } finally {
      setBusy(false);
    }
  }

  if (!result.data) return <Notice error={result.error} retry={result.reload} />;
  const lead = result.data;
  return <>
    <Link href="/dashboard/leads">← Leads</Link>
    <Heading title={lead.name || lead.company || "Lead " + lead.id.slice(0, 8)} description={
      lead.agent_name + " · Updated " + formatDate(lead.updated_at)
    } />
    {error && <p role="alert" className="dash-error">{error}</p>}
    {saved && <p role="status" className="saved-notice">Lead saved.</p>}
    <form className="studio-form" key={lead.updated_at} onSubmit={save}>
      <fieldset className="dash-card"><legend>Contact and project details</legend>
        <div className="studio-fields">{fields.map(([key, title, type, max]) => <label key={key}>
          {title}<input name={key} type={type} maxLength={max} defaultValue={lead[key] ?? ""} />
        </label>)}</div>
        <label>Project requirements<textarea rows={3} name="requirements" maxLength={3000} defaultValue={lead.requirements ?? ""} /></label>
      </fieldset>
      <fieldset className="dash-card"><legend>Follow-up</legend>
        <label>Lead status<select name="status" defaultValue={lead.status}>
          {leadStatuses.map(status => <option key={status} value={status}>{label(status)}</option>)}
        </select></label>
        <label className="studio-checkbox"><input name="follow_up_required" type="checkbox" defaultChecked={lead.follow_up_required} /> Follow-up required</label>
        <label>Lead summary<textarea rows={3} name="summary" maxLength={1500} defaultValue={lead.summary} /></label>
        <label>Follow-up notes<textarea rows={4} name="notes" maxLength={8000} defaultValue={lead.notes} /></label>
      </fieldset>
      <button type="submit" className="primary" disabled={busy}>{busy ? "Saving…" : "Save lead"}</button>
    </form>
    <section className="dash-card lead-calls"><h2>Associated calls and transcripts</h2>
      {calls.data ? <CallTable calls={calls.data} /> : <Notice error={calls.error} retry={calls.reload} />}
    </section>
  </>;
}
