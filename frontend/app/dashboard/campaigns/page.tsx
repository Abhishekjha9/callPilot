"use client";

import { useResource } from "../../../lib/dashboard";
import type { Agent } from "../../../lib/studio";
import { Heading, Notice } from "../../../components/dashboard";
import { SandboxCampaigns, SandboxIndicator } from "../../../components/sandbox-studio";

export default function CampaignsPage() {
  const agents = useResource<Agent[]>("/agents");
  return <>
    <Heading title="Outbound Calls" description="Call one contact or let CallPilot work through your selected contacts." />
    {agents.data ? <SandboxCampaigns agents={agents.data} /> : <Notice error={agents.error} retry={agents.reload} />}
    <SandboxIndicator />
  </>;
}
