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
