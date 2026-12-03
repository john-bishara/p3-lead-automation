// Thin client for the backend, through the UI's own /api proxy. Every POST is same-origin JSON.

export type Fields = {
  name: string | null;
  company: string | null;
  email: string | null;
  phone: string | null;
  need: string | null;
  budget_eur: number | null;
  timeline: string;
  urgency: string;
};

export type Overview = {
  mode: string;
  messages: number;
  outcomes: Record<string, number>;
  tiers: Record<string, number>;
  review_open: number;
  dead_letters_open: number;
  drafts_pending: number;
  alerts: number;
  latency_ms: { p50: number | null; p95: number | null };
  est_cost_usd: { total: number; per_lead: number | null; note: string };
  extraction_sources: Record<string, number>;
  hubspot_outage: boolean;
};

export type Lead = {
  id: string;
  message_id: string;
  run_id: string;
  channel: string;
  received_at: string;
  fields: Fields;
  intent: string;
  language: string;
  tier: string | null;
  reasons: string[];
  confidence: number;
  issues: string[];
  crm_status: string;
  fit_score: number | null;
  fit_band: "high" | "medium" | "low" | null;
  fit_reasons: string[] | null;
  owner: string | null;
  territory: string | null;
  contact_match: string | null;
  match_method: string | null;
};

export type Run = {
  id: string;
  message_id: string;
  mode: string;
  latency_ms: number;
  stages: Record<string, number>;
  est_cost_usd: number;
  outcome: string;
  extraction_source: string;
};

export type ReviewItem = {
  id: string;
  message_id: string;
  lead_id: string;
  reasons: string[];
  fields: Fields;
  tier: string | null;
  intent: string;
  language: string;
  channel: string;
  text: string;
};

export type QueuedMail = { step: number; due_at: string; subject: string };
export type ApproveResult = { outbox_file: string; sent: boolean; queued_mails: QueuedMail[]; mail_transport: string };

export type Draft = {
  id: string;
  lead_id: string;
  language: string;
  subject: string;
  body: string;
  source: string;
  status: string;
  tier: string;
  fields: Fields;
  followup_preview?: (QueuedMail & { body: string })[];
};

export type DeadLetter = { id: string; lead_id: string; target: string; error: string; attempts: number; status: string; created_at: string };
export type Alert = { id: string; level: string; kind: string; message: string; created_at: string; delivered: string };
export type AuditEvent = { seq: number; ts: string; event: string; actor: string; run_id: string | null; details: Record<string, unknown> };

export type LeadDetail = {
  lead: Lead;
  message: { id: string; channel: string; received_at: string; text: string; meta: Record<string, unknown>; purged: number } | null;
  run: Run | null;
  drafts: Draft[];
  audit: AuditEvent[];
};

export class ApiError extends Error {}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`/api/${path}`, { cache: "no-store", ...init });
  if (res.status === 401 && typeof window !== "undefined" && window.location.pathname !== "/login") {
    window.location.href = "/login";  // not signed in, or the session expired
  }
  const text = await res.text();
  const data = text ? JSON.parse(text) : null;
  if (!res.ok) throw new ApiError((data && data.detail) || `HTTP ${res.status}`);
  return data as T;
}

function post<T>(path: string, body: unknown = {}, headers: Record<string, string> = {}): Promise<T> {
  return call<T>(path, {
    method: "POST",
    headers: { "content-type": "application/json", ...headers },
    body: JSON.stringify(body),
  });
}

export type Me = { user: string; role: "reviewer" | "admin" };

export const api = {
  me: () => call<Me>("me"),
  login: (username: string, password: string) => post<{ user: string; role: string }>("login", { username, password }),
  logout: () => post<{ ok: boolean }>("logout"),
  overview: () => call<Overview>("overview"),
  leads: () => call<Lead[]>("leads"),
  lead: (id: string) => call<LeadDetail>(`leads/${id}`),
  runs: () => call<Run[]>("runs"),
  review: () => call<ReviewItem[]>("review"),
  drafts: () => call<Draft[]>("drafts"),
  deadLetters: () => call<DeadLetter[]>("dead-letters"),
  alerts: () => call<Alert[]>("alerts"),
  audit: () => call<AuditEvent[]>("audit"),
  loadDemo: () => post<{ loaded: number }>("demo/load", { split: "dev" }),
  pollMailbox: () => post<{ results: unknown[] }>("mailbox/poll"),
  setOutage: (on: boolean) => post<{ hubspot_outage: boolean }>("demo/crm-outage", { on }),
  resolve: (id: string, action: "accept" | "junk" | "dismiss", fields?: Partial<Fields>) =>
    post<{ crm?: string | { written_by: "n8n"; handed_off: boolean }; tier?: string }>(`review/${id}/resolve`, { action, fields }),
  // The approve click asks for a signed, single-use token as the signed-in user, then uses it once, right away.
  approveDraft: async (id: string) => {
    const { token } = await post<{ token: string }>(`drafts/${id}/approval-token`, {});
    return post<ApproveResult>(`drafts/${id}/approve`, { token });
  },
  stopFollowups: (leadId: string) => post<{ stopped: number }>(`leads/${leadId}/followups/stop`),
  rejectDraft: (id: string) => post<{ rejected: boolean }>(`drafts/${id}/reject`),
  replay: (id: string) => post<{ ok: boolean; error: string }>(`dead-letters/${id}/replay`),
};
