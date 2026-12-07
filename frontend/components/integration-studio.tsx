"use client";

import { useState, type FormEvent } from "react";
import { api, formatDate, label, useResource } from "../lib/dashboard";
import { json, message } from "../lib/studio";
import { Heading, Notice } from "./dashboard";

const events = ["appointment.booked", "appointment.cancelled", "appointment.rescheduled", "lead.captured", "call.ended", "summary.ready"] as const;

type Integration = {
  id: string; name: string; kind: "webhook" | "n8n"; url: string; events: string[]; active: boolean;
  workflow_template: string | null;
  inbound_enabled: boolean; auth_header: string | null; signing_secret_hint: string | null;
  inbound_secret_hint: string | null; auth_token_hint: string | null; created_at: string; updated_at: string;
};
type Secrets = Integration & { signing_secret: string; inbound_secret: string };
type Delivery = {
  id: string; event_id: string; event_kind: string; integration_id: string; integration_name: string; status: string;
  attempts: number; next_attempt_at: string; last_status_code: number | null; last_error: string | null;
  created_at: string; delivered_at: string | null;
};
type DeliveryDetail = Delivery & {
  payload: Record<string, unknown>;
  workflow_receipt: {id: string; destination: string; execution_id: string; recorded_at: string} | null;
  attempts_history: { attempt: number; status_code: number | null; outcome: string; error: string | null; duration_ms: number; created_at: string }[];
};
type DeliveryPage = { items: Delivery[]; total: number; page: number; page_size: number };

function payloadOf(item: Integration, overrides: Partial<Integration> = {}) {
  const merged = { ...item, ...overrides };
  return { name: merged.name, kind: merged.kind, url: merged.url, events: merged.events, active: merged.active,
    inbound_enabled: merged.inbound_enabled, auth_header: merged.auth_header };
}

export function IntegrationStudio() {
  const integrations = useResource<Integration[]>("/integrations");
  const [secrets, setSecrets] = useState<Secrets>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const endpoints = integrations.data?.filter(item => !item.workflow_template);

  async function run(work: () => Promise<void>) {
    setBusy(true);
    setError("");
    try {
      await work();
      integrations.reload();
    } catch (reason) {
      setError(message(reason));
    } finally {
      setBusy(false);
    }
  }

  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    const token = String(data.get("auth_token") ?? "");
    await run(async () => {
      setSecrets(await api<Secrets>("/integrations", json("POST", {
        name: data.get("name"), kind: data.get("kind"), url: data.get("url"), events: data.getAll("events"),
        inbound_enabled: data.has("inbound_enabled"), auth_header: String(data.get("auth_header") ?? "") || null,
        ...(token ? { auth_token: token } : {}),
      })));
      form.reset();
    });
  }

  return <>
    <Heading title="Integrations" description="Signed webhooks and n8n endpoints. Events are queued in PostgreSQL and delivered by the worker, never during a live call." />
    <p className="scope-note">For safety, only hosts listed in INTEGRATION_ALLOWED_HOSTS can receive events (loopback by default).
      Use scripts/mock_webhook_receiver.py to test locally.</p>
    {error && <p className="dash-error" role="alert">{error}</p>}
    {secrets && <section className="dash-card secret-card" role="status">
      <h2>Copy these secrets now</h2>
      <p>They are shown only once. Configure your receiver to verify the X-CallPilot-Signature header with the signing secret.</p>
      <dl className="detail-grid">
        <div><dt>Signing secret (outbound)</dt><dd><code>{secrets.signing_secret}</code></dd></div>
        <div><dt>Inbound secret</dt><dd><code>{secrets.inbound_secret}</code></dd></div>
        <div><dt>Inbound URL</dt><dd><code>/api/webhooks/inbound/{secrets.id}</code></dd></div>
      </dl>
      <button className="secondary" onClick={() => setSecrets(undefined)}>I have stored them</button>
    </section>}
    <WorkflowStudio items={integrations.data?.filter(item => item.workflow_template) ?? []} reload={integrations.reload} />
    <section className="dash-card">
      <h2>Endpoints</h2>
      {!endpoints ? <Notice error={integrations.error} retry={integrations.reload} /> : !endpoints.length
        ? <Notice>No integrations yet.</Notice> : <div className="table-scroll"><table>
          <thead><tr>{["Name", "Type", "URL", "Events", "Secrets", "Status", ""].map(name => <th key={name} scope="col">{name}</th>)}</tr></thead>
          <tbody>{endpoints.map(item => <tr key={item.id}>
            <td>{item.name}</td><td>{item.kind === "n8n" ? "n8n" : "Webhook"}</td><td><code>{item.url}</code></td>
            <td>{item.events.join(", ")}</td>
            <td><small className="cell-note">signing {item.signing_secret_hint ?? "missing"}</small>
              <small className="cell-note">inbound {item.inbound_enabled ? item.inbound_secret_hint ?? "missing" : "off"}</small>
              {item.auth_token_hint && <small className="cell-note">auth token configured</small>}</td>
            <td><span className="dash-pill" data-status={item.active ? "completed" : "failed"}>{item.active ? "Active" : "Paused"}</span></td>
            <td><div className="record-actions">
              <button className="secondary" disabled={busy} onClick={() => void run(async () => {
                await api("/integrations/" + item.id, json("PUT", payloadOf(item, { active: !item.active })));
              })}>{item.active ? "Pause" : "Resume"}</button>
              <button className="secondary" disabled={busy || !item.active} onClick={() => void run(async () => {
                await api("/integrations/" + item.id + "/test", json("POST"));
              })}>Send test</button>
              <button className="secondary" disabled={busy} onClick={() => void run(async () => {
                setSecrets(await api<Secrets>("/integrations/" + item.id + "/rotate-secrets", json("POST")));
              })}>Rotate secrets</button>
            </div></td>
          </tr>)}</tbody>
        </table></div>}
    </section>
    <form className="studio-form dash-card" onSubmit={create}>
      <h2>Add endpoint</h2>
      <div className="studio-fields">
        <label>Name<input name="name" required maxLength={80} /></label>
        <label>Type<select name="kind" defaultValue="webhook"><option value="webhook">Webhook</option><option value="n8n">n8n Webhook node</option></select></label>
      </div>
      <label>URL<input name="url" type="url" required placeholder="http://127.0.0.1:8787/hooks/callpilot" /></label>
      <div className="studio-options">{events.map(name => <label key={name} className="studio-checkbox">
        <input type="checkbox" name="events" value={name} defaultChecked={name.startsWith("appointment")} />{name}
      </label>)}</div>
      <div className="studio-fields">
        <label>Auth header name (optional)<input name="auth_header" maxLength={60} placeholder="Authorization" pattern="[A-Za-z0-9-]{1,60}" /></label>
        <label>Auth header value (optional, write-only)<input name="auth_token" type="password" minLength={8} maxLength={500} autoComplete="off" /></label>
      </div>
      <label className="studio-checkbox"><input type="checkbox" name="inbound_enabled" /> Accept signed inbound callbacks</label>
      <button className="primary" disabled={busy} type="submit">Add endpoint</button>
    </form>
    <Deliveries integrations={integrations.data ?? []} />
  </>;
}

type WorkflowTemplate = { id: string; name: string; event: string; destination: string };

function WorkflowStudio({items, reload}: {items: Integration[]; reload: () => void}) {
  const templates = useResource<WorkflowTemplate[]>("/workflows/templates");
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");

  async function run(work: () => Promise<void>, result = "") {
    setBusy(true);
    setStatus("");
    setError("");
    try {
      await work();
      reload();
      setStatus(result);
    } catch (reason) {
      setError(message(reason));
    } finally {
      setBusy(false);
    }
  }

  function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    void run(async () => {
      await api("/workflows", json("POST", Object.fromEntries(new FormData(form))));
      form.reset();
    }, "Workflow created. Download its template and publish it in local n8n before resuming delivery.");
  }

  async function download(id: string) {
    const workflow = await api("/workflows/" + id + "/template");
    const url = URL.createObjectURL(new Blob([JSON.stringify(workflow, null, 2)], {type:"application/json"}));
    const link = document.createElement("a");
    link.href = url;
    link.download = "callpilot-" + id + ".json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  return <section className="dash-card studio-form">
    <h2>Local n8n workflows</h2>
    <p>Import and publish each template in your local n8n editor, then resume it here. Delivery history shows the verified mock destination and n8n execution ID.</p>
    {status && <p role="status">{status}</p>}
    {error && <p role="alert" className="dash-error">{error}</p>}
    {items.map(item => {
      const template = templates.data?.find(value => value.id === item.workflow_template);
      return <div className="record-actions" key={item.id}>
        <strong>{item.name}</strong>
        <span>{template?.name ?? item.events.join(", ")} · {item.active ? "Active" : "Paused"}</span>
        <button className="secondary" disabled={busy} onClick={() => void run(() => download(item.id))}>Download template</button>
        <button className="secondary" disabled={busy} onClick={() => void run(async () => {
          await api("/workflows/" + item.id, json("PUT", {active: !item.active}));
        })}>{item.active ? "Pause" : "Resume"}</button>
        <button className="secondary" disabled={busy || !item.active} onClick={() => void run(async () => {
          await api("/integrations/" + item.id + "/test", json("POST"));
        }, "Synthetic event queued. Check delivery history for its result.")}>Send test</button>
      </div>;
    })}
    {templates.data ? <form onSubmit={create}>
      <div className="studio-fields">
        <label>Workflow name<input name="name" required maxLength={80} /></label>
        <label>Template<select name="template">
          {templates.data.map(template => <option key={template.id} value={template.id}>
            {template.name} · {template.destination}
          </option>)}
        </select></label>
      </div>
      <button className="primary" disabled={busy} type="submit">Create workflow</button>
    </form> : <Notice error={templates.error} retry={templates.reload} />}
  </section>;
}

function Deliveries({ integrations }: { integrations: Integration[] }) {
  const [status, setStatus] = useState("");
  const [integration, setIntegration] = useState("");
  const [page, setPage] = useState(1);
  const [open, setOpen] = useState<string>();
  const [error, setError] = useState("");
  const source = useResource<DeliveryPage>("/integrations/deliveries?" + new URLSearchParams({
    page: String(page), ...(status ? { status } : {}), ...(integration ? { integration_id: integration } : {}),
  }), 5000);

  async function retry(id: string) {
    setError("");
    try {
      await api("/integrations/deliveries/" + id + "/retry", json("POST"));
      source.reload();
    } catch (reason) {
      setError(message(reason));
    }
  }

  return <section className="dash-card">
    <h2>Delivery history</h2>
    {error && <p className="dash-error" role="alert">{error}</p>}
    <div className="call-filters">
      <label>Status<select value={status} onChange={e => { setStatus(e.target.value); setPage(1); }}>
        <option value="">All</option>{["pending", "delivering", "succeeded", "dead"].map(s => <option key={s} value={s}>{label(s)}</option>)}
      </select></label>
      <label>Endpoint<select value={integration} onChange={e => { setIntegration(e.target.value); setPage(1); }}>
        <option value="">All</option>{integrations.map(i => <option key={i.id} value={i.id}>{i.name}</option>)}
      </select></label>
    </div>
    {!source.data ? <Notice error={source.error} retry={source.reload} /> : !source.data.items.length ? <Notice>No deliveries yet.</Notice> : <>
      <div className="table-scroll"><table>
        <thead><tr>{["Created", "Event", "Endpoint", "Status", "Attempts", "Last result", ""].map(name => <th key={name} scope="col">{name}</th>)}</tr></thead>
        <tbody>{source.data.items.map(item => <tr key={item.id}>
          <td>{formatDate(item.created_at)}</td><td>{item.event_kind}</td><td>{item.integration_name}</td>
          <td><span className="dash-pill" data-status={item.status === "succeeded" ? "completed" : item.status === "dead" ? "failed" : undefined}>{label(item.status)}</span>
            {item.status === "pending" && item.attempts > 0 && <small className="cell-note">next {formatDate(item.next_attempt_at)}</small>}</td>
          <td>{item.attempts}</td>
          <td>{item.last_error ?? (item.last_status_code ? "HTTP " + item.last_status_code : "—")}</td>
          <td><div className="record-actions">
            <button className="secondary" onClick={() => setOpen(open === item.id ? undefined : item.id)}>{open === item.id ? "Hide" : "Details"}</button>
            {item.status === "dead" && <button className="secondary" onClick={() => void retry(item.id)}>Retry</button>}
          </div></td>
        </tr>)}</tbody>
      </table></div>
      {open && <DeliveryAttempts id={open} />}
      <div className="pagination">
        <p>{source.data.total} deliveries · Page {page}</p>
        <button className="secondary" disabled={page === 1} onClick={() => setPage(page - 1)}>Previous</button>
        <button className="secondary" disabled={page * source.data.page_size >= source.data.total} onClick={() => setPage(page + 1)}>Next</button>
      </div>
    </>}
  </section>;
}

function DeliveryAttempts({ id }: { id: string }) {
  const source = useResource<DeliveryDetail>("/integrations/deliveries/" + id, 5000);
  if (!source.data) return <Notice error={source.error} retry={source.reload} />;
  return <div className="dash-card">
    <h3>Attempts for {source.data.event_kind}</h3>
    {source.data.attempts_history.length ? <ol className="event-list">{source.data.attempts_history.map((attempt, index) => <li key={index}>
      Attempt {attempt.attempt}: {label(attempt.outcome)} · {attempt.status_code ? "HTTP " + attempt.status_code : attempt.error ?? "no response"}
      {" · "}{attempt.duration_ms} ms · {formatDate(attempt.created_at)}
    </li>)}</ol> : <Notice>Not attempted yet.</Notice>}
    {source.data.workflow_receipt && <div>
      <h3>Verified execution</h3>
      <dl className="detail-grid">
        <div><dt>Destination</dt><dd>{source.data.workflow_receipt.destination}</dd></div>
        <div><dt>n8n execution</dt><dd>{source.data.workflow_receipt.execution_id}</dd></div>
        <div><dt>Recorded</dt><dd>{formatDate(source.data.workflow_receipt.recorded_at)}</dd></div>
      </dl>
    </div>}
    <h3>Payload</h3>
    <pre className="payload-preview">{JSON.stringify(source.data.payload, null, 2)}</pre>
  </div>;
}
