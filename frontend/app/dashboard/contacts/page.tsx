import Link from "next/link";
import { Heading } from "../../../components/dashboard";
import { SandboxContacts } from "../../../components/sandbox-studio";

export default function ContactsPage() {
  return <>
    <Heading title="Contacts" description="Manage FreJun sandbox destinations and separate consent status." />
    <SandboxContacts />
    <section className="dash-card"><h2>Captured leads</h2><p>Details collected by your agents during conversations.</p><Link href="/dashboard/leads">View lead directory</Link></section>
  </>;
}
