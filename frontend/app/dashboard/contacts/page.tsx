import Link from "next/link";
import { Heading } from "../../../components/dashboard";
import { SandboxContacts } from "../../../components/sandbox-studio";

export default function ContactsPage() {
  return <>
    <Heading title="Contacts" description="Manage verified sandbox numbers and recipient consent." />
    <SandboxContacts />
    <section className="dash-card"><h2>Captured leads</h2><p>Details collected by your agents during conversations.</p><Link href="/dashboard/leads">View lead directory</Link></section>
  </>;
}
