"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useMemo, useState, type FormEvent } from "react";
import { api, formatDate, label, useResource } from "../lib/dashboard";
import {
  json, message, toolOptions, weekdays,
  type Agent, type Appointment, type AppointmentDetail, type Scheduling, type Slot, type ToolActivity,
} from "../lib/studio";
import { Heading, Notice } from "./dashboard";

type Rule = Scheduling["rules"][number];
type Exception = Scheduling["exceptions"][number];

function zones(current: string) {
  const supported = (Intl as unknown as { supportedValuesOf?: (key: string) => string[] }).supportedValuesOf?.("timeZone") ?? [];
  return Array.from(new Set(["UTC", current, ...supported])).sort();
}

const hhmm = (value: string | null) => value ? value.slice(0, 5) : "";

export function SchedulingPage() {
  const { id } = useParams<{ id: string }>();
  const agent = useResource<Agent>("/agents/" + encodeURIComponent(id));
  const source = useResource<Scheduling>("/agents/" + encodeURIComponent(id) + "/scheduling");
  if (!agent.data || !source.data) return <Notice error={agent.error || source.error} retry={() => { agent.reload(); source.reload(); }} />;
  return <>
    <Link href={"/dashboard/agents/" + id}>← {agent.data.name}</Link>
    <Heading title="Scheduling" description="Working hours, appointment length and exceptions in the business time zone." />
    {!agent.data.tools.some(tool => tool !== "capture_lead") &&
      <p className="scope-note">Scheduling tools are disabled for this agent. Enable them in <Link href={"/dashboard/agents/" + id + "/edit"}>Edit agent</Link>.</p>}
    <SchedulingEditor key={source.data.agent_id} agentId={id} initial={source.data} readOnly={Boolean(agent.data.archived_at)} />
  </>;
}

function SchedulingEditor({ agentId, initial, readOnly }: { agentId: string; initial: Scheduling; readOnly: boolean }) {
  const [settings, setSettings] = useState({
    timezone: initial.timezone, duration_minutes: initial.duration_minutes, min_notice_minutes: initial.min_notice_minutes,
    horizon_days: initial.horizon_days, pending_ttl_seconds: initial.pending_ttl_seconds,
  });
  const [rules, setRules] = useState<Rule[]>(initial.rules.map(r => ({ ...r, start_time: hhmm(r.start_time), end_time: hhmm(r.end_time) })));
  const [exceptions, setExceptions] = useState<Exception[]>(initial.exceptions.map(e => ({
    ...e, start_time: hhmm(e.start_time) || null, end_time: hhmm(e.end_time) || null,
  })));
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const zoneList = useMemo(() => zones(initial.timezone), [initial.timezone]);

  async function save(event: FormEvent) {
    event.preventDefault();
    setSaving(true);
    setError("");
    setStatus("");
    try {
      await api<Scheduling>("/agents/" + encodeURIComponent(agentId) + "/scheduling", json("PUT", {
        ...settings, rules,
        exceptions: exceptions.map(e => ({ ...e, start_time: e.start_time || null, end_time: e.end_time || null })),
      }));
      setStatus("Scheduling saved.");
    } catch (reason) {
      setError(message(reason));
    } finally {
      setSaving(false);
    }
  }

  const number = (key: keyof typeof settings) => (event: React.ChangeEvent<HTMLInputElement>) =>
    setSettings({ ...settings, [key]: Number(event.target.value) });

  return <form className="studio-form" onSubmit={save}>
    {error && <p className="dash-error" role="alert">{error}</p>}
    {status && <p className="saved-notice" role="status">{status}</p>}
    <fieldset className="dash-card" disabled={readOnly}><legend>Booking rules</legend>
      <div className="studio-fields">
        <label>Business time zone<select value={settings.timezone} onChange={e => setSettings({ ...settings, timezone: e.target.value })}>
          {zoneList.map(zone => <option key={zone} value={zone}>{zone}</option>)}
        </select></label>
        <label>Appointment length (minutes)<input type="number" min={5} max={480} required value={settings.duration_minutes} onChange={number("duration_minutes")} /></label>
        <label>Minimum notice (minutes)<input type="number" min={0} max={10080} required value={settings.min_notice_minutes} onChange={number("min_notice_minutes")} /></label>
        <label>Booking window (days ahead)<input type="number" min={1} max={365} required value={settings.horizon_days} onChange={number("horizon_days")} /></label>
        <label>Confirmation timeout (seconds)<input type="number" min={30} max={900} required value={settings.pending_ttl_seconds} onChange={number("pending_ttl_seconds")} /></label>
      </div>
    </fieldset>
    <fieldset className="dash-card" disabled={readOnly}><legend>Weekly working hours</legend>
      {!rules.length && <p className="scope-note">No working hours yet, so no times can be booked.</p>}
      {rules.map((rule, index) => <div className="schedule-row" key={index}>
        <select aria-label="Weekday" value={rule.weekday} onChange={e => setRules(rules.map((r, i) => i === index ? { ...r, weekday: Number(e.target.value) } : r))}>
          {weekdays.map((day, value) => <option key={day} value={value}>{day}</option>)}
        </select>
        <input aria-label="Start time" type="time" required value={rule.start_time} onChange={e => setRules(rules.map((r, i) => i === index ? { ...r, start_time: e.target.value } : r))} />
        <span>to</span>
        <input aria-label="End time" type="time" required value={rule.end_time} onChange={e => setRules(rules.map((r, i) => i === index ? { ...r, end_time: e.target.value } : r))} />
        <button type="button" className="secondary" onClick={() => setRules(rules.filter((_, i) => i !== index))}>Remove</button>
      </div>)}
      <div className="record-actions">
        <button type="button" className="secondary" onClick={() => setRules([...rules, { weekday: 0, start_time: "09:00", end_time: "17:00" }])}>Add hours</button>
        <button type="button" className="secondary" onClick={() => setRules([0, 1, 2, 3, 4].map(weekday => ({ weekday, start_time: "09:00", end_time: "17:00" })))}>Use weekdays 9–5</button>
      </div>
    </fieldset>
    <fieldset className="dash-card" disabled={readOnly}><legend>Exceptions</legend>
      <p className="scope-note">Close a whole day (leave times empty), block a window, or add extra open hours on a date.</p>
      {exceptions.map((item, index) => <div className="schedule-row" key={index}>
        <input aria-label="Date" type="date" required value={item.day} onChange={e => setExceptions(exceptions.map((x, i) => i === index ? { ...x, day: e.target.value } : x))} />
        <select aria-label="Exception type" value={item.kind} onChange={e => setExceptions(exceptions.map((x, i) => i === index ? { ...x, kind: e.target.value as Exception["kind"] } : x))}>
          <option value="closed">Closed</option><option value="open">Extra hours</option>
        </select>
        <input aria-label="Start time" type="time" value={item.start_time ?? ""} onChange={e => setExceptions(exceptions.map((x, i) => i === index ? { ...x, start_time: e.target.value || null } : x))} />
        <input aria-label="End time" type="time" value={item.end_time ?? ""} onChange={e => setExceptions(exceptions.map((x, i) => i === index ? { ...x, end_time: e.target.value || null } : x))} />
        <input aria-label="Note" maxLength={200} placeholder="Note" value={item.note} onChange={e => setExceptions(exceptions.map((x, i) => i === index ? { ...x, note: e.target.value } : x))} />
        <button type="button" className="secondary" onClick={() => setExceptions(exceptions.filter((_, i) => i !== index))}>Remove</button>
      </div>)}
      <button type="button" className="secondary" onClick={() => setExceptions([...exceptions, {
        day: new Date().toISOString().slice(0, 10), kind: "closed", start_time: null, end_time: null, note: "",
      }])}>Add exception</button>
    </fieldset>
    {!readOnly && <button className="primary" type="submit" disabled={saving}>{saving ? "Saving…" : "Save scheduling"}</button>}
    <AvailabilityPreview agentId={agentId} />
  </form>;
}

function AvailabilityPreview({ agentId }: { agentId: string }) {
  const [day, setDay] = useState(new Date().toISOString().slice(0, 10));
  const [result, setResult] = useState<{ timezone: string; slots: Slot[] }>();
  const [error, setError] = useState("");
  async function check() {
    setError("");
    try {
      setResult(await api("/agents/" + encodeURIComponent(agentId) + "/availability?date=" + day));
    } catch (reason) {
      setResult(undefined);
      setError(message(reason));
    }
  }
  return <section className="dash-card">
    <h2>Preview availability</h2>
    <p className="scope-note">Shows saved rules, existing bookings and pending holds exactly as callers would hear them.</p>
    <div className="schedule-row">
      <input aria-label="Preview date" type="date" value={day} onChange={e => setDay(e.target.value)} />
      <button type="button" className="secondary" onClick={() => void check()}>Check</button>
    </div>
    {error && <p className="dash-error" role="alert">{error}</p>}
    {result && (result.slots.length ? <p>{result.slots.map(slot => slot.label).join(" · ")} <small>({result.timezone})</small></p>
      : <Notice>No free times on this date.</Notice>)}
  </section>;
}

type AppointmentPage = { items: Appointment[]; total: number; page: number; page_size: number };

export function AppointmentDirectory() {
  const [scope, setScope] = useState("upcoming");
  const [status, setStatus] = useState("");
  const [agent, setAgent] = useState("");
  const [page, setPage] = useState(1);
  const agents = useResource<Agent[]>("/agents");
  const source = useResource<AppointmentPage>("/appointments?" + new URLSearchParams({
    scope, page: String(page), ...(status ? { status } : {}), ...(agent ? { agent_id: agent } : {}),
  }), 15000);
  const results = source.data;
  return <>
    <Heading title="Appointments" description="Bookings made by voice agents or moved from the dashboard. Times show in each business time zone." />
    <section className="dash-card">
      <div className="call-filters">
        <label>Show<select value={scope} onChange={e => { setScope(e.target.value); setPage(1); }}>
          <option value="upcoming">Upcoming</option><option value="past">Past</option><option value="all">All</option>
        </select></label>
        <label>Status<select value={status} onChange={e => { setStatus(e.target.value); setPage(1); }}>
          <option value="">All statuses</option><option value="confirmed">Confirmed</option>
          <option value="cancelled">Cancelled</option><option value="rescheduled">Rescheduled</option>
        </select></label>
        <label>Agent<select value={agent} onChange={e => { setAgent(e.target.value); setPage(1); }}>
          <option value="">All agents</option>
          {agents.data?.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select></label>
      </div>
      {!results ? <Notice error={source.error} retry={source.reload} /> : !results.items.length ? <Notice>No appointments match these filters.</Notice> : <>
        <div className="table-scroll"><table>
          <thead><tr>{["When (business time)", "Caller", "Agent", "Status", "Call", ""].map(name => <th key={name} scope="col">{name}</th>)}</tr></thead>
          <tbody>{results.items.map(item => <tr key={item.id}>
            <td><Link href={"/dashboard/appointments/" + item.id}>{item.local_start}</Link></td>
            <td>{item.caller_name ?? "Unnamed caller"}{item.caller_phone && <small className="cell-note">{item.caller_phone}</small>}</td>
            <td>{item.agent_name}</td>
            <td><span className="dash-pill" data-status={item.status}>{label(item.status)}</span></td>
            <td>{item.call_id ? <Link href={"/dashboard/calls/" + item.call_id}>{item.call_id.slice(0, 8)}</Link> : "—"}</td>
            <td><Link href={"/dashboard/appointments/" + item.id}>Open</Link></td>
          </tr>)}</tbody>
        </table></div>
        <div className="pagination">
          <p>{results.total} appointments · Page {page}</p>
          <button className="secondary" disabled={page === 1} onClick={() => setPage(page - 1)}>Previous</button>
          <button className="secondary" disabled={page * results.page_size >= results.total} onClick={() => setPage(page + 1)}>Next</button>
        </div>
      </>}
    </section>
  </>;
}

export function AppointmentPage() {
  const { id } = useParams<{ id: string }>();
  const path = "/appointments/" + encodeURIComponent(id);
  const source = useResource<AppointmentDetail>(path);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [cancelling, setCancelling] = useState(false);
  const [reason, setReason] = useState("");
  const [moved, setMoved] = useState<string>();

  async function cancel() {
    setBusy(true);
    setError("");
    try {
      await api(path + "/cancel", json("POST", { reason }));
      setCancelling(false);
      source.reload();
    } catch (failure) {
      setError(message(failure));
    } finally {
      setBusy(false);
    }
  }

  async function reschedule(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    setBusy(true);
    setError("");
    try {
      const result = await api<AppointmentDetail>(path + "/reschedule", {
        ...json("POST", { date: data.get("date"), time: data.get("time") }),
        headers: { "Content-Type": "application/json", "Idempotency-Key": "ui-" + crypto.randomUUID() },
      });
      setMoved(result.id);
      source.reload();
    } catch (failure) {
      setError(message(failure));
    } finally {
      setBusy(false);
    }
  }

  if (!source.data) return <Notice error={source.error} retry={source.reload} />;
  const item = source.data;
  return <>
    <Link href="/dashboard/appointments">← Appointments</Link>
    <Heading title={item.caller_name ?? "Appointment"} description={item.local_start + " · " + item.timezone} />
    {error && <p className="dash-error" role="alert">{error}</p>}
    {moved && <p className="saved-notice" role="status">Rescheduled. <Link href={"/dashboard/appointments/" + moved}>Open the new appointment</Link></p>}
    <section className="dash-card">
      <dl className="detail-grid">
        <div><dt>Status</dt><dd className="dash-pill" data-status={item.status}>{label(item.status)}</dd></div>
        <div><dt>Business time</dt><dd>{item.local_start}</dd></div>
        <div><dt>UTC</dt><dd>{formatDate(item.starts_at)}</dd></div>
        <div><dt>Agent</dt><dd><Link href={"/dashboard/agents/" + item.agent_id}>{item.agent_name}</Link></dd></div>
        <div><dt>Source</dt><dd>{label(item.source)}</dd></div>
        {item.call_id && <div><dt>Call</dt><dd><Link href={"/dashboard/calls/" + item.call_id}>{item.call_id.slice(0, 8)}</Link></dd></div>}
        {item.lead_id && <div><dt>Lead</dt><dd><Link href={"/dashboard/leads/" + item.lead_id}>Open lead</Link></dd></div>}
        {item.rescheduled_from_id && <div><dt>Moved from</dt><dd><Link href={"/dashboard/appointments/" + item.rescheduled_from_id}>Previous booking</Link></dd></div>}
      </dl>
      <h3>Caller</h3>
      <p>{[item.caller_name, item.caller_phone, item.caller_email].filter(Boolean).join(" · ") || "No caller details were confirmed."}</p>
      {item.notes && <><h3>Notes</h3><p className="preserve-text">{item.notes}</p></>}
      {item.cancel_reason && <><h3>Cancellation reason</h3><p>{item.cancel_reason}</p></>}
      {item.status === "confirmed" && <div className="record-actions">
        <button className="danger" disabled={busy} onClick={() => setCancelling(!cancelling)}>Cancel appointment</button>
      </div>}
      {cancelling && <div className="dash-card">
        <label>Reason (optional)<input maxLength={300} value={reason} onChange={e => setReason(e.target.value)} /></label>
        <div className="record-actions"><button className="danger" disabled={busy} onClick={() => void cancel()}>Confirm cancellation</button>
          <button className="secondary" onClick={() => setCancelling(false)}>Keep appointment</button></div>
      </div>}
    </section>
    {item.status === "confirmed" && <section className="dash-card">
      <h2>Reschedule</h2>
      <p className="scope-note">Enter a new date and time in {item.timezone}. Only free slots within working hours are accepted.</p>
      <form className="schedule-row" onSubmit={reschedule}>
        <input aria-label="New date" type="date" name="date" required />
        <input aria-label="New time" type="time" name="time" required />
        <button className="secondary" disabled={busy} type="submit">Move appointment</button>
      </form>
    </section>}
    <section className="dash-card">
      <h2>Booking history</h2>
      {item.events.length ? <ol className="event-list">{item.events.map(event => <li key={event.id}>
        <strong>{label(event.kind)}</strong> by {label(event.actor)} · {formatDate(event.created_at)}
        {typeof event.detail.reason === "string" && event.detail.reason && <> · {event.detail.reason}</>}
      </li>)}</ol> : <Notice>No history recorded.</Notice>}
    </section>
  </>;
}

const toolLabel = (name: string) => toolOptions.find(tool => tool.name === name)?.label ?? label(name);

export function ToolActivityPanel({ callId }: { callId: string }) {
  const source = useResource<ToolActivity>("/calls/" + encodeURIComponent(callId) + "/tools", 5000);
  const data = source.data;
  if (!data) return <section className="dash-card"><h2>Tool activity</h2><Notice error={source.error} retry={source.reload} /></section>;
  if (!data.executions.length && !data.actions.length) return null;
  return <section className="dash-card">
    <h2>Tool activity</h2>
    {data.actions.length > 0 && <><h3>Booking proposals</h3><ul className="event-list">
      {data.actions.map(action => <li key={action.id}>
        <span className="dash-pill" data-status={action.status}>{label(action.status)}</span> {action.summary}
        {action.ambiguous_replies > 0 && <> · {action.ambiguous_replies} unclear {action.ambiguous_replies === 1 ? "reply" : "replies"}</>}
        {action.appointment_id && <> · <Link href={"/dashboard/appointments/" + action.appointment_id}>Appointment</Link></>}
      </li>)}
    </ul></>}
    <h3>Requests</h3>
    <div className="table-scroll"><table>
      <thead><tr>{["Time", "Tool", "Result", "Duration"].map(name => <th key={name} scope="col">{name}</th>)}</tr></thead>
      <tbody>{data.executions.map(row => <tr key={row.id}>
        <td>{formatDate(row.created_at)}</td>
        <td>{toolLabel(row.tool)}</td>
        <td><span className="dash-pill" data-status={row.status === "succeeded" ? "completed" : "failed"}>{label(row.status)}</span>
          {row.error_code && <small className="cell-note">{label(row.error_code)}</small>}
          {typeof row.response.result === "string" && <small className="cell-note">{label(row.response.result)}</small>}</td>
        <td>{row.duration_ms} ms</td>
      </tr>)}</tbody>
    </table></div>
  </section>;
}
