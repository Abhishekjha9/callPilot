import Link from "next/link";
import { CallStudio } from "../../../components/call-studio";
import { Heading } from "../../../components/dashboard";

export default function Page() {
  return <>
    <Heading title="Developer / Test"
      description="Talk to an agent from this browser through the configured voice pipeline. Nothing here dials a telephone number." />
    {process.env.NEXT_PUBLIC_CALLPILOT_DEMO === "1" &&
      <p><Link href="/dashboard/demo">Open the local interview demo</Link></p>}
    <CallStudio bare />
  </>;
}
