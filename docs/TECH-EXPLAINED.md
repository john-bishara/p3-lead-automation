# The stack, explained as interview answers

Built with Claude Code under my direction; I own the specs, tests, evaluations and handover.

This is the short version for interviews. For every n8n node and ten longer questions, see
[EXPLAIN.md](EXPLAIN.md). For the design, see [ARCHITECTURE.md](../ARCHITECTURE.md).

## The flow in one paragraph
A lead arrives by web form or email (WhatsApp too, in the API). n8n turns it into one shape, drops repeats, and
asks the FastAPI service to score it. The service pulls out the fields, checks them against a strict schema, and
rates the lead hot, warm or cold, or sends it to a review queue. It drafts a reply for hot leads. It does not write
the CRM on the n8n path. n8n then writes the clean lead to HubSpot and a Google Sheet. For a hot lead, it posts the
draft to Slack with an approval link. Leads that need review only get a Slack message, and nothing is written until
a person accepts them. If a step still fails after its retries, an error workflow saves a dead letter and posts an
alert. A person can replay it with one click.

## 1. n8n workflow JSON
**What it does here.** Two importable workflows: the main flow
([lead_automation.workflow.json](../integrations/n8n/lead_automation.workflow.json)) and an error handler
([lead_automation_errors.workflow.json](../integrations/n8n/lead_automation_errors.workflow.json)). The main one has
a web form webhook and an IMAP mailbox trigger, the scoring call, HubSpot, Sheets, Slack and a Wait node for the
approval link. A validator ([validate_n8n.py](../scripts/validate_n8n.py)) checks both files in CI.

**Why this choice.** n8n holds the connections to other apps, which a client can see, change and re-authenticate
without a developer. The logic that needs tests and an evaluation stays in the API.

**How I'd say it in an interview.** "n8n is the glue: triggers, CRM, sheet and Slack. The workflows are JSON files
in the repo, so they are reviewed and checked in CI like code: every node that calls out must have retries, an
error workflow must be set, and no secrets may appear in the file. They were imported into self-hosted n8n and run
against real HubSpot, Sheets, Slack and Gmail test accounts with synthetic leads."

## 2. The FastAPI service
**What it does here.** A Python web service on port 8004 ([app.py](../api/src/lead_agent/app.py)). n8n calls
`POST /api/score`. The review UI uses it for the review queue, drafts, approval tokens and the dead-letter list.
Without n8n it can run the whole flow itself, including its own CRM writer
([pipeline.py](../api/src/lead_agent/pipeline.py)).

**Why this choice.** Extraction, validation, scoring and the approval tokens need unit tests and an eval. That is
easier in plain Python than inside n8n Code nodes.

**How I'd say it in an interview.** "The API is the brain and n8n is the hands. The API scores and decides, n8n
writes to the outside systems. On the n8n path the API does not write the CRM, so there is one writer per system
and a lead is not written twice."

## 3. pydantic
**What it does here.** It defines the lead's fields and what the model must return
([models.py](../api/src/lead_agent/models.py)). Both use `extra="forbid"` and strict types, with fixed choices for
need, timeline, urgency, intent and language. The tier is not in the model's schema; code rules decide it. A model answer that does not fit fails validation, and the lead goes to the review queue
([extract_llm.py](../api/src/lead_agent/extract_llm.py), [pipeline.py](../api/src/lead_agent/pipeline.py)). FastAPI also uses pydantic models for request bodies.

**Why this choice.** A model's output is untrusted text. A strict schema turns it into data I can rely on, or into
a clear failure.

**How I'd say it in an interview.** "I don't trust free text from a model. Its answer has to fit a strict schema:
no extra keys, fixed values for things like urgency, limits on lengths and the budget. If it doesn't fit, the
answer is thrown away and the lead goes to a person for review, instead of bad data reaching the CRM."

## 4. httpx
**What it does here.** The HTTP client for the HubSpot and Google Sheets adapters
([hubspot.py](../api/src/lead_agent/crm/hubspot.py), [sheets_google.py](../api/src/lead_agent/crm/sheets_google.py)),
alert webhooks, the hand-off back to n8n, and the Gmail mailer. Every client is built with a timeout. In the demo
and the tests, HubSpot is an in-process mock plugged in as an `httpx.MockTransport`, so no request leaves the
machine.

**Why this choice.** The mock transport lets the tests run the real adapter code against simulated 429s, 503s,
outages and a lost response, without a network.

**How I'd say it in an interview.** "All outbound calls go through httpx with a timeout. The nice part is the mock
transport: the HubSpot adapter in the tests is the same code as live, only the transport is swapped. So I can
simulate an outage or a lost response and check that the retry and dead-letter path really works."

## 5. MCP
**What it does here.** A small MCP server called "lead-desk" ([mcp_server.py](../api/src/lead_agent/mcp_server.py)),
run over stdio. It has six read-only tools (leads, review queue, dead letters, drafts, metrics), with emails and
phone numbers masked. It has one write tool, `approve_draft`, which only works with a single-use token that a
signed-in person or n8n had to request from the API. It is a side door for an assistant, not part of the lead flow.
The model itself runs with no MCP servers ([llm.py](../api/src/lead_agent/llm.py)). Tests
([test_mcp.py](../api/tests/test_mcp.py)) check the masking in-process, and start the server over stdio to check
the tool list and that approving without a valid token is refused.

**Why this choice.** It lets an AI assistant answer "what is in the review queue?" without raw personal data, and
without being able to approve a reply on its own.

**How I'd say it in an interview.** "MCP is an optional extra: an assistant can read the queue through it. Contact
details are masked, because the client may be an LLM. The only write tool needs a token the MCP server cannot
create, so an assistant cannot approve a reply by itself. A test starts the real server and checks that an
approval without a valid token is refused."

## 6. pytest
**What it does here.** The test suite in [api/tests](../api/tests/). It covers retries and dead letters
([test_reliability.py](../api/tests/test_reliability.py)), approval tokens
([test_approval_tokens.py](../api/tests/test_approval_tokens.py)), the n8n workflow wiring and its Code-node
JavaScript run in Node.js ([test_n8n_workflows.py](../api/tests/test_n8n_workflows.py)), and the docs' claims
against the repo ([test_repo_hygiene.py](../api/tests/test_repo_hygiene.py)). Tests that need the live model or
Docker are marked and skipped by default.

**Why this choice.** It is the standard Python test runner. Markers keep the default run offline and free.

**How I'd say it in an interview.** "I set the acceptance criteria in the spec, and each one gets a test. The
tests check failure paths, not only the happy path: an outage, a lost response, a reused or forged approval token.
The README's headline number is pinned to the eval report by a test, so it cannot quietly drift."

## 7. The CI eval gate
**What it does here.** On every push, CI ([ci.yml](../.github/workflows/ci.yml)) runs
[eval_gate.py](../scripts/eval_gate.py). It replays the recorded model answers offline and compares each tracked
metric with the reports on `origin/master`. It fails if any metric drops or goes missing, or if cost per lead rises
by more than 5%. CI makes no live model call. Method and caveats are in [EVAL.md](EVAL.md).

**Why this choice.** Comparing with master means a regression cannot hide by committing new reports in the same
change. Replaying recorded answers keeps CI free and repeatable.

**How I'd say it in an interview.** "A prompt or rule change can quietly make extraction worse, so CI treats the
eval like a test. It re-runs the eval from recorded answers and fails if any metric is worse than master. Qualification
accuracy on the held-out set: 0.96 vs 0.69 for rules on 48 qualified leads (of 60 synthetic held-out messages), at
about $0.0004 per lead."

## 8. HubSpot / Google Sheets / Slack, with human approval
**What it does here.** In n8n, a clean lead (hot, warm or cold) is written to HubSpot (contact and note, if it has an email) and
to the Google Sheet first. Only then, for a hot lead with a pending draft, n8n asks the API for a signed, single-use
approval token and posts the draft and the link to Slack. The reply is approved when a person clicks that link. A
lead routed to review only gets a Slack message, and nothing is written to HubSpot or the sheet until a person
accepts it in the review UI.

**Why this choice.** Writing a clean lead to the CRM is low risk and should not wait for a person. Sending words to
a customer is the risky step, so that is where a person approves.

**How I'd say it in an interview.** "To be exact about what is approved: clean leads go to HubSpot and the sheet
straight away. The reply is what a person approves, in Slack, through a signed link that works once. Uncertain or
suspicious leads, such as a possible prompt injection, wait in a review queue and are written nowhere until someone
accepts them. Approving writes the reply to an outbox; in the API, the mailer is simulated by default."

## 9. Gmail via the n8n IMAP trigger
**What it does here.** Gmail inbox read via the n8n IMAP trigger; outbound Gmail sender simulated. The `Mailbox
(IMAP)` node reads unread mail from a test Gmail inbox, and the "Normalise lead" node rebuilds it as an email for the
API. Mail from no-reply, bounce and similar senders is treated as junk. Outbound, the API writes approved replies as
`.eml` files to a folder. A Gmail API sender exists behind `LEAD_AGENT_GMAIL_SEND=1`, off by default, and it has not
sent a real mail ([followup.py](../api/src/lead_agent/followup.py)).

**Why this choice.** IMAP with an app password needs no Google Cloud OAuth setup. A Gmail OAuth trigger is
described in [N8N-IMPORT.md](N8N-IMPORT.md) as an option, but it was not tested.

**How I'd say it in an interview.** "Reading mail is real: the IMAP trigger ran against a Gmail test inbox. Sending
is simulated on purpose: approved replies land in an outbox folder. The live sender is built and tested against a
fake transport, but I have not switched it on with a real account."

## 10. Retries with backoff
**What it does here.** In the API, every CRM and sheet write goes through `call_with_retry`
([reliability.py](../api/src/lead_agent/reliability.py)): 4 attempts by default, exponential backoff with full
jitter, and it honours a `Retry-After` header. Timeouts, 429 and 5xx are retried; other 4xx errors are not. In n8n,
each node that calls out has its own node-level retry: 3 tries, 2 seconds apart.

**Why this choice.** Jitter spreads retries out, so many clients do not hit a recovering service at the same time.
Not retrying a 400 avoids hammering a call that can never work.

**How I'd say it in an interview.** "In the API, transient errors get retried; permanent ones go straight to a dead
letter. It uses exponential backoff with full jitter and respects Retry-After. n8n's own retry is simpler, a fixed wait
between tries, and when it runs out the error workflow takes over."

## 11. Idempotency keys
**What it does here.** In the API, each CRM and sheet write has a key made from the target, the lead id and a hash
of the record ([base.py](../api/src/lead_agent/crm/base.py)). A ledger skips a write whose key already succeeded.
The API's sheet adapters store the key in the first column and skip the write if the key is already there; a
changed record for the same lead gets a new key and so a second row (a known limit of the API path). Each inbound
message also has a key from its channel and message id, stored in a unique column, so the same message is stored
once ([pipeline.py](../api/src/lead_agent/pipeline.py)). HubSpot gets the key as a header, but the real protection
there is search-then-update: the adapter looks the contact up by lead id, email or phone before it creates one.
n8n has no keys of its own. It relies on its duplicate check, upsert by email, a note search, and the Sheets node's
"add or update" matched on `lead_id`. Follow-up mails are keyed per draft and step (a unique pair in the database),
and a send whose result is unknown is never retried automatically
([followup.py](../api/src/lead_agent/followup.py)).

**Why this choice.** A timeout does not tell you whether the write happened. With a key, a retry or a replay can
safely run again.

**How I'd say it in an interview.** "The worst case is a call that worked but whose answer got lost. Then a retry
would create a second contact. So every write is keyed, and HubSpot is searched before a create. A test simulates
exactly that lost response and checks there is still one contact. In n8n the same idea is done with upserts and a
note search."

## 12. Dead letter + replay
**What it does here.** When a write still fails after its retries, the API stores a dead letter with the payload and
raises an alert ([base.py](../api/src/lead_agent/crm/base.py)). In n8n, the error workflow saves the failed node,
the error and the original input as a dead letter through the API, and posts a Slack alert. The review UI has a
Replay button: an API write is retried with the same key, and an n8n dead letter is sent back to the form webhook as
a replay ([app.py](../api/src/lead_agent/app.py)).

**Why this choice.** Silent failure is the real problem with automations. A dead letter makes every failure visible,
and replay means nobody has to re-type a lead.

**How I'd say it in an interview.** "Nothing fails quietly. A write that gives up becomes a dead letter and an
alert. When the CRM is back, one click replays it. On the API path the writes are keyed; in n8n, upserts and a note search
do that job. In the n8n test, a forced HubSpot error produced the dead letter and the alert, and a replay then
wrote the lead. A second test replayed a lead that was already written: no second note, still one sheet row."

## Likely follow-up questions
**Why not just a Zap?** A simple trigger-to-CRM flow is fine for clean data. This project adds a validated schema,
an eval, a review queue, keyed writes, dead letters with replay, and a human-approved reply. Those are the parts that
stop silent failures and double writes.

**What happens when HubSpot is down?** n8n retries, then the error workflow saves a dead letter and alerts Slack;
Replay sends the lead through again once HubSpot is back. Longer answer: [EXPLAIN.md](EXPLAIN.md), question 2.

**How do you know the model is better than rules?** On the held-out set: 0.96 vs 0.69 for rules on 48 qualified
leads (of 60 synthetic held-out messages), about $0.0004 per lead. The data is synthetic, so it checks the
mechanism; it is not a benchmark.

**Can the AI send an email by itself?** No. A person approves the first reply, and its follow-up texts with it, through a
signed, single-use link. In the API the mailer is simulated by default.

**What stops a prompt injection reaching the CRM?** A detector flags it, the tier is decided by code rules
([scoring.py](../api/src/lead_agent/scoring.py)), and a flagged lead waits in review, written nowhere. Longer
answer: [EXPLAIN.md](EXPLAIN.md), question 9.

**What did you do, and what did Claude Code do?** I set the requirements and reviewed the spec, tests and eval
results. I created the real test accounts for the n8n import test. Claude Code wrote the code under that
direction.

**What would you change for production?** HTTPS, a model provider with a data-processing agreement, and a
persistent, backed-up database. The list is in [DEPLOY.md](DEPLOY.md); see also [EXPLAIN.md](EXPLAIN.md), question 10.
