"use client";

import { useCallback, useEffect, useState } from "react";
import {
  api,
  ApiError,
  type Alert,
  type ApproveResult,
  type AuditEvent,
  type DeadLetter,
  type Draft,
  type Lead,
  type LeadDetail,
  type Me,
  type Overview,
  type ReviewItem,
  type Run,
} from "@/lib/api";
import { eur, ms, needLabel, share, sourceLabel, statusLabel, timelineLabel, usdCents } from "@/lib/format";
import { Button, Empty, Pill, Tile, statusTone, tierTone } from "./desk/parts";

// After approval the reply and its follow-ups are queued for the mailer (a mock outbox unless real Gmail is on).
function approvedNotice(r: ApproveResult): string {
  const followups = r.queued_mails.filter((m) => m.step > 0).length;
  if (r.queued_mails.length === 0) return "Approved. No email address: answer this lead on its own channel.";
  const where = r.mail_transport === "gmail" ? "sent through Gmail" : "written to the mock outbox (nothing leaves the machine)";
  return `Approved: the reply and ${followups} follow-up${followups === 1 ? "" : "s"} are queued and will be ${where}.`;
}

type Tab = "leads" | "runs" | "review" | "drafts" | "failures" | "audit";

type Data = {
  overview: Overview | null;
  leads: Lead[];
  review: ReviewItem[];
  drafts: Draft[];
  deadLetters: DeadLetter[];
  alerts: Alert[];
  audit: AuditEvent[];
  runs: Run[];
};

const EMPTY: Data = { overview: null, leads: [], review: [], drafts: [], deadLetters: [], alerts: [], audit: [], runs: [] };

export default function Page() {
  const [data, setData] = useState<Data>(EMPTY);
  const [tab, setTab] = useState<Tab>("leads");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [detail, setDetail] = useState<LeadDetail | null>(null);
  const [me, setMe] = useState<Me | null>(null);

  const refresh = useCallback(async () => {
    try {
      const [overview, leads, review, drafts, deadLetters, alerts, audit, runs] = await Promise.all([
        api.overview(), api.leads(), api.review(), api.drafts(), api.deadLetters(), api.alerts(), api.audit(), api.runs(),
      ]);
      setData({ overview, leads, review, drafts, deadLetters, alerts, audit, runs });
      setError(null);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "API unreachable");
    }
  }, []);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect -- initial load from the API
    void refresh();
    api.me().then(setMe, () => setMe(null));
  }, [refresh]);

  const act = useCallback(
    async <T,>(fn: () => Promise<T>, done: string | ((result: T) => string)) => {
      setBusy(true);
      try {
        const result = await fn();
        setNotice(typeof done === "function" ? done(result) : done);
      } catch (e) {
        setNotice(null);
        setError(e instanceof ApiError ? e.message : "request failed");
      } finally {
        setBusy(false);
        await refresh();
      }
    },
    [refresh],
  );

  const ov = data.overview;
  const tabs: { key: Tab; label: string; count?: number; tone?: string }[] = [
    { key: "leads", label: "Leads", count: data.leads.length },
    { key: "review", label: "Review queue", count: data.review.length, tone: data.review.length ? "warm" : undefined },
    { key: "drafts", label: "Reply drafts", count: data.drafts.filter((d) => d.status === "pending_approval").length },
    {
      key: "failures",
      label: "Dead letters & alerts",
      count: data.deadLetters.filter((d) => d.status === "open").length,
      tone: data.deadLetters.some((d) => d.status === "open") ? "alert" : undefined,
    },
    { key: "runs", label: "Runs", count: data.runs.length },
    { key: "audit", label: "Audit log" },
  ];

  return (
    <main className="mx-auto max-w-7xl px-4 py-6">
      <header className="flex flex-wrap items-end justify-between gap-3 border-b border-line pb-4">
        <div>
          <p className="text-xs font-semibold uppercase tracking-widest text-accent">Sonnenfeld Energietechnik · demo</p>
          <h1 className="text-2xl font-bold">Lead Desk</h1>
          <p className="text-sm text-muted">
            Form, email and WhatsApp leads, validated and scored. Nothing is sent without a person; nothing fails silently.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {me ? (
            <span className="text-sm text-muted">
              Signed in as <strong className="text-ink">{me.user}</strong> ({me.role}) ·{" "}
              <button
                className="underline hover:text-ink"
                onClick={() => api.logout().finally(() => (window.location.href = "/login"))}
              >
                Sign out
              </button>
            </span>
          ) : null}
          {ov ? <Pill tone={ov.mode === "offline" ? "muted" : "warm"}>AI mode: {ov.mode}</Pill> : null}
          <Button kind="primary" disabled={busy || me?.role !== "admin"} onClick={() => act(api.loadDemo, "Demo inbox loaded through all three channels.")}>
            Load demo inbox
          </Button>
          <Button disabled={busy} onClick={() => act(api.pollMailbox, "Mailbox polled.")}>Poll mailbox</Button>
          <Button
            kind={ov?.hubspot_outage ? "danger" : "secondary"}
            disabled={busy || !ov || me?.role !== "admin"}
            onClick={() =>
              act(() => api.setOutage(!ov?.hubspot_outage), ov?.hubspot_outage ? "CRM outage ended." : "CRM outage simulated: HubSpot now answers 503.")
            }
          >
            {ov?.hubspot_outage ? "End CRM outage" : "Simulate CRM outage"}
          </Button>
        </div>
      </header>

      {error ? (
        <p role="alert" className="mt-3 rounded-md border border-alert/40 bg-alert-soft px-3 py-2 text-sm text-alert">
          {error}
        </p>
      ) : null}
      {notice ? (
        <p role="status" className="mt-3 rounded-md border border-ok/40 bg-ok-soft px-3 py-2 text-sm text-ok">
          {notice}
        </p>
      ) : null}

      <section aria-label="Overview" className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-4 lg:grid-cols-8">
        <Tile label="Messages" value={ov?.messages ?? 0} />
        <Tile label="Hot" value={ov?.tiers.hot ?? 0} hint="reply drafted once checks pass" />
        <Tile label="Warm / cold" value={`${ov?.tiers.warm ?? 0} / ${ov?.tiers.cold ?? 0}`} />
        <Tile label="In review" value={ov?.review_open ?? 0} hint="waiting for a person" />
        <Tile label="Dead letters" value={ov?.dead_letters_open ?? 0} tone={ov?.dead_letters_open ? "alert" : "ok"} hint="failed CRM writes" />
        <Tile label="Latency p50 / p95" value={<span className="text-lg">{ms(ov?.latency_ms.p50)} / {ms(ov?.latency_ms.p95)}</span>} hint="incl. recorded model time" />
        <Tile label="Cost per lead" value={<span className="text-lg">{usdCents(ov?.est_cost_usd.per_lead)}</span>} hint="estimate: tokens × list price" />
        <Tile label="Alerts" value={ov?.alerts ?? 0} tone={ov?.alerts ? "alert" : undefined} />
      </section>
      {ov && Object.keys(ov.extraction_sources).length ? (
        <p className="mt-2 text-xs text-muted">
          Extraction source:{" "}
          {Object.entries(ov.extraction_sources)
            .map(([k, v]) => `${sourceLabel(k === "model (recorded)" ? "model (recorded)" : k)} ${v}`)
            .join(" · ")}
          . Recorded = real model answers replayed offline; mock = deterministic stand-in for messages without a recording.
        </p>
      ) : null}

      <nav aria-label="Sections" className="mt-6 flex flex-wrap gap-1 border-b border-line">
        {tabs.map((t) => (
          <button
            key={t.key}
            type="button"
            onClick={() => setTab(t.key)}
            aria-current={tab === t.key ? "page" : undefined}
            className={`-mb-px rounded-t-md border px-3 py-2 text-sm font-semibold ${
              tab === t.key ? "border-line border-b-panel bg-panel" : "border-transparent text-muted hover:text-ink"
            }`}
          >
            {t.label}
            {t.count !== undefined ? (
              <span className="ml-2">
                <Pill tone={t.tone ?? "muted"}>{t.count}</Pill>
              </span>
            ) : null}
          </button>
        ))}
      </nav>

      <div className="rounded-b-lg border border-t-0 border-line bg-panel p-4">
        {tab === "leads" ? <LeadsTable leads={data.leads} onOpen={async (id) => setDetail(await api.lead(id))} /> : null}
        {tab === "review" ? <ReviewQueue items={data.review} busy={busy} act={act} /> : null}
        {tab === "drafts" ? <Drafts drafts={data.drafts} busy={busy} act={act} /> : null}
        {tab === "failures" ? <Failures deadLetters={data.deadLetters} alerts={data.alerts} busy={busy} act={act} /> : null}
        {tab === "runs" ? <Runs runs={data.runs} /> : null}
        {tab === "audit" ? <Audit events={data.audit} /> : null}
      </div>

      {detail ? <LeadDrawer detail={detail} onClose={() => setDetail(null)} /> : null}
    </main>
  );
}

type Act = <T>(fn: () => Promise<T>, done: string | ((result: T) => string)) => Promise<void>;

function LeadsTable({ leads, onOpen }: { leads: Lead[]; onOpen: (id: string) => void }) {
  if (!leads.length) return <Empty>No messages yet. Click “Load demo inbox” to send 40 synthetic messages through the form, mailbox and WhatsApp channels.</Empty>;
  const leadCount = leads.filter((l) => l.intent !== "spam").length;
  return (
    <div className="overflow-x-auto">
      <p className="mb-2 text-xs text-muted">
        {leadCount} leads, {leads.length - leadCount} spam · {share(leads.filter((l) => l.crm_status === "written").length, leads.length)} written to the CRM automatically or after review
      </p>
      <table className="w-full min-w-[760px] text-left text-sm">
        <thead className="text-xs uppercase tracking-wide text-muted">
          <tr>
            <th className="py-2 pr-3">Channel</th>
            <th className="py-2 pr-3">Lead</th>
            <th className="py-2 pr-3">Need</th>
            <th className="py-2 pr-3">Budget</th>
            <th className="py-2 pr-3">Timeline</th>
            <th className="py-2 pr-3">Tier</th>
            <th className="py-2 pr-3">Fit · owner</th>
            <th className="py-2 pr-3">CRM</th>
          </tr>
        </thead>
        <tbody>
          {leads.map((l) => (
            <tr key={l.id} className="border-t border-line align-top hover:bg-paper">
              <td className="py-2 pr-3 text-muted">{l.channel}</td>
              <td className="py-2 pr-3">
                <button type="button" className="text-left font-semibold underline-offset-2 hover:underline" onClick={() => onOpen(l.id)}>
                  {l.fields.name ?? (l.intent === "spam" ? "(spam)" : "(no name)")}
                </button>
                <div className="text-xs text-muted">{l.fields.company ?? l.fields.email ?? l.fields.phone ?? ""}</div>
              </td>
              <td className="py-2 pr-3">{needLabel(l.fields.need)}</td>
              <td className="tabular py-2 pr-3">{eur(l.fields.budget_eur)}</td>
              <td className="py-2 pr-3">{timelineLabel(l.fields.timeline)}</td>
              <td className="py-2 pr-3">{l.tier ? <Pill tone={tierTone(l.tier)}>{l.tier}</Pill> : <span className="text-muted">{l.intent}</span>}</td>
              <td className="py-2 pr-3">
                {l.fit_band ? <div>fit {l.fit_band} ({l.fit_score})</div> : <span className="text-muted">—</span>}
                {l.owner ? <div className="text-xs text-muted">{l.owner}</div> : null}
              </td>
              <td className="py-2 pr-3">
                <Pill tone={statusTone(l.crm_status)}>{statusLabel(l.crm_status)}</Pill>
                {l.contact_match ? <div className="mt-1 text-xs text-muted">matches {l.contact_match} ({l.match_method})</div> : null}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function ReviewQueue({ items, busy, act }: { items: ReviewItem[]; busy: boolean; act: Act }) {
  const [phone, setPhone] = useState<Record<string, string>>({});
  if (!items.length) return <Empty>The review queue is empty.</Empty>;
  return (
    <ul className="space-y-4">
      {items.map((r) => {
        const noContact = !r.fields.email && !r.fields.phone;
        return (
          <li key={r.id} className="rounded-lg border border-line bg-paper p-3">
            <div className="flex flex-wrap items-center gap-2">
              <strong>{r.fields.name ?? "(no name)"}</strong>
              <span className="text-xs text-muted">{r.channel} · {r.language}</span>
              {r.tier ? <Pill tone={tierTone(r.tier)}>{r.tier} if accepted</Pill> : null}
            </div>
            <ul className="mt-2 flex flex-wrap gap-1">
              {r.reasons.map((reason) => (
                <li key={reason}>
                  <Pill tone={reason.includes("injection") ? "alert" : "warm"}>{reason}</Pill>
                </li>
              ))}
            </ul>
            <pre className="mt-2 max-h-40 overflow-auto whitespace-pre-wrap rounded border border-line bg-panel p-2 text-xs">{r.text}</pre>
            <div className="mt-2 grid gap-1 text-xs text-muted sm:grid-cols-4">
              <span>Email: {r.fields.email ?? "—"}</span>
              <span>Phone: {r.fields.phone ?? "—"}</span>
              <span>Need: {needLabel(r.fields.need)}</span>
              <span>Budget: {eur(r.fields.budget_eur)} · {timelineLabel(r.fields.timeline)}</span>
            </div>
            <div className="mt-3 flex flex-wrap items-center gap-2">
              {noContact ? (
                <label className="text-xs">
                  Phone for the CRM{" "}
                  <input
                    className="ml-1 rounded border border-line bg-panel px-2 py-1"
                    placeholder="+49…"
                    value={phone[r.id] ?? ""}
                    onChange={(e) => setPhone({ ...phone, [r.id]: e.target.value })}
                  />
                </label>
              ) : null}
              <Button
                kind="primary"
                disabled={busy || (noContact && !(phone[r.id] ?? "").trim())}
                onClick={() => act(() => api.resolve(r.id, "accept", noContact ? { phone: phone[r.id].trim() } : undefined), (r) =>
                  typeof r.crm === "object"
                    ? r.crm.handed_off
                      ? "Accepted: handed back to n8n, which writes it to the CRM."
                      : "Accepted, but n8n could not be reached: see Dead letters & alerts."
                    : r.crm === "written"
                      ? "Accepted: written to the CRM."
                      : "Accepted, but the CRM write failed: see Dead letters & alerts.")}
              >
                Accept as lead
              </Button>
              <Button disabled={busy} onClick={() => act(() => api.resolve(r.id, "dismiss"), "Dismissed (not a lead, nothing written).")}>
                Not a lead
              </Button>
              <Button kind="danger" disabled={busy} onClick={() => act(() => api.resolve(r.id, "junk"), "Marked as junk.")}>
                Junk
              </Button>
            </div>
          </li>
        );
      })}
    </ul>
  );
}

function Drafts({ drafts, busy, act }: { drafts: Draft[]; busy: boolean; act: Act }) {
  if (!drafts.length) return <Empty>No drafts yet. Hot leads get a first-reply draft here.</Empty>;
  return (
    <ul className="space-y-4">
      {drafts.map((d) => (
        <li key={d.id} className="rounded-lg border border-line bg-paper p-3">
          <div className="flex flex-wrap items-center gap-2">
            <strong>{d.subject}</strong>
            <Pill tone={d.status === "approved" ? "ok" : d.status === "rejected" ? "alert" : "warm"}>{d.status.replaceAll("_", " ")}</Pill>
            <span className="text-xs text-muted">to {d.fields.name ?? "lead"} · {d.language} · {d.source.startsWith("model") ? "AI-generated (KI-generiert)" : `template: ${d.source}`}</span>
          </div>
          <pre className="mt-2 whitespace-pre-wrap rounded border border-line bg-panel p-2 text-sm">{d.body}</pre>
          {d.status === "pending_approval" && d.followup_preview?.length ? (
            <details className="mt-2 text-sm">
              <summary className="cursor-pointer text-muted">
                Approving also sends {d.followup_preview.length} follow-up{d.followup_preview.length === 1 ? "" : "s"} (they stop if the lead writes back)
              </summary>
              {d.followup_preview.map((f) => (
                <div key={f.step} className="mt-2">
                  <div className="text-xs text-muted">Follow-up {f.step} · due {f.due_at.slice(0, 10)} · {f.subject}</div>
                  <pre className="mt-1 whitespace-pre-wrap rounded border border-line bg-panel p-2">{f.body}</pre>
                </div>
              ))}
            </details>
          ) : null}
          {d.status === "pending_approval" ? (
            <div className="mt-2 flex gap-2">
              <Button kind="primary" disabled={busy} onClick={() => act(() => api.approveDraft(d.id), approvedNotice)}>
                Approve reply + follow-ups
              </Button>
              <Button kind="danger" disabled={busy} onClick={() => act(() => api.rejectDraft(d.id), "Draft rejected.")}>
                Reject
              </Button>
            </div>
          ) : d.status === "approved" ? (
            <div className="mt-2 flex items-center gap-2 text-xs text-muted">
              <span>Up to 3 follow-ups with the booking link; they stop by themselves when the lead writes back.</span>
              <Button kind="danger" disabled={busy} onClick={() => act(() => api.stopFollowups(d.lead_id), (r) => `Follow-ups stopped: ${r.stopped}.`)}>
                Stop follow-ups
              </Button>
            </div>
          ) : null}
        </li>
      ))}
    </ul>
  );
}

function Failures({ deadLetters, alerts, busy, act }: { deadLetters: DeadLetter[]; alerts: Alert[]; busy: boolean; act: Act }) {
  return (
    <div className="grid gap-6 lg:grid-cols-2">
      <section>
        <h2 className="mb-2 font-semibold">Dead letters</h2>
        {deadLetters.length ? (
          <ul className="space-y-2">
            {deadLetters.map((d) => (
              <li key={d.id} className="rounded-lg border border-line bg-paper p-3 text-sm">
                <div className="flex flex-wrap items-center gap-2">
                  <strong>{d.target}</strong>
                  <Pill tone={d.status === "open" ? "alert" : "ok"}>{d.status}</Pill>
                  <span className="text-xs text-muted">{d.attempts} attempts · lead {d.lead_id}</span>
                </div>
                <p className="mt-1 font-mono text-xs">{d.error}</p>
                {d.status === "open" ? (
                  <div className="mt-2">
                    <Button disabled={busy} onClick={() => act(() => api.replay(d.id), "Replay attempted (see status).")}>Replay</Button>
                  </div>
                ) : null}
              </li>
            ))}
          </ul>
        ) : (
          <Empty>No dead letters. Try “Simulate CRM outage”, then load or submit a lead.</Empty>
        )}
      </section>
      <section>
        <h2 className="mb-2 font-semibold">Alerts</h2>
        {alerts.length ? (
          <ul className="space-y-2">
            {alerts.map((a) => (
              <li key={a.id} className="rounded-lg border border-line bg-paper p-3 text-sm">
                <div className="flex flex-wrap items-center gap-2">
                  <Pill tone={a.level === "error" ? "alert" : "warm"}>{a.level}</Pill>
                  <strong>{a.kind.replaceAll("_", " ")}</strong>
                  <span className="text-xs text-muted">{a.created_at} · webhook: {a.delivered}</span>
                </div>
                <p className="mt-1 text-xs">{a.message}</p>
              </li>
            ))}
          </ul>
        ) : (
          <Empty>No alerts.</Empty>
        )}
      </section>
    </div>
  );
}

function Runs({ runs }: { runs: Run[] }) {
  if (!runs.length) return <Empty>No pipeline runs yet.</Empty>;
  return (
    <div className="overflow-x-auto">
      <p className="mb-2 text-xs text-muted">
        One run per message. Latency = pipeline time plus the model time measured when the answer was recorded. Cost is an
        estimate (tokens × list price).
      </p>
      <table className="w-full min-w-[760px] text-left text-sm">
        <thead className="text-xs uppercase tracking-wide text-muted">
          <tr>
            <th className="py-2 pr-3">Message</th>
            <th className="py-2 pr-3">Outcome</th>
            <th className="py-2 pr-3">Extraction</th>
            <th className="py-2 pr-3">Latency</th>
            <th className="py-2 pr-3">Stages</th>
            <th className="py-2 pr-3">Est. cost</th>
          </tr>
        </thead>
        <tbody>
          {runs.map((r) => (
            <tr key={r.id} className="border-t border-line align-top">
              <td className="py-2 pr-3 font-mono text-xs">{r.message_id}</td>
              <td className="py-2 pr-3"><Pill tone={statusTone(r.outcome)}>{statusLabel(r.outcome)}</Pill></td>
              <td className="py-2 pr-3">{sourceLabel(r.extraction_source)}</td>
              <td className="tabular py-2 pr-3">{ms(r.latency_ms)}</td>
              <td className="py-2 pr-3 text-xs text-muted">
                {Object.entries(r.stages).map(([k, v]) => `${k} ${ms(v)}`).join(" · ")}
              </td>
              <td className="tabular py-2 pr-3">{usdCents(r.est_cost_usd)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Audit({ events }: { events: AuditEvent[] }) {
  if (!events.length) return <Empty>No events yet.</Empty>;
  return (
    <div className="overflow-x-auto">
      <p className="mb-2 text-xs text-muted">Personal data in the audit log is pseudonymised (keyed hash).</p>
      <table className="w-full min-w-[640px] text-left text-xs">
        <tbody>
          {events.map((e) => (
            <tr key={e.seq} className="border-t border-line align-top">
              <td className="tabular py-1 pr-3 text-muted">{e.ts}</td>
              <td className="py-1 pr-3 font-semibold">{e.event.replaceAll("_", " ")}</td>
              <td className="py-1 pr-3 text-muted">{e.actor}</td>
              <td className="py-1 font-mono">{JSON.stringify(e.details)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function LeadDrawer({ detail, onClose }: { detail: LeadDetail; onClose: () => void }) {
  const { lead, message, run } = detail;
  return (
    <div role="dialog" aria-modal="true" aria-label="Lead detail" className="fixed inset-0 z-10 flex justify-end bg-ink/30" onClick={onClose}>
      <aside className="h-full w-full max-w-xl overflow-y-auto bg-panel p-5 shadow-xl" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-start justify-between gap-2">
          <div>
            <h2 className="text-lg font-bold">{lead.fields.name ?? "(no name)"}</h2>
            <p className="text-xs text-muted">{lead.id} · {message?.channel} · {message?.received_at}</p>
          </div>
          <Button onClick={onClose} label="Close">Close</Button>
        </div>
        <div className="mt-3 flex flex-wrap gap-2">
          {lead.tier ? <Pill tone={tierTone(lead.tier)}>{lead.tier}</Pill> : <Pill>{lead.intent}</Pill>}
          <Pill tone={statusTone(lead.crm_status)}>{statusLabel(lead.crm_status)}</Pill>
          {run ? <Pill>{sourceLabel(run.extraction_source)}</Pill> : null}
        </div>
        {lead.reasons?.length ? <p className="mt-2 text-sm">Why: {lead.reasons.join("; ")}</p> : null}
        {lead.fit_band ? (
          <p className="mt-1 text-sm">
            Fit {lead.fit_band} ({lead.fit_score}/100, does not change the tier): {(lead.fit_reasons ?? []).join("; ")}
            {lead.owner ? <> · Owner: {lead.owner} ({lead.territory})</> : null}
          </p>
        ) : null}
        {lead.issues?.length ? (
          <p className="mt-1 text-sm text-alert">Validation: {lead.issues.join("; ")}</p>
        ) : null}
        <dl className="mt-3 grid grid-cols-2 gap-x-4 gap-y-1 text-sm">
          {Object.entries(lead.fields).map(([k, v]) => (
            <div key={k} className="contents">
              <dt className="text-muted">{k}</dt>
              <dd>{v === null || v === "" ? "—" : String(v)}</dd>
            </div>
          ))}
        </dl>
        {run ? (
          <p className="mt-3 text-xs text-muted">
            Stages: {Object.entries(run.stages).map(([k, v]) => `${k} ${ms(v)}`).join(" · ")} · est. cost {usdCents(run.est_cost_usd)}
          </p>
        ) : null}
        <h3 className="mt-4 font-semibold">Original message</h3>
        <pre className="mt-1 whitespace-pre-wrap rounded border border-line bg-paper p-2 text-xs">{message?.purged ? "[deleted after the retention period]" : message?.text}</pre>
        <h3 className="mt-4 font-semibold">Audit trail</h3>
        <ul className="mt-1 space-y-1 text-xs">
          {detail.audit.map((e) => (
            <li key={e.seq}>
              <span className="text-muted">{e.ts}</span> <strong>{e.event.replaceAll("_", " ")}</strong>
            </li>
          ))}
        </ul>
      </aside>
    </div>
  );
}
