import Link from "next/link";
import { CallStudio } from "../../../components/call-studio";
import { Heading } from "../../../components/dashboard";

export default function Page() {
  return <>
    <Heading title="Developer / Test"
      description="Browser test calls run through the local voice agent only. Nothing here dials a phone number or uses a paid service." />
    {process.env.NEXT_PUBLIC_CALLPILOT_DEMO === "1" &&
      <p><Link href="/dashboard/demo">Open the local interview demo</Link></p>}
    <CallStudio />
  </>;
}
