import { HistoryPage } from "../../../components/dashboard";

export default async function Page({ searchParams }: { searchParams: Promise<{ agent?: string; channel?: string }> }) {
  const { agent, channel } = await searchParams;
  return <HistoryPage agentId={typeof agent === "string" ? agent : undefined}
    initialChannel={channel === "telephone" ? channel : undefined} />;
}
