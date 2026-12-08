"use client";

import Link from "next/link";
import { label, useResource, type AppSettings } from "../../../lib/dashboard";
import type { Agent } from "../../../lib/studio";
import { Heading, Notice } from "../../../components/dashboard";
import { OutboundCampaignPanel } from "../../../components/outbound-campaign";

export default function AdvancedPage() {
  const agents = useResource<Agent[]>("/agents");
  const settings = useResource<AppSettings>("/dashboard/settings");
  return <>
    <Heading title="Advanced settings" description="Existing experimental transports and developer utilities." />
    <section className="dash-card"><p><Link href="/dashboard/demo">Mock telephony</Link> · <Link href="/dashboard/developer">Developer diagnostics</Link> · <Link href="/dashboard/settings">Settings</Link></p></section>
    {settings.data && <section className="dash-card"><h2>Inference</h2><dl className="detail-grid">
      <div><dt>Mode</dt><dd>{label(settings.data.inference_mode)}</dd></div>
      {settings.data.inference_providers.map(provider => <div key={provider.name}><dt>{provider.name}</dt><dd>{provider.model} · {provider.configured ? "Configured" : "API key missing"}</dd></div>)}
      <div><dt>Summary model</dt><dd>{settings.data.summary_model}</dd></div>
    </dl></section>}
    {agents.data ? <OutboundCampaignPanel agents={agents.data} /> : <Notice error={agents.error} retry={agents.reload} />}
  </>;
}
