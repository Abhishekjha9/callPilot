"use client";

import Link from "next/link";
import { useState } from "react";
import { CallStudio } from "./call-studio";
import { Heading, Notice } from "./dashboard";
import { api, duration, label, useResource } from "../lib/dashboard";
import { json, message } from "../lib/studio";

type Routes = {
  rate: string;
  routes: { number: string; agent_id: string; name: string; organization: string }[];
};
type DemoCall = {
  call_id: string;
  number: string;
  status: string;
  reason: string | null;
  agent_name: string;
  duration_seconds: number;
  simulated_inr: string;
};

export function DemoStudio() {
  const numbers = useResource<Routes>("/mock-telephony/numbers");
  const calls = useResource<DemoCall[]>("/mock-telephony/calls", 1500);
  const [selected, setSelected] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const chosen = numbers.data?.routes.find(line => line.number === selected) ?? numbers.data?.routes[0];

  async function run(path: string, data?: object) {
    setError("");
    setBusy(true);
    try {
      await api(path, json("POST", data));
      calls.reload();
    } catch (reason) {
      setError(message(reason));
    } finally {
      setBusy(false);
    }
  }

  return <>
    <Heading title="Interview demo" description="Simulate a local incoming call. Choose the business from the organization menu." />
    {error && <p className="dash-error" role="alert">{error}</p>}
    {!numbers.data ? <Notice error={numbers.error} retry={numbers.reload} /> : chosen ? <>
      <section className="dash-card studio-form">
        <label>Number and agent
          <select value={chosen.number} onChange={event => setSelected(event.target.value)}>
            {numbers.data.routes.map(line => <option key={line.number} value={line.number}>{line.number} · {line.name} · {line.organization}</option>)}
          </select>
        </label>
        <p>Simulated rate ₹{Number(numbers.data.rate).toFixed(2)} per minute. No calls are billed.</p>
        <div className="record-actions">
          <button className="secondary" disabled={busy} onClick={() => void run("/mock-telephony/calls", { number: chosen.number, scenario: "guided" })}>Run scripted interview</button>
          <button className="secondary" disabled={busy} onClick={() => void run("/mock-telephony/calls", { number: chosen.number, scenario: "failure" })}>Simulate no answer</button>
        </div>
      </section>
      {process.env.NEXT_PUBLIC_CALLPILOT_DEMO_VOICE_DISABLED !== "1" && <CallStudio key={chosen.number} embedded mockNumber={chosen.number} target={{
        id: chosen.agent_id, name: chosen.name, organization: chosen.organization, active: true,
        archived_at: null, is_default: false,
      }} />}
    </> : <Notice>No active mock numbers are configured for this business.</Notice>}
    <section className="dash-card">
      <h2>Mock calls</h2>
      <div className="record-actions">
        <Link href="/dashboard/appointments">Appointments</Link>
        <Link href="/dashboard/leads">Leads</Link>
        <Link href="/dashboard/integrations">Workflow deliveries</Link>
      </div>
      {calls.data ? calls.data.length > 0 ? <ul className="event-list">
        {calls.data.map(call => <li key={call.call_id}>
          <Link href={"/dashboard/calls/" + call.call_id}>{call.agent_name} · {call.number}</Link>
          {" · "}{label(call.status)}{call.reason ? " · " + label(call.reason) : ""}
          {" · "}{duration(call.duration_seconds)}{" · ₹"}{call.simulated_inr}
          {["connecting", "active"].includes(call.status) &&
            <button className="secondary" disabled={busy} onClick={() => void run("/mock-telephony/calls/" + call.call_id + "/hangup")}>Hang up</button>}
        </li>)}
      </ul> : <Notice>No mock calls yet.</Notice> : <Notice error={calls.error} retry={calls.reload} />}
    </section>
  </>;
}
