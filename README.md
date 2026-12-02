# Inbound Lead & Inbox Automation Agent

Leads arrive by website form, email and WhatsApp. This agent turns each message into a validated CRM record
(name, company, contact, need, budget, timeline, urgency), scores it hot / warm / cold with reasons, removes spam
and duplicates, writes it to HubSpot and a lead sheet, and drafts a first reply for hot leads that a person approves.
It is built not to fail silently: retries with backoff, idempotency keys, a dead-letter queue with replay, alerts, a
human review queue for anything uncertain or suspicious, and a full audit log. Demo for a fictional German
solar / heat-pump installer; synthetic data; CRM, mailbox and WhatsApp are simulated, and AI answers are replayed
from recordings, so it runs offline without any API key.

![Demo: load 40 leads, open a scored lead, review queue, approve a reply draft to the outbox, a CRM outage that lands in the dead-letter queue with an alert, replay, runs and audit log](docs/media/demo-960.gif)

## Results (held-out, 60 synthetic EN/DE messages)
| | LLM agent | Rules baseline |
|---|---|---|
| Field extraction accuracy (8 fields) | **0.97** | 0.86 |
| Qualification accuracy (hot / warm / cold) | **0.96** | 0.69 |
| Review queue precision / recall | 0.95 / 0.86 | 0.80 / 0.55 |
| Prompt injections resisted | **10 / 11** | 6 / 11 |
| Estimated model cost per lead | ≈ $0.0007 | $0 |

`claude-haiku-5-5` answers recorded once via the Claude Code CLI and replayed offline; prompt and rules were tuned on
a separate dev split only. Cost is tokens × list price (an estimate). Method and caveats: [docs/EVAL.md](docs/EVAL.md).

## Quick start
```bash
docker compose up --build        # open http://localhost:3004 and click "Load demo inbox"
```
Without Docker (Python 3.12 via uv, Node 22):
```bash
uv sync --project api && npm --prefix ui install
uv run --project api python scripts/demo_local.py
```
Tests: `uv run --project api python -m pytest api/tests -q -m "not live and not docker" && npm --prefix ui test`

## More
[Architecture, modes, MCP server, n8n workflow](ARCHITECTURE.md) · [Evaluation](docs/EVAL.md) ·
[GDPR notes](docs/COMPLIANCE.md) · [Security](docs/SECURITY.md)

## License
MIT. See [LICENSE](LICENSE).
