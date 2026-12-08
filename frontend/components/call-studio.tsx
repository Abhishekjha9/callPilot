"use client";

import {
  RoomAudioRenderer, RoomContext, useConnectionState, useLocalParticipant,
  useVoiceAssistant,
} from "@livekit/components-react";
import { ConnectionState, Room, RoomEvent, type TextStreamHandler } from "livekit-client";
import Link from "next/link";
import type { Session } from "./account";
import { prepareRecording } from "../lib/recording";
import { BrandMark } from "./brand";
import { useResource } from "../lib/dashboard";
import { pendingRecordings, pruneRecording, sendRecording, stageRecording, type PendingRecording } from "../lib/recording-outbox";
import { useEffect, useRef, useState } from "react";

const apiUrl = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";
const callClock = () => performance.now();
const waveform = [12, 20, 16, 30, 48, 62, 38, 72, 94, 62, 82, 112, 80, 58, 90, 72, 44, 62, 42, 26, 38, 22, 12];
type Phase = "Idle" | "Connecting" | "Connected" | "Listening" | "Thinking" | "Speaking" | "Disconnected" | "Error";

async function getSession(signal: AbortSignal, consent: boolean, organizationId: string, agentId?: string, test = false, mockNumber?: string, outboundContact?: string) {
  const path = outboundContact ? "/api/outbound/contacts/" + outboundContact + "/join"
    : mockNumber ? "/api/mock-telephony/calls" : "/api/livekit/token";
  const response = await fetch(apiUrl + path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-CallPilot-Organization": organizationId },
    body: JSON.stringify(outboundContact ? { recording_consent: consent }
      : mockNumber ? { number: mockNumber, recording_consent: consent }
      : { recording_consent: consent, agent_id: agentId, test }),
    credentials: "include",
    signal: AbortSignal.any([signal, AbortSignal.timeout(10000)]),
    cache: "no-store",
  });
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Could not create a call.");
  if (typeof data.serverUrl !== "string" || typeof data.participantToken !== "string") {
    throw new Error("The call service returned invalid connection details.");
  }
  return {
    url: data.serverUrl as string, token: data.participantToken as string,
    callId: typeof data.callId === "string" ? data.callId : undefined,
    recordingToken: typeof data.recordingToken === "string" ? data.recordingToken : undefined,
    persona: typeof data.agentName === "string" && typeof data.organization === "string"
      ? { name: data.agentName as string, organization: data.organization as string } : undefined,
  };
}

function micError(error: unknown) {
  if (error instanceof DOMException && error.name === "NotAllowedError") {
    return "Microphone permission was denied. Allow it in your browser and try again.";
  }
  return "The microphone could not start. Check your input device and try again.";
}

type AgentChoice = { id: string; name: string; organization: string; active: boolean; archived_at: string | null; is_default: boolean };
type StudioProps = { target?: AgentChoice; embedded?: boolean; mockNumber?: string; outboundContact?: string; bare?: boolean };

export function CallStudio({ target, embedded = false, mockNumber, outboundContact, bare = false }: StudioProps) {
  const session = useResource<Session>("/auth/me");
  const [requested, setRequested] = useState(0);
  const current = session.data;
  if (!current?.organization) return <section className="dash-card login">
    {session.status === 401 ? <Link className="primary" href="/login">Sign in to make a call</Link>
      : current ? <Link className="primary" href="/dashboard">Choose an organization</Link>
      : <p role="status">{session.error ?? "Loading the voice workspace…"}</p>}
  </section>;
  return <RoomSession key={current.user.id + ":" + current.organization.id + ":" + requested}
    userId={current.user.id} organizationId={current.organization.id} target={target} embedded={embedded} mockNumber={mockNumber} outboundContact={outboundContact} bare={bare}
    onNewSession={() => setRequested(requested + 1)} />;
}

function Settings() {
  const [status, setStatus] = useState("Check whether the backend is reachable and configured.");
  async function check() {
    setStatus("Checking…");
    try {
      const response = await fetch(apiUrl + "/health", { signal: AbortSignal.timeout(5000), cache: "no-store" });
      if (!response.ok) throw new Error();
      const health = await response.json();
      setStatus(health.livekitConfigured ? "Backend ready. LiveKit credentials are configured." : "Backend reachable. LiveKit credentials are missing.");
    } catch {
      setStatus("Backend unreachable.");
    }
  }
  return <aside className="settings">
    <h2>Connection settings</h2>
    <p>Language: English · Audio: browser default devices</p>
    <p aria-live="polite">{status}</p>
    <button className="secondary" onClick={check}>Check backend</button>
  </aside>;
}

type RoomOptions = StudioProps & { userId: string; organizationId: string; onNewSession: () => void };

function RoomSession(options: RoomOptions) {
  const [room] = useState(() => new Room());
  return <RoomContext.Provider value={room}><Studio room={room} {...options} /></RoomContext.Provider>;
}

function Studio({ room, onNewSession, target, embedded, userId, organizationId, mockNumber, outboundContact, bare }: RoomOptions & { room: Room }) {
  const catalog = useResource<AgentChoice[]>("/agents");
  const [selection, setSelection] = useState("");
  const [callPersona, setCallPersona] = useState<{ name: string; organization: string }>();
  const selectable = (catalog.data ?? []).filter(agent => agent.active && !agent.archived_at);
  const chosen = target ?? selectable.find(agent => agent.id === selection) ?? selectable.find(agent => agent.is_default) ?? selectable[0];
  const persona = callPersona ?? chosen ?? { name: "Alex", organization: "Vertexx Studio" };
  const Shell = embedded ? "div" : "main";
  const [settings, setSettings] = useState(false);
  const [phase, setPhase] = useState<Phase>("Idle");
  const [failure, setFailure] = useState("");
  const [connectedAt, setConnectedAt] = useState<number>();
  const [elapsed, setElapsed] = useState(0);
  const [muting, setMuting] = useState(false);
  const [needsAudio, setNeedsAudio] = useState(false);
  const [showConsent, setShowConsent] = useState(false);
  const consentTitle = useRef<HTMLHeadingElement>(null);
  useEffect(() => { if (showConsent) consentTitle.current?.focus(); }, [showConsent]);
  const [pending, setPending] = useState<PendingRecording[]>([]);
  const [captureStatus, setCaptureStatus] = useState("");
  const capture = useRef<{
    recorder: ReturnType<typeof prepareRecording>; callId?: string; token?: string;
  } | null>(null);
  const operation = useRef<AbortController | null>(null);
  const mockCall = useRef<string | undefined>(undefined);
  const { isMicrophoneEnabled, localParticipant } = useLocalParticipant();
  const connection = useConnectionState();
  const { state, agentAttributes } = useVoiceAssistant();
  const agentError = agentAttributes?.["callpilot.error"];
  const [messages, setMessages] = useState<Record<string, { caller: boolean; timestamp: number; text: string; final: boolean }>>({});
  const transcriptEnd = useRef<HTMLDivElement>(null);
  const active = phase === "Connecting" || phase === "Connected";

  useEffect(() => {
    const disconnected = () => {
      if (!operation.current) return;
      operation.current.abort();
      if (capture.current) {
        void capture.current.recorder.finish(false);
        capture.current = null;
        setCaptureStatus("Recording incomplete after disconnection.");
      }
      operation.current = null;
      setPhase("Disconnected");
      setFailure("The connection ended unexpectedly. Start a new call to reconnect.");
    };
    const audioChanged = () => setNeedsAudio(!room.canPlaybackAudio);
    let mounted = true;
    const transcription: TextStreamHandler = async (reader, sender) => {
      const { id, timestamp, attributes } = reader.info;
      const identity = sender.identity;
      const caller = identity === room.localParticipant.identity || identity.startsWith("caller-");
      const key = identity + ":" + (attributes?.["lk.segment_id"] || id);
      const final = attributes?.["lk.transcription_final"] === "true";
      let text = "";
      try {
        for await (const chunk of reader) {
          if (!mounted) return;
          text += chunk;
          if (!text.trim()) continue;
          setMessages(previous => {
            if (previous[key]?.final && !final) return previous;
            return { ...previous, [key]: { caller, timestamp: previous[key]?.timestamp ?? timestamp, text, final } };
          });
        }
      } catch (error) {
        if (mounted && room.state === ConnectionState.Connected) console.warn("Transcription stream interrupted", error);
      }
    };
    room.registerTextStreamHandler("lk.transcription", transcription);
    room.on(RoomEvent.Disconnected, disconnected).on(RoomEvent.AudioPlaybackStatusChanged, audioChanged);
    return () => {
      mounted = false;
      void capture.current?.recorder.finish(false);
      capture.current = null;
      room.unregisterTextStreamHandler("lk.transcription");
      room.off(RoomEvent.Disconnected, disconnected).off(RoomEvent.AudioPlaybackStatusChanged, audioChanged);
      operation.current?.abort();
      operation.current = null;
      void room.disconnect();
    };
  }, [room]);

  useEffect(() => {
    let mounted = true;
    void pendingRecordings().then(async items => {
      const remaining = (await Promise.all(items.map(async item => await pruneRecording(item) || item.userId !== userId || item.organizationId !== organizationId ? null : item))).filter(item => item !== null);
      if (mounted) setPending(remaining);
    }).catch(() => {});
    return () => { mounted = false; };
  }, [userId, organizationId]);

  useEffect(() => {
    transcriptEnd.current?.scrollIntoView({ block: "nearest" });
  }, [messages]);

  useEffect(() => {
    if (phase !== "Connected" || !connectedAt) return;
    const timer = window.setInterval(() => setElapsed(Math.floor((callClock() - connectedAt) / 1000)), 1000);
    return () => window.clearInterval(timer);
  }, [connectedAt, phase]);

  useEffect(() => {
    if (phase !== "Connected" || (state !== "connecting" && state !== "initializing")) return;
    const timer = window.setTimeout(() => {
      operation.current?.abort();
      operation.current = null;
      setFailure("The assistant is busy or unavailable right now, so the call was ended. Please try again in a few minutes.");
      setPhase("Error");
      if (capture.current) {
        void capture.current.recorder.finish(false);
        capture.current = null;
        setCaptureStatus("Recording incomplete.");
      }
      void room.disconnect();
    }, 20000);  // normal dispatch takes a few seconds; never leave a caller in silence longer than this
    return () => window.clearTimeout(timer);
  }, [phase, room, state]);

  useEffect(() => {
    if (phase !== "Connected" || !agentError) return;
    const timer = window.setTimeout(() => {
      operation.current?.abort();
      operation.current = null;
      setFailure(agentError === "agent-config"
        ? "The selected agent or Piper voice could not load. Check its settings and try again."
        : agentError === "local-model"
          ? "A local voice model failed. Check Ollama and the voice agent logs, then retry."
          : "The voice provider failed. Check the voice agent logs, then retry.");
      setPhase("Error");
      if (capture.current) {
        void capture.current.recorder.finish(false);
        capture.current = null;
        setCaptureStatus("Recording incomplete.");
      }
      void room.disconnect();
    }, 0);
    return () => window.clearTimeout(timer);
  }, [agentError, phase, room]);

  async function start(consent: boolean) {
    if (operation.current) return;
    const controller = new AbortController();
    operation.current = controller;
    setPhase("Connecting");
    setFailure("");
    setShowConsent(false);
    setCaptureStatus(consent ? "Preparing recording…" : "Recording disabled.");
    void room.startAudio().catch(() => setNeedsAudio(true));
    let step: "token" | "room" | "mic" = "token";
    try {
      if (consent) capture.current = { recorder: prepareRecording(room, () => setCaptureStatus("Recording"), () => { void finishRecording(false); }) };
      const session = await getSession(controller.signal, consent, organizationId, chosen?.id, Boolean(target), mockNumber, outboundContact);
      if (mockNumber || outboundContact) mockCall.current = session.callId;
      if (controller.signal.aborted) { await closeMockCall(); return; }
      setCallPersona(session.persona);
      if (capture.current) {
        capture.current.callId = session.callId;
        capture.current.token = session.recordingToken;
        capture.current.recorder.attach();

      }
      step = "room";
      await room.connect(session.url, session.token, { maxRetries: 2 });
      if (controller.signal.aborted) {
        await room.disconnect();
        return;
      }
      step = "mic";
      await room.localParticipant.setMicrophoneEnabled(true);
      if (controller.signal.aborted) {
        await room.disconnect();
        return;
      }
      setConnectedAt(callClock());
      setNeedsAudio(!room.canPlaybackAudio);
      setPhase("Connected");
    } catch (error) {
      if (controller.signal.aborted) return;
      operation.current = null;
      setPhase("Error");
      setFailure(step === "mic" ? micError(error) : step === "room"
        ? "LiveKit could not connect. Check your network and the backend configuration."
        : error instanceof Error && error.name === "Error" ? error.message
        : "The call service could not be reached. Check that the backend is running.");
      await finishRecording(false);
      await room.disconnect();
      await closeMockCall(true);
    }
  }

  async function closeMockCall(failed = false) {
    if (!mockCall.current) return;
    const path = (outboundContact ? "/api/outbound/calls/" : "/api/mock-telephony/calls/") +
      mockCall.current + "/hangup?failed=" + failed;
    mockCall.current = undefined;
    await fetch(apiUrl + path, {
      method: "POST", credentials: "include", signal: AbortSignal.timeout(4000),
      headers: { "X-CallPilot-Organization": organizationId },
    }).catch(() => {});
  }

  async function end() {
    operation.current?.abort();
    operation.current = null;
    setPhase("Disconnected");
    setFailure("");
    const saving = finishRecording(true);
    await room.disconnect();
    await Promise.all([saving, closeMockCall()]);
  }

  async function finishRecording(keep: boolean, stopped = false) {
    const current = capture.current;
    capture.current = null;
    if (!current) return;
    if (keep) setCaptureStatus("Uploading recording…");
    const audio = await current.recorder.finish(keep);
    if (!current.callId || !current.token) {
      setCaptureStatus("Recording unavailable.");
      return;
    }
    const endpoint = apiUrl + "/api/calls/" + current.callId + "/recording";
    const headers = { Authorization: "Bearer " + current.token };
    if (stopped) {
      void fetch(endpoint + "/stopped", { method: "POST", headers, signal: AbortSignal.timeout(5000) }).catch(() => {});
    }
    if (!audio) {
      await fetch(endpoint + "/failed", { method: "POST", headers, signal: AbortSignal.timeout(5000) }).catch(() => {});
      setCaptureStatus("Recording failed. No audio was saved.");
      return;
    }
    const upload = { ...audio, callId: current.callId, token: current.token, endpoint, userId, organizationId, created: Date.now() };
    const staged = await stageRecording(upload).then(() => true).catch(() => false);
    if (await sendRecording(upload)) {
      setCaptureStatus("Recording saved.");
    } else {
      if (staged) setPending(items => [...items.filter(item => item.callId !== upload.callId), upload]);
      setCaptureStatus(staged
        ? "Recording upload failed. Retry here or reopen the voice workspace."
        : "Recording upload failed, and this browser could not save a retry copy.");
    }
  }

  async function retryUploads() {
    setCaptureStatus("Uploading recording…");
    const failed = (await Promise.all(pending.map(async item =>
      await pruneRecording(item).catch(() => false) || await sendRecording(item) ? null : item))).filter(item => item !== null);
    setPending(failed);
    setCaptureStatus(failed.length ? "Recording upload failed. Retry when the connection is available." : "Recording retries finished.");
  }

  async function toggleMicrophone() {
    setMuting(true);
    try {
      await localParticipant.setMicrophoneEnabled(!isMicrophoneEnabled);
      setFailure("");
    } catch (error) {
      setFailure(micError(error));
    } finally {
      setMuting(false);
    }
  }

  const visiblePhase: Phase = phase !== "Connected" ? phase
    : connection === ConnectionState.Reconnecting ? "Connecting"
    : state === "listening" ? "Listening" : state === "thinking" ? "Thinking"
    : state === "speaking" ? "Speaking" : "Connected";
  const duration = [Math.floor(elapsed / 60), elapsed % 60].map(n => String(n).padStart(2, "0")).join(":");
  const transcript = Object.entries(messages);
  const transport = connection === ConnectionState.Reconnecting ? "Reconnecting"
    : connection === ConnectionState.Connected && active ? "Online"
    : phase === "Connecting" ? "Connecting" : "Offline";

  return (
    <Shell className={embedded || bare ? "embedded-studio" : "shell mx-auto"}>
      {!embedded && <header className={bare ? "topbar topbar-bare" : "topbar"}>
        {bare ? <span /> : <div className="brand"><BrandMark /> CallPilot <span>AI</span></div>}
        <div className="header-controls">
          <span className="transport" aria-label={`Connection ${transport.toLowerCase()}`}>{transport}</span>
          {!bare && <Link className="secondary" href="/dashboard">Dashboard</Link>}
          <button className="secondary" aria-expanded={settings} onClick={() => setSettings(!settings)}>Settings</button>
        </div>
      </header>}
      {settings && <Settings />}
      <div className="intro">
        <h1 className={bare ? "visually-hidden" : undefined}>{outboundContact ? "Simulated outbound voice" : mockNumber ? "Mock line " + mockNumber : embedded ? "Test " + persona.name : "Browser test call"}</h1>
        <p>Talk with {persona.name}, the AI assistant for {persona.organization}.</p>
        {phase === "Idle" && !showConsent && !target && selectable.length > 1 &&
          <label className="workspace-agent">Agent
            <select aria-label="Agent" value={chosen?.id ?? ""} onChange={event => setSelection(event.target.value)}>
              {selectable.map(agent => <option value={agent.id} key={agent.id}>{agent.name} · {agent.organization}</option>)}
            </select>
          </label>}
      </div>
      <div className="studio">
        <RoomAudioRenderer />
        <section className="panel call" aria-label="Voice call">
          <div className="panel-heading">
            <h2>Voice call</h2>
            <span className="status" data-phase={visiblePhase} role="status"><i />{visiblePhase}</span>
          </div>
          <div className="voice-stage">
            <div className="wave" data-speaking={visiblePhase === "Speaking"} aria-hidden="true">
              {waveform.map((height, index) => <span key={index} style={{ height, animationDelay: (index % 7) * -80 + "ms" }} />)}
            </div>
            <h3>{persona.name}</h3>
            <p>{persona.organization} · AI assistant</p>
            <div className="duration" aria-label="Call duration">{duration}</div>
          </div>
          <div className="controls">
            {phase === "Idle" && !showConsent && (chosen
              ? <button className="primary" onClick={() => setShowConsent(true)}>{outboundContact ? "Join simulated call" : mockNumber ? "Simulate incoming call" : "Start call"}</button>
              : <Link className="secondary" href="/dashboard/agents">View agents</Link>)}
            {active && captureStatus === "Recording" && <button className="secondary" onClick={() => void finishRecording(true, true)}>Stop recording</button>}
            {active && <>
              <button className="secondary" disabled={phase !== "Connected" || muting} onClick={toggleMicrophone}>
                {isMicrophoneEnabled ? "Mute" : "Unmute"}
              </button>
              <button className="danger" onClick={end}>End call</button>
            </>}
            {!active && phase !== "Idle" && <button className="primary" onClick={onNewSession}>New call</button>}
            {active && needsAudio && <button className="secondary" onClick={() => void room.startAudio().catch(() => setNeedsAudio(true))}>Enable sound</button>}
          </div>
          {phase === "Idle" && showConsent && <section className="consent-choice" aria-labelledby="consent-title">
            <h3 id="consent-title" tabIndex={-1} ref={consentTitle}>Record this call?</h3>
            <p>Recording captures you and the assistant. Audio is saved privately on this computer. You can stop recording during the call.</p>
            <div className="controls">
              <button className="primary" onClick={() => void start(true)}>Allow recording</button>
              <button className="secondary" onClick={() => void start(false)}>Continue without recording</button>
              <button className="secondary" onClick={() => setShowConsent(false)}>Cancel</button>
            </div>
          </section>}
          {pending.length > 0 && captureStatus !== "Uploading recording…" &&
            <button className="secondary retry-recording" onClick={() => void retryUploads()}>Retry pending recording upload</button>}
          {captureStatus && <p className="record-consent" aria-live="polite">{captureStatus}</p>}
          {failure && <p role="alert" className="failure">{failure}</p>}
        </section>
        <section className="panel conversation" aria-label="Conversation transcript">
          <div className="panel-heading"><h2>Conversation</h2><span className="transcript-label">Transcript</span></div>
          <div className="messages" role="log" aria-label="Messages">
            {!transcript.length && <div className="empty">Your conversation will appear here once you start speaking with the assistant.</div>}
            {transcript.map(([key, message]) => {
              const { caller, timestamp } = message;
              return <article key={key} className={caller ? "message caller" : "message"}>
                <div className="message-meta">
                  <strong>{caller ? "You" : persona.name}</strong>
                  <time>{new Date(timestamp).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}</time>
                </div>
                <p>{message.text}</p>
              </article>;
            })}
            <div ref={transcriptEnd} />
          </div>
        </section>
      </div>
      <footer>CallPilot AI <span>·</span> English voice session</footer>
    </Shell>
  );
}
