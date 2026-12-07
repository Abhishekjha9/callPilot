"use client";

import Link from "next/link";
import { useState, type FormEvent } from "react";
import { api, useResource } from "../lib/dashboard";
import { json, message, receptionistInstructions, textKnowledge, type Agent, type AgentInput, type Source } from "../lib/studio";
import { CallStudio } from "./call-studio";
import { Heading, Notice, useActiveOrganization } from "./dashboard";

const steps = ["Business details", "AI knowledge", "Receptionist behavior", "Test call"];
const templates = [
  { id: "general", label: "Service business", objectives: "Answer common questions and offer to take a message when the team needs to follow up.", tip: "Describe your services, hours, and how customers can reach you." },
  { id: "home", label: "Home services", objectives: "Ask what help the caller needs, where the work is, and how the team can reach them. Explain what happens next.", tip: "List your service area, the jobs you accept, and how you handle urgent requests." },
  { id: "studio", label: "Salon or studio", objectives: "Help callers choose a service. Take their preferences and contact details for a follow-up.", tip: "List treatments or classes, opening hours, and your cancellation policy." },
  { id: "office", label: "Professional office", objectives: "Explain the services you offer and collect a short message for the right person.", tip: "List who you help, typical enquiries, and how consultations are arranged." },
];

export function GuidedSetup() {
  const organization = useActiveOrganization();
  if (!organization || organization.role === "member") {
    return <Notice>Ask an owner or admin to set up a receptionist. <Link href="/dashboard/agents">View agents</Link></Notice>;
  }
  return <Setup key={organization.id} organizationId={organization.id} organizationName={organization.name} />;
}

function Setup({ organizationId, organizationName }: { organizationId: string; organizationName: string }) {
  const voices = useResource<string[]>("/agents/voices");
  const [step, setStep] = useState(0);
  const [template, setTemplate] = useState(templates[0]);
  const [business, setBusiness] = useState(organizationName);
  const [description, setDescription] = useState("");
  const [notes, setNotes] = useState("");
  const [faq, setFaq] = useState("");
  const [name, setName] = useState("Receptionist");
  const [greeting, setGreeting] = useState("");
  const [objectives, setObjectives] = useState(templates[0].objectives);
  const [tone, setTone] = useState("Friendly and professional");
  const [takeMessages, setTakeMessages] = useState(false);
  const [source, setSource] = useState<{ id: string; text: string; name: string }>();
  const [agent, setAgent] = useState<Agent>();
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [greetingEdited, setGreetingEdited] = useState(false);

  async function next(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError("");
    if (step < 2) {
      if (step === 0 && !business.trim()) {
        setError("Enter your business name.");
        return;
      }
      if (step === 0 && !greetingEdited) setGreeting("Thanks for calling " + business.trim() + ". How can I help?");
      setStep(step + 1);
      return;
    }
    const voice = voices.data?.[0];
    if (saving || !voice) return;
    if (!name.trim() || !greeting.trim()) {
      setError("Enter a receptionist name and greeting.");
      return;
    }
    setSaving(true);
    // Keep the organization pinned even if the user switches while the source is being saved.
    const headers = { "X-CallPilot-Organization": organizationId };
    try {
      const content = [description.trim(), notes.trim(), faq.trim()].filter(Boolean).join("\n\n");
      let knowledgeId: string | undefined;
      if (content) {
        const sourceName = business.trim() + " · Business information";
        if (source?.text === content && source.name === sourceName) {
          knowledgeId = source.id;
        } else {
          const params = new URLSearchParams({ name: sourceName, filename: "business-information.txt", faq: "true" });
          const saved = await api<Source>("/knowledge" + (source ? "/" + source.id : "") + "?" + params,
            { ...textKnowledge(content, source ? "PUT" : "POST"), headers });
          knowledgeId = saved.id;
          setSource({ id: saved.id, text: content, name: sourceName });
        }
      }
      const payload: AgentInput = {
        name: name.trim(), organization: business.trim(), description: description.trim(),
        greeting: greeting.trim(), objectives: objectives.trim(), tone: tone.trim(), system_prompt: receptionistInstructions,
        language: "en", voice, active: true, max_duration_seconds: 900,
        tools: takeMessages ? ["capture_lead"] : [], knowledge_ids: knowledgeId ? [knowledgeId] : [],
      };
      const request = json("POST", payload);
      const saved = await api<Agent>("/agents", { ...request, headers: { ...request.headers, ...headers } });
      setAgent(saved);
      setStep(3);
    } catch (reason) {
      setError(message(reason));
    } finally {
      setSaving(false);
    }
  }

  return <>
    <Heading title="Guided setup" description="Create a receptionist for your business in four steps." />
    <p className="scope-note">Step {step + 1} of {steps.length}</p>
    <ol className="setup-steps" aria-label="Setup progress">
      {steps.map((label, index) => <li key={label} aria-current={step === index ? "step" : undefined}>
        {step > index && <span className="sr-only">Complete: </span>}{label}
      </li>)}
    </ol>
    {agent ? <>
      <section className="dash-card studio-form">
        <h2>Test your receptionist</h2>
        <p>{agent.name} is saved. Ask about your business or try a common caller question.</p>
        <div className="record-actions">
          <Link className="primary" href={"/dashboard/agents/" + agent.id}>Finish setup</Link>
          <Link href={"/dashboard/agents/" + agent.id + "/edit"}>Edit receptionist</Link>
        </div>
      </section>
      <CallStudio target={agent} embedded />
    </> : <form className="dash-card studio-form" onSubmit={next}>
      <h2>{steps[step]}</h2>
      {step === 0 && <>
        <label>Starter template<select value={template.id} onChange={event => {
          const selected = templates.find(item => item.id === event.target.value);
          if (!selected) return;
          if (objectives === template.objectives) setObjectives(selected.objectives);
          setTemplate(selected);
        }}>{templates.map(item => <option value={item.id} key={item.id}>{item.label}</option>)}</select></label>
        <label>Business name<input required maxLength={120} value={business} onChange={event => setBusiness(event.target.value)} /></label>
        <label>What does your business do? <span className="scope-note">Optional</span>
          <textarea rows={3} maxLength={2000} value={description} onChange={event => setDescription(event.target.value)} /></label>
      </>}
      {step === 1 && <>
        <p>{template.tip} You can add or edit knowledge later.</p>
        <label>Business information<textarea rows={5} maxLength={20000} value={notes} onChange={event => setNotes(event.target.value)} /></label>
        <label>Frequently asked questions<textarea rows={5} maxLength={20000} value={faq} onChange={event => setFaq(event.target.value)}
          placeholder={"Q: What are your hours?\nA: We’re open weekdays from 9 am to 5 pm."} /></label>
      </>}
      {step === 2 && <>
        <label>Receptionist name<input required maxLength={80} value={name} onChange={event => setName(event.target.value)} /></label>
        <label>How should calls begin?<textarea required rows={2} maxLength={500} value={greeting}
          onChange={event => { setGreeting(event.target.value); setGreetingEdited(true); }} /></label>
        <label>Tone<input maxLength={120} value={tone} onChange={event => setTone(event.target.value)} /></label>
        <label>What should your receptionist do?<textarea rows={4} maxLength={3000} value={objectives} onChange={event => setObjectives(event.target.value)} /></label>
        <label className="studio-checkbox"><input type="checkbox" checked={takeMessages} onChange={event => setTakeMessages(event.target.checked)} />
          Save caller contact details for follow-up</label>
        {!voices.data?.length && <Notice error={voices.error} retry={voices.reload}>
          {voices.data ? "Install a local voice before creating the receptionist." : "Checking available voices…"}
        </Notice>}
      </>}
      {error && <p className="dash-error" role="alert">{error}</p>}
      <div className="record-actions">
        {step > 0 && <button type="button" className="secondary" disabled={saving} onClick={() => { setError(""); setStep(step - 1); }}>Back</button>}
        <button className="primary" type="submit" disabled={saving || (step === 2 && !voices.data?.length)}>
          {saving ? "Saving…" : step === 2 ? "Save and continue to test" : "Continue"}
        </button>
        {!saving && <Link href="/dashboard">Skip setup</Link>}
      </div>
    </form>}
  </>;
}
