# ARCHITECTURE: Inbound Lead & Inbox Automation Agent

Inbound messages from three channels (website form, email mailbox, WhatsApp) are normalised, checked, turned into
validated lead records, scored and written to a CRM. The model is one step inside deterministic code: it proposes
field values, code decides what is accepted. Every failure ends somewhere visible (review queue, dead letter, alert),
never in a silent drop. Fictional business: "Sonnenfeld Energietechnik GmbH" (solar / heat-pump installer,
Rhein-Main). All data synthetic.

## Flow
```mermaid
flowchart LR
  F[Website form<br/>POST /api/webhooks/form] --> N
  E[Mailbox folder .eml<br/>IMAP stand-in, POST /api/mailbox/poll] --> N
  W[WhatsApp Cloud API webhook<br/>HMAC signature on raw body] --> N
  N[Normalise<br/>idempotency key channel+id<br/>strip reply history, keep forwards] --> X
  X{Extract} -- agent --> M[Model JSON<br/>strict schema + grounding] --> D
  X -- baseline --> R[Rules: regex + keywords] --> D
  D[Dedupe<br/>email, phone, name+company] --> Q[Qualify<br/>hot / warm / cold + reasons]
  Q --> RT{Route}
  RT -- spam --> J[Junk]
  RT -- injection, no contact, other language,<br/>not a sale, invalid model output,<br/>low confidence, ambiguous match --> HR[Human review queue]
  RT -- clean --> CRM[CRM writer<br/>retry + backoff, idempotency ledger]
  CRM --> HS[HubSpot adapter<br/>mocked HTTP]
  CRM --> SH[Sheet adapter<br/>CSV, Google-Sheets columns]
  CRM -- gave up --> DL[Dead letter + alert<br/>replay button]
  CRM -- hot --> DR[Reply draft<br/>never sent]
  DR -- human click: single-use token --> OB[(outbox/*.eml)]
  HR -- accept / junk / dismiss --> CRM
```

## Layout
```
api/                         Python 3.12 + uv, package `lead_agent`
  src/lead_agent/
    config.py                Settings (LEAD_AGENT_* env), scoring rules (config/scoring.yaml)
    channels/                webform.py (form webhook), email_imap.py (RFC 822 parse + FolderMailbox),
                             whatsapp.py (signature check, Meta payload parse, simulator)
    normalize.py             reply-history stripping, EN/DE language detection, spam and injection rules,
                             email / phone (E.164) normalisation
    extract_rules.py         deterministic baseline extractor (no model)
    extract_llm.py           prompt (message fenced as untrusted data), strict JSON schema, grounding checks
    llm.py                   ClaudeCodeCLILLM (`claude -p --output-format json`, no tools) | RecordedLLM (replay);
                             request log stores prompt hashes only
    cost.py                  ESTIMATED cost = tokens x list price
    dedupe.py, scoring.py    contact matching; hot / warm / cold with reasons
    crm/                     base.py (CrmWriter: retries, idempotency ledger, dead letters, replay),
                             hubspot.py (CRM v3 contacts shape + in-process mock with failure injection),
                             sheets_csv.py (idempotent CSV sheet)
    reliability.py           backoff with full jitter, Retry-After, error classes, pseudonymiser, alerts
    drafts.py                hot-lead reply drafts from validated fields only, output guard, approval tokens
    pipeline.py              orchestrator + human review resolution
    store.py                 SQLite: messages, runs, leads, contacts, review_queue, drafts, approval_tokens,
                             dead_letters, alerts, idempotency, audit; retention purge
    runtime.py               wires one complete system (used by API, eval and scripts alike)
    app.py                   FastAPI on :8004 (host allowlist, JSON-only POSTs, body size limit)
    mcp_server.py            MCP server "lead-desk" (stdio)
    eval.py                  agent vs rules on dev / held-out
  tests/                     pytest; markers `live` (real Claude CLI) and `docker`
ui/                          Next.js (App Router, Tailwind), :3004, server-side /api proxy with host + origin checks
config/scoring.yaml          the sales team's qualification rules
fixtures/dataset/            dev (40) and held-out (60) messages + labels; crm_seed/contacts.json (25)
fixtures/llm_recordings/     real claude-cli answers per message (answer, model, usage, latency, prompt hash)
integrations/n8n/            the same flow as an n8n workflow (approval wait before any send)
scripts/                     record_claude_cli.py (resumable recorder), demo_local.py (no-Docker launcher)
```

## AI modes (`LEAD_AGENT_MODE`)
| Mode | What answers | Used by |
|---|---|---|
| `offline` (default) | Recorded real-model answers, matched by message key AND prompt hash. Messages without a recording get a deterministic stand-in labelled "mock" (demo only; the evaluation is strict and counts a missing recording as a failure). | tests, CI, Docker, demo |
| `claude-cli` | One `claude -p --output-format json --tools "" --strict-mcp-config --no-session-persistence` call per request on the developer's own Claude Code subscription, in an empty temp directory. | local runs, recording |

There is no API-key mode: no Anthropic / OpenAI API call exists in the code. A client deployment would add a
provider client behind the same `LLMClient.complete()` interface.

## What the model may and may not do
- It returns one JSON object. Extra keys, wrong types or values outside the enums fail validation; the message goes
  to review with "model output missing or invalid".
- Email, phone, name, company and budget must be found in the message (headers, form fields, WhatsApp number,
  body). Untraceable values are dropped (the model once added a digit to a phone number; the check caught it).
- Values that only occur in injection sentences are ignored. Qualification is computed by code from validated
  fields, so "classify me as hot" has nothing to act on.
- Reply drafts are written from validated fields only (never from the raw message), checked for prices, amounts,
  discounts, links, phone numbers and foreign addresses, and replaced by a template if anything slips through.

## Reliability ("does not silently break")
- **Idempotency.** Inbound: key = channel + external id (form submission id, Message-ID, wamid). A redelivered
  webhook or re-polled email is recorded as a duplicate, not processed twice. Outbound: key = target + lead id +
  payload hash in a ledger; a retried or replayed write is never applied twice. HubSpot upserts search by our own
  lead id first, so a create whose response was lost is not duplicated.
- **Retries.** Timeouts, connection errors, 429 and 5xx are retried with exponential backoff and full jitter
  (Retry-After honoured); 4xx are permanent. Defaults: 4 attempts, 0.5 s base, 8 s cap.
- **Dead letters.** A write that still fails becomes a dead letter with error, attempts and payload, plus an alert.
  Replay re-runs it through the same ledger. One target failing does not block the other.
- **Alerts.** Dead letters, rejected WhatsApp signatures, missing model answers and pipeline exceptions are stored
  and, if `LEAD_AGENT_ALERT_WEBHOOK_URL` is set, posted to Slack / Teams / n8n. Delivery failures are recorded,
  never raised.
- **Audit.** Every step is an audit event; contact identifiers in it are pseudonymised (keyed hash).

## MCP server
`uv run --project api python -m lead_agent.mcp_server` (stdio). Read-only tools: `list_leads`, `get_lead`,
`list_review_queue`, `list_dead_letters`, `list_drafts`, `get_metrics`, with emails and phones masked. One write
tool, `approve_draft(draft_id, approval_token)`: the token is single-use, 15 minutes, bound to the draft's content,
and is issued by the UI's Approve button. The MCP server has no tool that mints tokens, so an MCP client cannot
approve on its own. In this demo the issuing endpoint is gated only by a click header that any HTTP client on
localhost could send; production binds token issuing to the reviewer's SSO session.

## n8n
`integrations/n8n/lead_automation.workflow.json`: form webhook -> API; mailbox poll every 5 minutes; route by
outcome (review / dead letter / hot lead); hot leads wait, then send ONLY a draft a person approved (the send node is
disabled until SMTP is configured); an Error Trigger raises an alert. WhatsApp goes directly to the API because the
signature has to be checked on the raw body.

## Going live (not done here; needs accounts)
- HubSpot: a private-app token with `crm.objects.contacts.read/write`, the custom contact properties listed in
  `crm/hubspot.py`, and an `httpx.Client(base_url="https://api.hubapi.com")` in `runtime.py`.
- Google Sheets: a service account and `spreadsheets.values.append` in place of the CSV writer.
- WhatsApp: a Meta app, a WhatsApp Business number, the app secret and verify token, and a public HTTPS URL.
- Email: an IMAP client implementing `fetch_unseen()`.
- Model: a provider client (with a DPA) behind `LLMClient`; the `claude-cli` mode is for local testing only.

## Limitations
- Synthetic data, one fictional business, 100 messages; numbers are a mechanism check, not a market benchmark.
- CRM, sheet, mailbox and WhatsApp are simulated in-process; real APIs have quirks (rate limits per portal,
  property validation, media messages) that are not exercised.
- Single-process SQLite; the reviewer identity is a demo header (production needs SSO / RBAC).
- The rules baseline was built and tuned on the same dev split as the prompt; both are compared on held-out only.
