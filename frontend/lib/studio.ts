export type AgentInput = {
  name: string;
  description: string;
  organization: string;
  system_prompt: string;
  greeting: string;
  language: "en";
  voice: string;
  objectives: string;
  tone: string;
  max_duration_seconds: number;
  active: boolean;
  knowledge_ids: string[];
  tools: ToolName[];
};

export const toolOptions = [
  { name: "check_availability", label: "Check appointment availability", requires: null },
  { name: "propose_appointment", label: "Propose appointment booking", requires: "check_availability" },
  { name: "confirm_appointment", label: "Confirm appointment booking", requires: "propose_appointment" },
  { name: "capture_lead", label: "Capture or update lead information", requires: null },
] as const;

export type ToolName = typeof toolOptions[number]["name"];

export const weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];

export type Scheduling = {
  agent_id: string;
  configured: boolean;
  timezone: string;
  duration_minutes: number;
  min_notice_minutes: number;
  horizon_days: number;
  pending_ttl_seconds: number;
  rules: { weekday: number; start_time: string; end_time: string }[];
  exceptions: { day: string; kind: "closed" | "open"; start_time: string | null; end_time: string | null; note: string }[];
};

export type Slot = { start: string; end: string; label: string };

export type Appointment = {
  id: string;
  agent_id: string;
  agent_name: string;
  call_id: string | null;
  lead_id: string | null;
  rescheduled_from_id: string | null;
  starts_at: string;
  ends_at: string;
  timezone: string;
  local_start: string;
  status: "confirmed" | "cancelled" | "rescheduled";
  source: string;
  caller_name: string | null;
  caller_phone: string | null;
  caller_email: string | null;
  notes: string;
  cancelled_at: string | null;
  cancel_reason: string | null;
  created_at: string;
};

export type AppointmentDetail = Appointment & {
  events: { id: string; kind: string; actor: string; detail: Record<string, unknown>; created_at: string }[];
};

export type ToolActivity = {
  executions: {
    id: string; tool: string; status: string; http_status: number; error_code: string | null;
    request: Record<string, unknown>; response: Record<string, unknown>; duration_ms: number; created_at: string;
  }[];
  actions: {
    id: string; summary: string; status: string; ambiguous_replies: number; expires_at: string;
    presented_at: string | null; resolved_at: string | null; appointment_id: string | null; created_at: string;
  }[];
};

export type Agent = AgentInput & {
  id: string;
  is_default: boolean;
  created_at: string;
  updated_at: string;
  archived_at: string | null;
};

export type Source = {
  id: string;
  name: string;
  category: string;
  enabled: boolean;
  filename: string;
  kind: string;
  size_bytes: number;
  revision: number;
  updated_at: string;
  status: string;
};

export const leadStatuses = ["new", "qualified", "interested", "follow_up", "converted", "not_interested"] as const;

export type LeadStatus = typeof leadStatuses[number];

export type Lead = {
  id: string;
  agent_id: string;
  agent_name: string;
  name: string | null;
  email: string | null;
  phone: string | null;
  company: string | null;
  service: string | null;
  requirements: string | null;
  budget: string | null;
  timeline: string | null;
  status: LeadStatus;
  follow_up_required: boolean;
  summary: string;
  notes: string;
  manually_edited: boolean;
  created_at: string;
  updated_at: string;
};

export function json(method: string, data?: unknown): RequestInit {
  return { method, ...(data !== undefined && {
    headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
  }) };
}

export function message(error: unknown) {
  return error instanceof Error ? error.message : "The request failed.";
}

export const receptionistInstructions = "You are the business’s receptionist. Keep answers brief and friendly. Use the business knowledge for factual answers. If you are unsure, say so and offer a follow-up.";

export function textKnowledge(content: string, method: "POST" | "PUT" = "POST"): RequestInit {
  return { method, body: new Blob([content], { type: "text/plain;charset=utf-8" }), signal: AbortSignal.timeout(25000) };
}
