"use client";

import { useEffect, useState } from "react";

export const API = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

let expectedOrganization: string | null = null;

export function expectOrganization(id: string | null) {
  expectedOrganization = id;
}

export async function api<T>(path: string, options: RequestInit = {}): Promise<T> {
  const headers = new Headers(options.headers);
  if (expectedOrganization && !headers.has("X-CallPilot-Organization")) headers.set("X-CallPilot-Organization", expectedOrganization);
  const response = await fetch(API + "/api" + path, {
    ...options, headers, credentials: "include", cache: "no-store",
    signal: options.signal ?? AbortSignal.timeout(10000),
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    const detail = typeof body?.detail === "string" ? body.detail : Array.isArray(body?.detail)
      ? body.detail.map((issue: { loc?: string[]; msg?: string }) =>
        String(issue.loc?.at(-1) ?? "Field").replaceAll("_", " ") + ": " + (issue.msg ?? "Invalid value")).join(". ")
      : "The request failed.";
    throw new ApiError(response.status, detail);
  }
  return response.json();
}

export function useResource<T>(path: string, interval = 0) {
  const [version, setVersion] = useState(0);
  const [result, setResult] = useState<{ path: string; data?: T; error?: string; status?: number }>();
  useEffect(() => {
    const controller = new AbortController();
    async function load() {
      try {
        const data = await api<T>(path, { signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]) });
        if (!controller.signal.aborted) setResult({ path, data });
      } catch (error) {
        if (!controller.signal.aborted) setResult({
          path, error: error instanceof ApiError ? error.message : "The backend could not be reached.",
          status: error instanceof ApiError ? error.status : undefined,
        });
      }
    }
    void load();
    const timer = interval ? window.setInterval(() => void load(), interval) : undefined;
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [path, version, interval]);
  return { ...(result?.path === path ? result : undefined), reload: () => setVersion(previous => previous + 1) };
}

export type Call = {
  id: string;
  agent_id: string;
  agent_name: string;
  agent_description: string;
  started_at: string | null;
  ended_at: string | null;
  created_at: string;
  duration_seconds: number;
  status: string;
  disconnect_reason: string | null;
  mock_outbound: boolean;
  sip_outbound: boolean;
  mock_number?: string | null;
  channel: "telephone" | "browser" | "simulated_outbound" | "simulated_inbound";
  provider: string | null;
  outcome: "ai_conversation" | "no_conversation" | "failed" | "interrupted" | "in_progress";
  caller_turns: number;
  agent_turns: number;
  recording_status: string;
  recording_consent: "granted" | "declined" | "undecided";
  recording_stopped_at: string | null;
  recording_file_available: boolean | null;
  recording_unavailable_reason: string | null;
  summary_status: string | null;
};

export const RECORDING_MISSING = "Recording unavailable — recovery pending.";
export const recordingMissing = (call: Pick<Call, "recording_status" | "recording_file_available">) =>
  call.recording_status === "ready" && call.recording_file_available === false;
export type Overview = {
  total: number; completed: number; ai_conversations: number; connected_without_conversation: number;
  telephone_calls: number; browser_calls: number; simulated_calls: number; success_rate: number | null;
  unsuccessful: number; average_duration_seconds: number;
  conversation_seconds: number; today: number; daily: { date: string; calls: number }[]; recent: Call[];
};
export type AppSettings = {
  recording_retention_days: number; reporting_timezone: string; summary_model: string; maximum_recording_mib: number;
  inference_mode: "cloud" | "local" | "invalid";
  inference_providers: { name: string; model: string; configured: boolean }[];
};

const stamp = new Intl.DateTimeFormat("en", { dateStyle: "medium", timeStyle: "short", timeZone: "UTC" });
export const formatDate = (value: string) => stamp.format(new Date(value)) + " UTC";

export function duration(seconds: number) {
  const value = Math.round(seconds);
  return value < 60 ? value + "s" : Math.floor(value / 60) + "m " + value % 60 + "s";
}

export function label(value: string | null) {
  return value?.replaceAll("_", " ") ?? "Waiting";
}

export function callChannel(call: Pick<Call, "channel" | "provider">) {
  return call.channel === "telephone" ? call.provider ?? "Telephone" : label(call.channel);
}
