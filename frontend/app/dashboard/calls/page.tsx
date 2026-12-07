import { HistoryPage } from "../../../components/dashboard";

export default async function Page({ searchParams }: { searchParams: Promise<{ agent?: string }> }) {
  const { agent } = await searchParams;
  return <HistoryPage agentId={typeof agent === "string" ? agent : undefined} />;
}
