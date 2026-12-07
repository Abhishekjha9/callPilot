"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useSyncExternalStore, useState, type FormEvent } from "react";
import { api, useResource } from "../lib/dashboard";
import { json, message } from "../lib/studio";

export type Role = "owner" | "admin" | "member";
export type Organization = { id: string; name: string; role: Role };
export type Session = { user: {id:string; email:string; name:string}; organization: Organization | null; organizations: Organization[] };

const noEvents = () => () => {};
function useToken() {
  return useSyncExternalStore(noEvents, () => new URLSearchParams(location.hash.slice(1)).get("token") ?? "", () => "");
}

export function Account({ mode = "login", complete }:
  {mode?: "login" | "signup" | "forgot" | "reset" | "invite"; complete?: (session: Session) => void}) {
  const router = useRouter();
  const finish = complete ?? (() => router.replace(mode === "signup" ? "/dashboard/setup" : "/dashboard"));
  const hydrated = useSyncExternalStore(noEvents, () => true, () => false);
  const token = useToken();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [preview, setPreview] = useState<{organization_name:string; email:string; role:Role; account_exists:boolean}>();
  const [signingIn, setSigningIn] = useState(false);
  const me = useResource<Session>("/auth/me");
  const titles = {login:"Sign in to CallPilot", signup:"Create your account", forgot:"Request a password reset",
    reset:"Reset your password", invite:"Accept invitation"};
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = Object.fromEntries(new FormData(event.currentTarget));
    setBusy(true);
    setError("");
    try {
      if (mode === "forgot") {
        await api("/auth/password/forgot", json("POST", data));
        setNotice("If this account exists, its reset link is in the local mail outbox.");
      } else if (mode === "reset") {
        await api("/auth/password/reset", json("POST", {...data, token}));
        history.replaceState(null, "", location.pathname);
        setNotice("Password updated. Sign in with the new password.");
      } else if (mode === "invite" && !preview) {
        setPreview(await api("/auth/invitations/preview", json("POST", {token})));
      } else if (mode === "invite") {
        if (signingIn) await api("/auth/login", json("POST", {email:preview?.email,password:data.password}));
        const session = await api<Session>("/auth/invitations/accept", json("POST",
          preview?.account_exists ? {token} : {...data, token}));
        history.replaceState(null, "", location.pathname);
        finish(session);
      } else {
        finish(await api<Session>("/auth/" + mode, json("POST", data)));
      }
    } catch (reason) {
      setError(message(reason));
    } finally {
      setBusy(false);
    }
  }
  const needsToken = mode === "reset" || mode === "invite";
  const existing = mode === "invite" && preview?.account_exists;
  return <section className="dash-card login">
    <h1>{titles[mode]}</h1>
    {preview && <p>{preview.organization_name} · {preview.email} · {preview.role}</p>}
    {error && <p role="alert" className="dash-error">{error}</p>}
    {notice ? <p role="status">{notice}</p> : <form method="post" onSubmit={submit}>
      {mode === "signup" && <><label htmlFor="account-name">Name</label><input id="account-name" name="name" maxLength={120} />
        <label htmlFor="account-org">Organization name</label><input id="account-org" name="organization_name" required maxLength={120} /></>}
      {["login","signup","forgot"].includes(mode) && <><label htmlFor="account-email">Email</label>
        <input id="account-email" name="email" type="email" autoComplete="username" required /></>}
      {mode === "invite" && preview && !existing && <><label htmlFor="account-name">Name</label><input id="account-name" name="name" maxLength={120} /></>}
      {existing && me.data?.user.email !== preview.email && !signingIn &&
        <button type="button" className="secondary" onClick={() => setSigningIn(true)}>Sign in as {preview.email}</button>}
      {(["login","signup","reset"].includes(mode) || (preview && (!existing || signingIn))) &&
        <><label htmlFor="account-password">Password</label><input id="account-password" name="password" type="password"
          required maxLength={256} autoComplete={mode === "login" || signingIn ? "current-password" : "new-password"} /></>}
      {needsToken && !token && <p>Open the link from the local mail outbox.</p>}
      <button className="primary" type="submit" disabled={!hydrated || busy || (needsToken && !token) ||
        Boolean(existing && me.data?.user.email !== preview?.email && !signingIn)}>
        {busy ? "Working…" : mode === "invite" && !preview ? "Review invitation" : titles[mode]}
      </button>
    </form>}
    <div className="record-actions">
      {mode !== "login" && <Link href="/login">Sign in</Link>}
      {mode === "login" && <><Link href="/signup">Create account</Link><Link href="/forgot-password">Forgot password?</Link></>}
    </div>
  </section>;
}

export function OrganizationControls({session, changed}: {session:Session; changed:(value:Session)=>void}) {
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState("");
  async function update(path:string, data:object) {
    setBusy(true); setError("");
    try { changed(await api<Session>(path,json("POST",data))); }
    catch (reason) { setError(message(reason)); }
    finally { setBusy(false); }
  }
  return <div className="studio-form">
    {!!session.organizations.length && <label>Organization
      <select aria-label="Organization" disabled={busy} value={session.organization?.id ?? ""}
        onChange={event=>void update("/auth/organization",{organization_id:event.target.value})}>
        {!session.organization && <option value="" disabled>Choose organization</option>}
        {session.organizations.map(org=><option key={org.id} value={org.id}>{org.name}</option>)}
      </select></label>}
    <form onSubmit={e=>{e.preventDefault(); void update("/organizations",{name:new FormData(e.currentTarget).get("name")});}}>
      <label>New organization<input name="name" required maxLength={120} /></label>
      <button className="secondary" disabled={busy}>Create organization</button>
    </form>
    {error && <p role="alert" className="dash-error">{error}</p>}
  </div>;
}
