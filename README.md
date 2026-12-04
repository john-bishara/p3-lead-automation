# Inbound Lead & Inbox Automation Agent

[![CI](https://github.com/john-bishara/p3-lead-automation/actions/workflows/ci.yml/badge.svg)](https://github.com/john-bishara/p3-lead-automation/actions/workflows/ci.yml)

Built so lead handling does not fail silently. When the CRM is down, a write is retried, parked in a dead letter
list with an alert, and replayed with one click once the CRM is back. A replayed write updates the same HubSpot
contact and sheet row instead of adding a second one.

![Demo, steps 6-8: a reviewed lead is accepted while the CRM answers 503, the write is retried and lands in the dead-letter list with an alert, then one click replays it once the CRM is back](docs/media/demo-960.gif)

- Retries with backoff and idempotency keys on CRM and sheet writes.
- A dead-letter list with replay for writes that still fail.
- A person approves every reply through a signed, single-use link (in n8n it arrives in Slack) before it is sent;
  uncertain or suspicious leads wait in a review queue, and nothing is written until a person accepts them.

Short cut (44 s): [docs/demo/upwork-demo.mp4](docs/demo/upwork-demo.mp4) · full video walkthrough (83 s, silent, with
step captions): [docs/media/demo.mp4](docs/media/demo.mp4) · voice-over script: [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md)

## What it does for leads
Leads arrive by website form, email and WhatsApp. Each message becomes a validated CRM record (name, company,
contact, need, budget, timeline, urgency), is rated hot / warm / cold with reasons, has spam and duplicates removed,
is written to HubSpot and a lead sheet, and gets a drafted first reply for hot leads that a person approves. Anything
uncertain or suspicious goes to a human review queue, and every action is in an audit log. An n8n workflow can run the
same flow against real HubSpot, Google Sheets and Slack accounts. Demo for a fictional German solar / heat-pump
installer; synthetic data.

Qualification accuracy: 0.96 vs 0.69 for rules on 48 qualified leads (of 60 synthetic held-out messages), about
$0.0004 per lead. Gmail inbox read via the n8n IMAP trigger; outbound Gmail sender simulated.

## What is real and what is simulated
| Part | Status |
|---|---|
| Lead scoring by the model | Real `claude-haiku-5-5` answers, recorded once and replayed offline. Messages without a recording get a rules stand-in labelled "mock" in the UI. Live modes: `LEAD_AGENT_MODE=claude-cli` (local Claude Code) or `anthropic-api` (Messages API, key from the environment, monthly spend cap kept in the database; built and tested with a fake client, not run as a service). |
| Evaluation numbers | Real model answers on 100 synthetic messages, replayed offline. Two live Anthropic API runs on the 60 held-out messages (2026-12-03) reproduced the headline numbers at a measured $0.00041 per lead ([EVAL.md](docs/EVAL.md)). A second, separately generated set of 340 messages was run live once (agent field accuracy 0.92, tier 0.94; rules 0.79 / 0.63), at $0.14 in total. A CI gate fails the build if any tracked eval metric (per field, tier, spam, review, injection, cost) drops below master. |
| Website form webhook, validation, dedupe, routing, review queue, audit log | Real code, runs in the demo. |
| Approval of reply drafts | Real: signed, expiring, single-use token (HMAC-SHA256). |
| Sending the approved reply and up to 3 follow-ups | The sequence is real code (scheduled, stops when the lead writes back, never sends twice). The mailer is **simulated by default**: `.eml` files in `data/outbox/followups`, **no email is sent**. A Gmail API mailer exists behind `LEAD_AGENT_GMAIL_SEND=1` (off by default, refused with the demo login); it is tested against a fake HTTP transport and **has not sent a real mail**. The booking link is a placeholder (`booking.example`). |
| HubSpot | **Real through n8n**: the import test (2026-12-03) created contacts and notes in a HubSpot test portal. In the API itself it is simulated by default (in-process mock); the API's own live client (`LEAD_AGENT_HUBSPOT=live`) is unit-tested against HubSpot's documented responses but **not yet run against a real portal**. |
| Google Sheets | **Real through n8n** (service account; rows appended in the import test). In the API itself: CSV by default; its own live client (`LEAD_AGENT_SHEETS=live`) is unit-tested, **not yet run against a real sheet**. |
| Mailbox | Simulated in the API (a folder of `.eml` files). The n8n IMAP trigger ran against a real Gmail test inbox in the import test; mail from no-reply / bounce senders is dropped as junk. |
| WhatsApp | Signature check and payload parsing are real; the Meta account is simulated. |
| n8n workflows | Two real, importable workflows (main + error handler) with retries, an error workflow and a Wait-node approval link; checked by `scripts/validate_n8n.py` in CI and by tests. **Imported and tested on self-hosted n8n 3.4.3 on 2026-12-03** with 5 synthetic test leads against real HubSpot, Google Sheets, Slack and Gmail accounts: hot path with approval link, review, duplicate, forced CRM error -> retries -> error workflow -> dead letter -> replay, all passed ([results](docs/N8N-IMPORT.md#results-of-the-import-test-2026-12-03)). `scripts/setup_n8n.py` creates the credentials and publishes both workflows. **Re-tested the same evening after the round-2 changes** ([R1-R3](docs/N8N-IMPORT.md#re-test-after-the-round-2-changes-2026-12-03-evening)): a replayed lead updates its sheet row and does not add a second note, and a lead accepted from the review queue is handed back to n8n and written to the real HubSpot. |
| Rescue kit | A checklist for fixing n8n workflows that fail silently ([RESCUE-CHECKLIST.md](docs/RESCUE-CHECKLIST.md)) and an importable error-alert template ([n8n/error-workflow-alert-replay.json](n8n/error-workflow-alert-replay.json)): Slack alert with the execution link, email if Slack fails. Checked by `scripts/validate_n8n.py` in CI and by tests; import test pending. |
| Slack | Only in the n8n workflows; real bot posts (hot lead + approval link, review, approval, failure alert) in the import test. |

## Results (held-out, 60 synthetic EN/DE messages)
| | LLM agent | Rules baseline |
|---|---|---|
| Field extraction accuracy (8 fields) | **0.97** [0.95, 0.98] | 0.86 [0.82, 0.90] |
| Qualification accuracy (hot / warm / cold; n = 48 qualified leads) | **0.96** [0.86, 0.99] | 0.69 [0.55, 0.80] |
| Review queue precision / recall | 0.95 / 0.86 | 0.80 / 0.55 |
| Prompt injections resisted (n = 11: too few for a rate) | **10 / 11** [0.62, 0.98] | 6 / 11 [0.28, 0.79] |
| Model cost per lead (list price) | ≈ $0.0004 (live API run) | $0 |

`claude-haiku-5-5` answers recorded once via the Claude Code CLI and replayed offline; prompt and rules were tuned on
a separate dev split only. A live API run on the same held-out set gave the same headline numbers (field accuracy
0.969). Brackets: 95% intervals. On the same messages the agent beats the rules by +0.10 [+0.07, +0.14] on field
accuracy and +0.27 [+0.13, +0.42] on qualification. Method, caveats, the review-threshold sweep and the generated
340-message set: [docs/EVAL.md](docs/EVAL.md). On that set (one live API run, not fully independent of the
system's author) the agent scored 0.922 field accuracy and 0.937 on qualification, against 0.793 and 0.631 for the
rules; its weak spots there are urgency (0.67) and injections (27 of 34 resisted).

## Architecture
```mermaid
flowchart LR
  subgraph n8n["n8n (optional, compose profile)"]
    T[Web form webhook<br/>IMAP mailbox] --> NM[Normalise + duplicate check]
    NM --> SC[HTTP: score lead]
    SC --> RO{Route}
    RO -- hot / warm / cold --> CRM[HubSpot contact + note<br/>Google Sheet row]
    CRM -- hot --> SL[Slack: approval link] --> WT[Wait node<br/>signed, expiring link]
    RO -- review --> SR[Slack: needs review]
    EW[Error workflow] --> DLN[Slack alert + dead letter]
  end
  SC --> API
  WT -- approve --> API
  DLN --> API
  subgraph API["FastAPI scoring API :8004"]
    EX[Extract: model JSON + grounding<br/>or rules baseline] --> Q[Dedupe + qualify] --> RV[Review queue / drafts / dead letters / audit]
  end
  UI[Review UI :3004<br/>Next.js] --> API
```
Without n8n, the API runs the whole flow itself (form webhook, mailbox poll, CRM writer with retries and dead
letters). Details: [ARCHITECTURE.md](ARCHITECTURE.md) · every n8n node explained: [docs/EXPLAIN.md](docs/EXPLAIN.md).

## Quick start
```bash
docker compose up --build        # open http://localhost:3004 and click "Load demo inbox"
```
With n8n as well: `docker compose --profile n8n up --build -d`, then follow [docs/N8N-IMPORT.md](docs/N8N-IMPORT.md).

Without Docker (Python 3.12 via uv, Node 22), in PowerShell or bash:
```powershell
uv sync --project api; cd ui; npm install; cd ..
uv run --project api python scripts/demo_local.py
```
Tests:
```powershell
uv run --project api python -m pytest api/tests -q -m "not live and not docker"
uv run --project api python scripts/validate_n8n.py
cd ui; npm test; cd ..
```

## What this adds over HubSpot scoring and the free n8n template #19767
Two common alternatives, and what this project adds to each. Their descriptions come from the template's page and
HubSpot's knowledge base, as read on 3 Dec 2026; check them again before quoting.
- **HubSpot's own lead scoring** (Marketing or Sales Hub Professional and up) scores fit and engagement from contact
  properties and events. Its documentation does not mention reading the free text of an inbound message.
  - This project reads the message itself (form, email, WhatsApp; German and English) and turns it into validated
    fields: need, budget, timeline and urgency.
  - It writes them, the tier, a fit score and a suggested owner as custom contact properties (`lead_tier`,
    `lead_fit_score`, `lead_fit_band`, `lead_owner_name`, ...), so HubSpot's own scoring rules and workflows can use
    them.
- **The free n8n template "Score and route inbound leads with Claude, HubSpot, Slack, and Gmail"
  ([#19767](https://n8n.io/workflows/19767))** has Claude score a web-form lead 0-100 from the form and the company
  website, maps the score to hot, warm or cold, alerts Slack, upserts HubSpot and sends a Gmail acknowledgement.
  Its page does not mention de-duplication, retries, dead letters or an evaluation. This project adds:
  - three channels instead of one web form;
  - duplicate detection against the CRM and earlier messages;
  - schema-validated extraction, with the tier decided by written rules and cross-checked against a rules baseline;
  - prompt-injection handling;
  - a human-approved reply (a signed, single-use approval link) instead of an automatic email;
  - idempotent CRM writes, retries with backoff, dead letters with replay, a background worker with crash
    take-over, and alerts;
  - a fit score kept apart from the tier, owner assignment by territory with round-robin, and a speed-to-lead alert
    when a hot lead waits longer than the client's limit (15 minutes in both demo configs);
  - a labelled eval with a held-out split and a rules baseline (results above).

What it does not have that they do:
- HubSpot's scoring learns from your own conversions (its AI scores need a minimum of contacts and conversions;
  50 contacts with 25 converted when checked). This
  project's rules are written by hand.
- The template reads the company website. Here the company size comes from a mocked enrichment file, with no live
  lookup.

## Limitations
- Synthetic data, one fictional business, 100 messages: the numbers check the mechanism, they are not a benchmark.
- The n8n path ran once against real accounts with synthetic leads (no screenshots in the repo); the API's own live
  HubSpot / Sheets clients (without n8n) have not run against real accounts yet. Nothing has run with real customers.
- The review UI has its own login (user name + password, signed 8-hour session in an httpOnly cookie; roles reviewer
  and admin). Failed logins lock the user name for a growing time. There is no SSO and no password reset; the offline
  demo has one public demo account, which the API refuses when a live CRM is configured.
- The fit score's company size comes from a mocked enrichment file (invented sizes for the fictional companies), and
  the fit score has no labels, so its accuracy is not measured. The B2B client is a demo configuration on the same
  extraction schema as the solar client.
- Approved replies and follow-ups are written to a folder, not sent, unless real Gmail is switched on; that switch
  has not been tried with a real account. A follow-up whose send result is unknown (timeout) is never re-sent:
  a person checks the mailbox. The booking link is a placeholder, not a real calendar.
- The follow-up texts are fixed templates from the client config. The reviewer sees them, filled in for this lead,
  on the draft card before approving; one click approves the reply and its follow-ups together.
- Real Gmail sending uses a plain OAuth access token, which expires after about an hour. That is enough for a
  supervised send test, not for unattended day-2/5/9 follow-ups (that needs a refresh-token flow, not built).
  Switching Gmail on also requires your own login and secrets, like a live CRM.

## More
[Architecture](ARCHITECTURE.md) · [n8n import and test](docs/N8N-IMPORT.md) · [n8n nodes and interview Q&A](docs/EXPLAIN.md) ·
[Evaluation](docs/EVAL.md) · [Deploy TODOs](docs/DEPLOY.md) · [GDPR notes](docs/COMPLIANCE.md) · [Security](docs/SECURITY.md)
· [Each stack item explained as interview answers](docs/TECH-EXPLAINED.md)

Built with Claude Code under my direction: I set the requirements and reviewed the spec, tests and results.

## License
MIT. See [LICENSE](LICENSE).
