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
  RT -- injection, no contact, other language,<br/>not a sale, invalid model output,<br/>ambiguous match --> HR[Human review queue]
  RT -- clean --> CRM[CRM writer<br/>retry + backoff, idempotency ledger]
  CRM --> HS[HubSpot adapter<br/>mock or live private-app token]
  CRM --> SH[Sheet adapter<br/>CSV or live Google Sheets]
  CRM -- gave up --> DL[Dead letter + alert<br/>replay button]
  CRM -- hot --> DR[Reply draft<br/>never sent]
  DR -- signed, expiring, single-use token --> OB[(outbox/*.eml)]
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
    llm.py                   ClaudeCodeCLILLM (`claude -p --output-format json`, no tools) | RecordedLLM (replay) |
                             AnthropicAPILLM (live evaluation only, hard cost cap); request log stores prompt hashes
    cost.py                  ESTIMATED cost = tokens x list price
    dedupe.py, scoring.py    contact matching; hot / warm / cold with reasons
    crm/                     base.py (CrmWriter: retries, idempotency ledger, dead letters, replay),
                             hubspot.py (CRM v3 contacts client: mock with failure injection, or live token;
                             401/403 permanent, 429/5xx/timeouts retried), sheets_csv.py (idempotent CSV sheet),
                             sheets_google.py (Sheets v4 append with a service account, idempotent by lead id)
    reliability.py           backoff with full jitter, Retry-After, error classes, pseudonymiser, alerts
    drafts.py                hot-lead reply drafts from validated fields only, output guard, signed approval tokens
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
integrations/n8n/            main workflow + error workflow (see "n8n" below and docs/EXPLAIN.md)
docs/archive/                the first, never-imported n8n export (history only, not validated)
scripts/                     record_claude_cli.py (resumable recorder), demo_local.py (no-Docker launcher),
                             validate_n8n.py (workflow checks, runs in CI), live_eval_api.py (paid run, needs approval)
```

## AI modes (`LEAD_AGENT_MODE`)
| Mode | What answers | Used by |
|---|---|---|
| `offline` (default) | Recorded real-model answers, matched by message key AND prompt hash. Messages without a recording get a deterministic stand-in labelled "mock" (demo only; the evaluation is strict and counts a missing recording as a failure). | tests, CI, Docker, demo |
| `claude-cli` | One `claude -p --output-format json --tools "" --strict-mcp-config --no-session-persistence` call per request on the developer's own Claude Code subscription, in an empty temp directory. | local runs, recording |

The app itself has no API-key mode. `AnthropicAPILLM` (official `anthropic` SDK, not a project dependency) exists
only for the one cost-measured evaluation run in `scripts/live_eval_api.py`, which refuses to start without an
explicit approval flag and a dollar cap. A client deployment would use a provider client behind the same
`LLMClient.complete()` interface.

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
  payload hash in a ledger; on the API's own write path a retried or replayed write is never applied twice (the n8n path relies on HubSpot's upsert by email, looks for an existing note before adding one, and adds or updates the sheet row by lead id). With custom properties enabled, HubSpot upserts search by our own
  lead id first, so a create whose response was lost is not duplicated.
- **Outbox and worker.** A channel message is stored together with its job in one transaction, so a stored
  message always has a job. Inline mode (default) runs the job in the request; `LEAD_AGENT_WORKER=background`
  answers "queued" at once and worker threads run the model call and the CRM writes. A job holds a 15-minute lease;
  if its worker dies, another worker takes it over. After 3 interrupted attempts, or if the lead was already stored, the job
  becomes a dead letter with an alert. `POST /api/score` (n8n) always runs inline, because n8n waits for the result.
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
tool, `approve_draft(draft_id, approval_token)`: the token is signed (HMAC-SHA256), single-use, expiring and bound
to the draft's content. It is minted only by `POST /api/drafts/{id}/approval-token`, which needs a signed-in person (the
UI's session) or n8n's service key. The MCP server has no tool that mints
tokens and does not know the key, so an MCP client cannot approve on its own.

## n8n
Two workflows in `integrations/n8n/`, written for self-hosted n8n 3.4.3 (compose profile `n8n`):
- **Main** (`lead_automation.workflow.json`): web-form webhook and IMAP mailbox trigger -> normalise into one shape
  (the email is rebuilt as RFC 822 for the API) -> duplicate check -> `POST /api/score` (the API extracts, validates,
  dedupes and qualifies, but does not write the CRM) -> route: **hot / warm or cold** go to HubSpot (create or update
  contact, plus a note through the CRM v3 notes API) and a Google Sheet row; **review** posts to Slack. Hot leads with
  a draft get an API approval token, and Slack shows a link to the Wait node's resume URL (signed by n8n) carrying
  that token. The click resumes the workflow, which calls `POST /api/drafts/{id}/approve`; without a click the Wait
  node times out after 24 h and the reply stays a draft.
- **Error handler** (`lead_automation_errors.workflow.json`): an Error Trigger fetches the failed execution, finds the
  lead and its original input, writes a dead letter through `POST /api/dead-letters/n8n` and posts the node, the
  error and the lead id to Slack. Replaying that dead letter in the review UI re-sends the input to the n8n webhook.
- Every node that calls out has node-level retries (3 tries, 2 s apart). n8n's own
  credentials hold all keys; the files only reference credentials by name. `scripts/validate_n8n.py` enforces this in
  CI. WhatsApp stays on the API because its signature has to be checked on the raw body.
- Status: validated in CI, then imported into n8n 3.4.3 and tested on 2026-12-03 against real HubSpot, Google
  Sheets, Slack and Gmail test accounts (5 of 5 tests passed); see `docs/N8N-IMPORT.md`.

## Going live (not done here; needs accounts)
- HubSpot: a private-app token with `crm.objects.contacts.read/write`, then `LEAD_AGENT_HUBSPOT=live` and
  `LEAD_AGENT_HUBSPOT_TOKEN`. Our custom contact properties are off by default (`LEAD_AGENT_HUBSPOT_CUSTOM_PROPERTIES`).
- Google Sheets: a service account with the sheet shared to it, then `LEAD_AGENT_SHEETS=live`, `LEAD_AGENT_SHEETS_ID`
  and `LEAD_AGENT_GOOGLE_SA_FILE`.
- Hosting and the remaining steps: `docs/DEPLOY.md`.
- WhatsApp: a Meta app, a WhatsApp Business number, the app secret and verify token, and a public HTTPS URL.
- Email: an IMAP client implementing `fetch_unseen()`.
- Model: a provider client (with a DPA) behind `LLMClient`; the `claude-cli` mode is for local testing only.

## Limitations
- Synthetic data, one fictional business, 100 messages; numbers are a mechanism check, not a market benchmark.
- CRM and sheet are simulated by default; the live clients are unit-tested but have not run against real accounts.
  Mailbox and WhatsApp are simulated. Real APIs have quirks (rate limits per portal, property validation, media
  messages) that are not exercised.
- Single-process SQLite; people sign in with the API's own login (two roles), not SSO.
- The rules baseline was built and tuned on the same dev split as the prompt; both are compared on held-out only.
