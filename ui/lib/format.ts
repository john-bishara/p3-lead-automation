// Pure display helpers (unit-tested with node --test).

export type Tier = "hot" | "warm" | "cold";

export function eur(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—";
  return `€${Math.round(value).toLocaleString("de-DE")}`;
}

// Estimated model cost is tiny; show it in US cents with enough precision to be meaningful.
export function usdCents(usd: number | null | undefined): string {
  if (usd === null || usd === undefined || !Number.isFinite(usd)) return "—";
  const cents = usd * 100;
  if (cents === 0) return "0 ¢";
  return `${cents < 0.1 ? cents.toFixed(3) : cents.toFixed(2)} ¢`;
}

export function ms(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "—";
  return value >= 1000 ? `${(value / 1000).toFixed(1)} s` : `${Math.round(value)} ms`;
}

const NEED: Record<string, string> = {
  solar_pv: "Solar PV",
  heat_pump: "Heat pump",
  battery_storage: "Battery",
  ev_charger: "EV charger",
  service_repair: "Service / repair",
  other: "Other",
};

export function needLabel(need: string | null | undefined): string {
  return need ? NEED[need] ?? need : "—";
}

const TIMELINE: Record<string, string> = {
  asap: "ASAP",
  "1_3_months": "1–3 months",
  "3_6_months": "3–6 months",
  "6_plus_months": "6+ months",
  unknown: "unknown",
};

export function timelineLabel(t: string | null | undefined): string {
  return t ? TIMELINE[t] ?? t : "—";
}

const STATUS: Record<string, string> = {
  crm_written: "In CRM",
  crm_failed: "CRM failed (dead letter)",
  review: "Human review",
  junk: "Junk",
  duplicate: "Duplicate delivery",
  failed: "Failed",
  written: "In CRM",
  dead_lettered: "Dead letter",
  waiting_for_review: "Waiting for review",
};

export function statusLabel(s: string | null | undefined): string {
  if (!s) return "—";
  return STATUS[s] ?? s.replaceAll("_", " ");
}

// Where an extraction came from, in plain words for the dashboard.
export function sourceLabel(source: string | null | undefined): string {
  if (!source) return "—";
  if (source === "rules") return "Rules";
  if (source.startsWith("model (recorded)")) return "Model (recorded)";
  if (source.startsWith("model:")) return "Model (live CLI)";
  if (source.startsWith("mock")) return "Mock (no model)";
  if (source.startsWith("none")) return "No model answer";
  return source;
}

export function countBy<T>(items: T[], key: (item: T) => string): Record<string, number> {
  const out: Record<string, number> = {};
  for (const item of items) {
    const k = key(item);
    out[k] = (out[k] ?? 0) + 1;
  }
  return out;
}

export function share(part: number, total: number): string {
  if (!total) return "0%";
  return `${Math.round((part / total) * 100)}%`;
}
