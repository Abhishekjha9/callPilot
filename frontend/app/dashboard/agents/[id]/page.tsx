import { AgentDetail } from "../../../../components/agent-studio";

export default async function Page({ searchParams }: { searchParams: Promise<{ saved?: string }> }) {
  const { saved } = await searchParams;
  return <AgentDetail saved={saved === "1"} />;
}
