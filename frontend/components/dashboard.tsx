"use client";

import Link from "next/link";
import { useParams, usePathname } from "next/navigation";
import { createContext, useContext, useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { API, RECORDING_MISSING, api, callChannel, duration, expectOrganization, formatDate, label, recordingMissing, useResource, type AppSettings, type Call, type Overview } from "../lib/dashboard";
import { Account, type Organization, type Session } from "./account";
import { BrandMark } from "./brand";
import type { Agent } from "../lib/studio";
import { SandboxCampaigns, SandboxIndicator } from "./sandbox-studio";
import { ToolActivityPanel } from "./appointment-studio";

const ActiveOrganization = createContext<Organization | null>(null);
export function useActiveOrganization() { return useContext(ActiveOrganization); }

const links = [
  ["/dashboard", "Dashboard"], ["/dashboard/contacts", "Contacts"], ["/dashboard/campaigns", "Outbound Calls"],
  ["/dashboard/agents", "AI Agents"], ["/dashboard/knowledge", "Knowledge Base"],
  ["/dashboard/calls", "Call History"], ["/dashboard/integrations", "Automations"], ["/dashboard/settings", "Settings"],
];

export function DashboardShell({ children }: { children: ReactNode }) {
  const nav = usePathname();
  const session = useResource<Session>("/auth/me");
  const [changed, setChanged] = useState<Session | null>();
  const [error, setError] = useState("");
  const demoAttempted = useRef(false);
  const [demoPending, setDemoPending] = useState(true);
  const current = changed === undefined ? session.data : changed;
  const orgId = current?.organization?.id ?? null;
  const [readyOrg, setReadyOrg] = useState<string | null>(null);
  useEffect(() => {
    expectOrganization(orgId);
    return () => expectOrganization(null);
  }, [orgId]);
  useEffect(() => {
    const frame = requestAnimationFrame(() => setReadyOrg(orgId));
    return () => cancelAnimationFrame(frame);
  }, [orgId]);
  useEffect(() => {
    if (session.status !== 401 || demoAttempted.current) return;
    demoAttempted.current = true;
    if (!["localhost", "127.0.0.1", "::1"].includes(window.location.hostname)) {
      queueMicrotask(() => setDemoPending(false));
      return;
    }
    void api<Session>("/auth/local-demo", { method: "POST" }).then(setChanged).catch(() => {})
      .finally(() => setDemoPending(false));
  }, [session.status]);

  async function logout() {
    setError("");
    try {
      await api("/auth/logout", { method: "POST" });
      setChanged(null);
    } catch {
      setError("Could not sign out. Try again.");
    }
  }

  return <div className="dash-shell">
    <aside className="dash-sidebar">
      <Link className="brand" href="/dashboard"><BrandMark /> CallPilot <span>AI</span></Link>
      <nav aria-label="Dashboard">
        {current?.organization && links.filter(([href]) => !["/dashboard/setup", "/dashboard/integrations"].includes(href) || current.organization?.role !== "member").map(([href, name]) => {
          const current = href === "/dashboard" ? nav === href : nav.startsWith(href);
          return <Link key={href} href={href} aria-current={current ? "page" : undefined}>{name}</Link>;
        })}
      </nav>
      {current?.organization && <p>{current.organization.name}</p>}
      {current && <p>{current.user.email}</p>}
      {current && <button className="secondary" onClick={logout}>Sign out</button>}
    </aside>
    <main className="dash-main">
      {error && <p className="dash-error" role="alert">{error}</p>}
      {current?.organization ? readyOrg !== orgId ? <Notice /> : <div key={current.organization.id + ":" + current.user.id + ":" + current.organization.role}><ActiveOrganization.Provider value={current.organization}>{children}</ActiveOrganization.Provider></div>
        : current ? <Notice>Your account has no business access. Ask your administrator for an invitation.</Notice>
        : current === null || (session.status === 401 && !demoPending) ? <Account complete={setChanged} />
        : <Notice error={session.error} retry={session.reload} />}
    </main>
  </div>;
}

export function Notice({ error, retry, children }: { error?: string; retry?: () => void; children?: ReactNode }) {
  if (error) return <div className="dash-card dash-error" role="alert">
    <p>{error}</p>{retry && <button className="secondary" onClick={retry}>Retry</button>}
  </div>;
  return <p className="dash-empty" role="status">{children ?? "Loading…"}</p>;
}

export function Heading({ title, description }: { title: string; description: string }) {
  return <header className="dash-title"><h1>{title}</h1><p>{description}</p></header>;
}

export function CallTable({ calls }: { calls: Call[] }) {
  if (!calls.length) return <Notice>No calls yet. Start a call to see conversations here.</Notice>;
  return <div className="table-scroll"><table>
    <thead><tr>{["Call ID", "Agent", "Start time", "Duration", "Status", "Recording", "Summary"].map(name => <th key={name} scope="col">{name}</th>)}</tr></thead>
    <tbody>{calls.map(call => <tr key={call.id}>
      <td><Link title={call.id} href={"/dashboard/calls/" + call.id}>{call.id.slice(0, 8)}</Link></td>
      <td>{call.agent_name}<small className="cell-note">{callChannel(call)}</small></td>
      <td>{call.started_at ? formatDate(call.started_at) : "—"}</td>
      <td>{call.ended_at ? duration(call.duration_seconds) : "—"}</td>
      <td><span className="dash-pill" data-status={call.outcome}>{label(call.outcome)}</span></td>
      <td className="cap">{recordingMissing(call) ? <span className="dash-pill" data-status="failed" title={RECORDING_MISSING}>Unavailable</span> : label(call.recording_status)}</td>
      <td className="cap">{label(call.summary_status)}</td>
    </tr>)}</tbody>
  </table></div>;
}

function Chart({ data }: { data: Overview["daily"] }) {
  if (!data.some(day => day.calls)) return <Notice>No calls in this period.</Notice>;
  const max = Math.max(...data.map(day => day.calls));
  return <div className="daily-chart" aria-label="Daily calls in UTC">
    {data.map(day => <div className="chart-day" key={day.date} title={day.date + " · " + day.calls + " calls"}>
      <span className="sr-only">{day.date}: {day.calls} calls</span>
      <div className="chart-track" aria-hidden="true"><div style={{ height: (day.calls / max) * 100 + "%" }} /></div>
      <small aria-hidden="true">{day.date.slice(5)}</small>
    </div>)}
  </div>;
}

export function OverviewPage({ analytics = false }: { analytics?: boolean }) {
  const organization = useActiveOrganization();
  const agents = useResource<Agent[]>("/agents");
  const [days, setDays] = useState(14);
  const source = useResource<Overview>("/dashboard/overview?days=" + days, 10000);
  const data = source.data;
  return <>
    <Heading title={analytics ? "Analytics" : "Dashboard"} description={analytics ? "Conversation activity across your workspace." : "Start an AI phone call and follow its progress."} />
    {!analytics && <SandboxCampaigns agents={agents.data ?? []} />}
    {!analytics && organization && organization.role !== "member" && agents.data?.every(agent => agent.archived_at) &&
      <section className="dash-card">
        <h2>Set up your first receptionist</h2>
        <p>Add business details and try a browser call when you’re ready.</p>
        <Link className="primary" href="/dashboard/setup">Start guided setup</Link>
      </section>}
    {!data ? <Notice error={source.error} retry={source.reload} /> : <div className="metric-grid" data-count={analytics ? 6 : 4}>
      {(analytics ? [
        ["Total calls", data.total], ["AI conversations", data.ai_conversations], ["Failed or interrupted", data.unsuccessful],
        ["Average duration", duration(data.average_duration_seconds)], ["Conversation minutes", (data.conversation_seconds / 60).toFixed(1)],
        ["Calls today", data.today],
      ] : [
        ["Total calls", data.total], ["AI conversations", data.ai_conversations], ["Average duration", duration(data.average_duration_seconds)],
        ["Calls today", data.today],
      ]).map(([title, value]) => <div className="dash-card metric" key={title}><p>{title}</p><strong>{value}</strong></div>)}
    </div>}
    {!analytics && <SandboxIndicator />}
    {data && <>
      <section className="dash-card">
        <div className="dashboard-heading"><h2>Daily call volume</h2><label>Period <select value={days} onChange={event => setDays(Number(event.target.value))}>
          <option value={7}>Last 7 days</option><option value={14}>Last 14 days</option><option value={30}>Last 30 days</option>
        </select></label></div>
        <Chart data={data.daily} />
      </section>
      {!analytics && <section className="dash-card">
        <div className="dashboard-heading"><h2>Recent calls</h2><Link href="/dashboard/calls">View call history</Link></div>
        <CallTable calls={data.recent} />
      </section>}
    </>}
  </>;
}

type CallPage = { items: Call[]; total: number; page: number; page_size: number };
export function HistoryPage({ agentId, initialChannel }: { agentId?: string; initialChannel?: string }) {
  const [query, setQuery] = useState(new URLSearchParams(initialChannel ? { channel: initialChannel } : {}));
  const [page, setPage] = useState(1);
  const source = useResource<CallPage>("/calls?" + new URLSearchParams({
    ...Object.fromEntries(query), ...(agentId ? { agent_id: agentId } : {}), page: String(page),
  }));
  function filter(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const params = new URLSearchParams();
    new FormData(event.currentTarget).forEach((value, name) => { if (value) params.set(name, String(value)); });
    setPage(1);
    setQuery(params);
  }
  const results = source.data;
  return <>
    <Heading title="Call history" description="Search by call ID or agent and open a conversation to see its details." />
    {agentId && <p className="scope-note">Showing calls for the selected agent. <Link href="/dashboard/calls">View all calls</Link></p>}
    <section className="dash-card">
      <form className="call-filters" onSubmit={filter} onReset={() => { setPage(1); setQuery(new URLSearchParams()); }}>
        <label>Search<input name="q" placeholder="Call ID or agent" /></label>
        <label>Status<select name="status"><option value="">All statuses</option>
          {["connecting", "active", "completed", "failed", "interrupted"].map(status => <option key={status} value={status}>{label(status)}</option>)}
        </select></label>
        <label>Channel<select name="channel" defaultValue={initialChannel ?? ""}><option value="">All channels</option>
          <option value="telephone">Telephone</option><option value="browser">Browser</option>
          <option value="simulated_outbound">Simulated outbound</option><option value="simulated_inbound">Simulated inbound</option>
        </select></label>
        <label>Outcome<select name="outcome"><option value="">All outcomes</option>
          <option value="ai_conversation">AI conversation</option><option value="no_conversation">No conversation</option>
          <option value="failed">Failed</option><option value="interrupted">Interrupted</option>
        </select></label>
        <label>From date<input type="date" name="start" /></label><label>Through date<input type="date" name="end" /></label>
        <label>Sort<select name="sort"><option value="newest">Newest first</option><option value="oldest">Oldest first</option><option value="longest">Longest calls</option></select></label>
        <button className="primary" type="submit">Apply filters</button><button className="secondary" type="reset">Reset</button>
      </form>
      {results ? <><CallTable calls={results.items} /><div className="pagination">
        <p>{results.total} calls · Page {page}</p>
        <button className="secondary" disabled={page === 1} onClick={() => setPage(page - 1)}>Previous</button>
        <button className="secondary" disabled={page * results.page_size >= results.total} onClick={() => setPage(page + 1)}>Next</button>
      </div></> : <Notice error={source.error} retry={source.reload} />}
    </section>
  </>;
}

type Message = { id: string; speaker: string; timestamp: string; content: string };
type SummaryResponse = {
  status: string; error?: string;
  result?: { summary: string; outcome: string; customer_requirements: string[]; key_points: string[]; follow_up_required: boolean };
};

export function CallDetail() {
  const { id } = useParams<{ id: string }>();
  const path = "/calls/" + encodeURIComponent(id);
  const call = useResource<Call>(path, 5000);
  const transcript = useResource<Message[]>(path + "/transcript", 5000);
  const summary = useResource<SummaryResponse>(path + "/summary", 5000);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);

  async function action(operation: "delete" | "retry") {
    setBusy(true);
    setError("");
    try {
      if (operation === "delete") {
        await api(path + "/recording", { method: "DELETE" });
        setConfirmDelete(false);
        call.reload();
      } else {
        await api(path + "/summary/retry", { method: "POST" });
        summary.reload();
      }
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "The action failed.");
    } finally {
      setBusy(false);
    }
  }

  if (!call.data) return <Notice error={call.error} retry={call.reload} />;
  const data = call.data;
  const result = summary.data?.result;
  const recording = API + "/api" + path + "/recording";
  return <>
    <Link href="/dashboard/calls">← Call history</Link>
    <Heading title={"Call " + data.id.slice(0, 8)} description={data.agent_name + " · " + callChannel(data) + (data.agent_description ? " · " + data.agent_description : "")} />
    {error && <p className="dash-error" role="alert">{error}</p>}
    <section className="dash-card">
      <dl className="detail-grid">
        <div><dt>Started</dt><dd>{data.started_at ? formatDate(data.started_at) : "Never connected"}</dd></div>
        <div><dt>Ended</dt><dd>{data.ended_at ? formatDate(data.ended_at) : "—"}</dd></div>
        <div><dt>Duration</dt><dd>{data.ended_at ? duration(data.duration_seconds) : "—"}</dd></div>
        <div><dt>Status</dt><dd className="dash-pill" data-status={data.status}>{label(data.status)}</dd></div>
        {data.disconnect_reason && <div><dt>Disconnect reason</dt><dd>{label(data.disconnect_reason)}</dd></div>}
      </dl>
    </section>
    <div className="detail-columns">
      <section className="dash-card saved-transcript">
        <h2>Transcript</h2>
        {transcript.data?.length ? transcript.data.map(message => <article className="history-message" key={message.id}>
          <div><strong>{message.speaker === "caller" ? "Caller" : data.agent_name}</strong><time>{formatDate(message.timestamp)}</time></div>
          <p>{message.content}</p>
        </article>) : <Notice error={transcript.error} retry={transcript.reload}>
          {transcript.data ? "No finalized transcript messages for this call." : "Loading transcript…"}
        </Notice>}
      </section>
      <div>
        <section className="dash-card">
          <div className="dashboard-heading"><h2>Recording</h2><span className="dash-pill" data-status={recordingMissing(data) || data.recording_status === "unavailable" ? "failed" : undefined}>{recordingMissing(data) ? "Unavailable" : label(data.recording_status)}</span></div>
          <p>Consent {label(data.recording_consent)}{data.recording_stopped_at && " · Stopped " + formatDate(data.recording_stopped_at)}</p>
          {data.recording_status === "unavailable" ? <p className="dash-error" role="status">Recording permanently unavailable — the
            audio file could not be recovered.{data.recording_unavailable_reason && " " + data.recording_unavailable_reason} The call,
            transcript and summary are unaffected.</p> : recordingMissing(data) ? <p className="dash-error" role="status">{RECORDING_MISSING} Playback and download are disabled
            until the file is restored. The call, transcript and summary are unaffected.</p> : data.recording_status === "ready" ? <>
            <audio controls preload="metadata" src={recording} aria-label="Call recording" onError={() => setError("Recording playback is unavailable.")} />
            <div className="record-actions">
              <a className="secondary" href={recording + "/download"}>Download</a>
              <button className="danger" onClick={() => setConfirmDelete(!confirmDelete)} disabled={busy}>Delete recording</button>
            </div>
            {confirmDelete && <p>Delete this recording permanently? <button className="danger" disabled={busy} onClick={() => void action("delete")}>Confirm deletion</button></p>}
          </> : <Notice>{data.recording_status === "disabled" ? data.recording_consent === "declined" ? "The caller declined recording." : "No affirmative recording decision was saved." : "No audio is available for playback."}</Notice>}
        </section>
        <section className="dash-card summary">
          <div className="dashboard-heading"><h2>AI summary</h2><span className="dash-pill">{label(summary.data?.status ?? null)}</span></div>
          {result ? <>
            <p>{result.summary}</p>
            <dl className="detail-grid"><div><dt>Outcome</dt><dd>{label(result.outcome)}</dd></div>
              <div><dt>Follow-up</dt><dd>{result.follow_up_required ? "Recommended" : "No follow-up indicated"}</dd></div></dl>
            <SummaryList title="Customer requirements" items={result.customer_requirements} />
            <SummaryList title="Key points and action items" items={result.key_points} />
          </> : <Notice error={summary.error} retry={summary.reload}>
            {summary.data?.error || (summary.data ? "The summary will appear after the call is processed." : "Loading summary…")}
          </Notice>}
          {summary.data?.status === "failed" && <button className="secondary" disabled={busy} onClick={() => void action("retry")}>Retry summary</button>}
        </section>
        <ToolActivityPanel callId={data.id} />
      </div>
    </div>
  </>;
}

function SummaryList({ title, items }: { title: string; items: string[] }) {
  return <div><h3>{title}</h3>{items.length ? <ul>{items.map((item, i) => <li key={i}>{item}</li>)}</ul> : <p>No items recorded.</p>}</div>;
}

export function SettingsPage() {
  const source = useResource<AppSettings>("/dashboard/settings");
  return <>
    <Heading title="Settings" description="Sandbox calling and workspace preferences." />
    {source.data ? <section className="dash-card">
      <h2>Workspace</h2>
      <dl className="detail-grid">
        <div><dt>Sandbox recording</dt><dd>Disabled for outbound campaigns</dd></div>
        <div><dt>Recording retention</dt><dd>{source.data.recording_retention_days} days</dd></div>
        <div><dt>Maximum recording size</dt><dd>{source.data.maximum_recording_mib} MiB</dd></div>
        <div><dt>Reporting timezone</dt><dd>{source.data.reporting_timezone}</dd></div>
      </dl>
    </section> : <Notice error={source.error} retry={source.reload} />}
    <section className="dash-card"><h2>Advanced settings</h2>
      <p className="scope-note">SIP, Vobiz, mock modes, local inference and developer diagnostics are available separately.</p>
      <div className="record-actions"><Link className="secondary" href="/dashboard/advanced">Open advanced settings</Link>
        <Link className="secondary" href="/dashboard/developer">Developer / Test</Link></div></section>
  </>;
}
