"use client";

import { useResource } from "../../../lib/dashboard";
import type { Agent } from "../../../lib/studio";
import { Heading, Notice } from "../../../components/dashboard";
import { SandboxCampaigns, SandboxIndicator } from "../../../components/sandbox-studio";

export default function CampaignsPage() {
  const agents = useResource<Agent[]>("/agents");
  return <>
    <Heading title="Campaigns" description="Create a verified sandbox queue and call one destination at a time." />
    <SandboxIndicator />
    {agents.data ? <SandboxCampaigns agents={agents.data} /> : <Notice error={agents.error} retry={agents.reload} />}
  </>;
}
