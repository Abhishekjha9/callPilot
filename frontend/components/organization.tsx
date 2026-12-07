"use client";

import { useState, type FormEvent } from "react";
import { api, formatDate, useResource } from "../lib/dashboard";
import { json, message } from "../lib/studio";
import { Heading, Notice } from "./dashboard";
import type { Role } from "./account";

type Org = {name:string; role:Role; plan_label:string; billing_email:string|null};
type Member = {user_id:string; email:string; role:Role; you:boolean};
type Invite = {id:string; email:string; role:Role; status:string; expires_at:string};
type Usage = {month:string; calls:number; call_seconds:number; recording_bytes:number; summaries:number; tool_calls:number};

function Administration({role,reload}:{role:Role;reload:()=>void}) {
  const invites = useResource<Invite[]>("/organization/invitations");
  const usage = useResource<Usage>("/organization/usage");
  const [status,setStatus] = useState("");
  async function action(path:string,method:string,data?:object) {
    setStatus("");
    try { await api(path,json(method,data)); invites.reload(); reload(); setStatus("Saved. Invitation links are delivered to the local mail outbox."); }
    catch (reason) {setStatus(message(reason));}
  }
  return <>
    <section className="dash-card studio-form"><h2>Invitations</h2>
      <form onSubmit={e=>{e.preventDefault();void action("/organization/invitations","POST",Object.fromEntries(new FormData(e.currentTarget)));}}>
        <label>Email<input name="email" type="email" required /></label>
        <label>Role<select name="role"><option>member</option><option>admin</option>{role==="owner" && <option>owner</option>}</select></label>
        <button className="primary">Send invitation</button>
      </form>
      {status && <p role="status">{status}</p>}
      {invites.data ? invites.data.map(i=><div className="record-actions" key={i.id}>
        <span>{i.email} · {i.role} · {i.status} · {formatDate(i.expires_at)}</span>
        {i.status==="pending" && <button className="secondary" onClick={()=>void action("/organization/invitations/"+i.id,"DELETE")}>Revoke</button>}
      </div>) : <Notice error={invites.error} retry={invites.reload}/>}
    </section>
    <section className="dash-card"><h2>Usage this month</h2>
      {usage.data ? <dl className="detail-grid">
        {(["calls","call_seconds","recording_bytes","summaries","tool_calls"] as const).map(k=><div key={k}><dt>{k.replaceAll("_"," ")}</dt><dd>{usage.data?.[k]}</dd></div>)}
      </dl> : <Notice error={usage.error} retry={usage.reload}/>}
    </section>
  </>;
}

export default function OrganizationPage() {
  const org = useResource<Org>("/organization");
  const members=useResource<Member[]>("/organization/members");
  const [status,setStatus]=useState("");
  const [busy,setBusy]=useState(false);
  async function action(path:string,method:string,data?:object,leave=false) {
    setBusy(true);setStatus("");
    try {await api(path,json(method,data)); if(leave) location.reload(); else {org.reload();members.reload();setStatus("Saved.");}}
    catch(reason){setStatus(message(reason));}
    finally{setBusy(false);}
  }
  function edit(event:FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data=new FormData(event.currentTarget);
    void action("/organization","PUT",{name:data.get("name"),billing_email:data.get("billing_email")||null});
  }
  if(!org.data)return <Notice error={org.error} retry={org.reload}/>;
  const {name,role,plan_label,billing_email}=org.data;
  return <><Heading title={name} description={plan_label+" plan · "+role}/>
    {status && <p role="status">{status}</p>}
    {role==="owner" && <form className="dash-card studio-form" onSubmit={edit}>
      <h2>Organization settings</h2><label>Name<input name="name" defaultValue={name} maxLength={120} required/></label>
      <label>Billing email<input name="billing_email" defaultValue={billing_email??""} type="email"/></label>
      <button className="primary" disabled={busy}>Save settings</button>
    </form>}
    <section className="dash-card studio-form"><h2>Members</h2>
      {members.data ? members.data.map(member=>{
        const canManage=role==="owner" || (role==="admin" && member.role!=="owner");
        return <div className="record-actions" key={member.user_id}>
          <span>{member.email}{member.you ? " (you)" : ""}</span>
          {canManage ? <select aria-label={"Role for "+member.email} value={member.role} disabled={busy} onChange={e=>void action(
            "/organization/members/"+member.user_id,"PUT",{role:e.target.value})}>
            <option>member</option><option>admin</option>{role==="owner" && <option>owner</option>}</select> : <span>{member.role}</span>}
          {(member.you||canManage) && <button className="secondary" disabled={busy} onClick={()=>{
            if(window.confirm(member.you?"Leave this organization?":"Remove this member?"))
              void action("/organization/members/"+member.user_id,"DELETE",undefined,member.you);
          }}>{member.you?"Leave":"Remove"}</button>}
        </div>;
      }) : <Notice error={members.error} retry={members.reload}/>}
    </section>
    {role!=="member" && <Administration role={role} reload={members.reload}/>}
  </>;
}
