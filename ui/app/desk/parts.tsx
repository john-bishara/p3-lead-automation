import type { ReactNode } from "react";

const TONES: Record<string, string> = {
  hot: "bg-hot-soft text-hot border-hot/30",
  warm: "bg-warm-soft text-warm border-warm/30",
  cold: "bg-cold-soft text-cold border-cold/30",
  ok: "bg-ok-soft text-ok border-ok/30",
  alert: "bg-alert-soft text-alert border-alert/30",
  muted: "bg-panel text-muted border-line",
};

export function Pill({ tone = "muted", children }: { tone?: string; children: ReactNode }) {
  return (
    <span className={`inline-flex items-center rounded-full border px-2 py-0.5 text-xs font-semibold ${TONES[tone] ?? TONES.muted}`}>
      {children}
    </span>
  );
}

export function tierTone(tier: string | null | undefined): string {
  return tier === "hot" || tier === "warm" || tier === "cold" ? tier : "muted";
}

export function statusTone(status: string): string {
  if (status === "crm_written" || status === "written") return "ok";
  if (status === "crm_failed" || status === "dead_lettered" || status === "failed") return "alert";
  if (status === "review" || status === "waiting_for_review") return "warm";
  return "muted";
}

export function Tile({ label, value, hint, tone }: { label: string; value: ReactNode; hint?: string; tone?: "alert" | "ok" }) {
  const ring = tone === "alert" ? "border-alert/50" : tone === "ok" ? "border-ok/40" : "border-line";
  return (
    <div className={`rounded-lg border ${ring} bg-panel p-3`}>
      <div className="text-xs font-semibold uppercase tracking-wide text-muted">{label}</div>
      <div className="tabular mt-1 text-2xl font-semibold">{value}</div>
      {hint ? <div className="mt-0.5 text-xs text-muted">{hint}</div> : null}
    </div>
  );
}

export function Button({
  children,
  onClick,
  kind = "secondary",
  disabled,
  label,
}: {
  children: ReactNode;
  onClick: () => void;
  kind?: "primary" | "secondary" | "danger";
  disabled?: boolean;
  label?: string;
}) {
  const styles = {
    primary: "bg-accent text-white hover:bg-accent-dark border-accent",
    secondary: "bg-panel text-ink hover:bg-paper border-line",
    danger: "bg-panel text-alert hover:bg-alert-soft border-alert/40",
  }[kind];
  return (
    <button
      type="button"
      aria-label={label}
      disabled={disabled}
      onClick={onClick}
      className={`rounded-md border px-3 py-1.5 text-sm font-semibold transition disabled:cursor-not-allowed disabled:opacity-50 ${styles}`}
    >
      {children}
    </button>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <p className="rounded-lg border border-dashed border-line p-6 text-center text-sm text-muted">{children}</p>;
}
