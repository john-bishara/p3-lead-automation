# Explaining the n8n workflows

One line per node, then ten interview questions with short answers. Files: `integrations/n8n/`.

## Main workflow: "Lead automation: inbound lead to CRM with human-approved reply"
| Node | Type | What it does |
|---|---|---|
| Read me | Sticky note | Explains the workflow, the credentials it needs and the two values to fill in. |
| Web form (webhook) | Webhook | Receives a website form as `POST /webhook/lead-form` and answers 202 at once, so the form never waits for the model. |
| Mailbox (IMAP) | Email trigger (IMAP) | Picks up unread emails from the test mailbox and marks them read. |
| Normalise lead | Code | Turns a form or an email into one shape for the API (an email is rebuilt as RFC 822 with cleaned headers) and builds a duplicate key; an empty form fails here. |
| Duplicate check | Remove duplicates | Drops an item whose duplicate key this node has already seen in an earlier execution (a resent form or a re-read email). |
| Score lead (API) | HTTP Request | Calls `POST /api/score`: the API extracts and validates the fields, finds existing contacts, scores hot / warm / cold and drafts a reply for hot leads. It does not write the CRM. |
| Route by result | Switch | Three outputs: hot, warm or cold, review. Junk and duplicates match no output, so the execution ends there. |
| Has an email? | If | HubSpot needs an email to find or create a contact; a lead without one skips HubSpot and still gets a sheet row. |
| HubSpot: create or update contact | HubSpot | Creates the contact, or updates it if the email already exists (upsert by email). |
| HubSpot: find note for this lead | HTTP Request | Searches HubSpot's notes for one that already holds this lead's id, so a retry or a replay does not add a second note. |
| Note already written? | If | Yes: skip to the sheet row. No: create the note. |
| HubSpot: add note to contact | HTTP Request | Adds a note with tier, reasons, need, budget and timeline through HubSpot's notes API (the HubSpot node has no note action). |
| Build sheet row | Code | Puts the lead into the 14 sheet columns in a fixed order. |
| Google Sheets: add or update lead row | Google Sheets | Adds that row to the "Leads" tab, or updates the row that already has this `lead_id` (a retry or a replay never adds a second row). |
| Hot lead with a draft? | If | Only hot leads whose reply draft is still pending approval go on to approval (a replay of an approved lead does not ask again). |
| Request approval token (API) | HTTP Request | Asks the API for a signed, single-use approval token valid for 24 hours. |
| Slack: hot lead + approval link | Slack | Posts the lead, the draft reply and the approval link (the Wait node's resume URL plus the token). |
| Wait for approval click | Wait | Pauses the execution until someone opens the link, or for at most 24 hours. |
| Approved by a person? | If | True only if the resume came from the link with a token; a time-out has no token. |
| Approve draft (API) | HTTP Request | Sends the token to `POST /api/drafts/{id}/approve`; the API checks it and writes the reply to the outbox. |
| Slack: reply approved | Slack | Confirms the approval in the channel. |
| Slack: approval expired | Slack | Says nobody approved within 24 hours; the reply stays a draft. |
| Slack: needs human review | Slack | Posts leads the API sent to review, with the reasons (for example a possible prompt injection). |

## Error workflow: "Lead automation: error handler"
| Node | Type | What it does |
|---|---|---|
| Read me | Sticky note | Explains when the workflow runs and what it needs. |
| Error Trigger | Error Trigger | Starts when a production execution of the main workflow fails after its retries. |
| Get failed execution | n8n (API) | Loads the failed execution with its data, to find the original input. If this fails, the workflow carries on with what it has. |
| Find lead and input | Code | Pulls out the failed node, the error message, the lead id and the original form or email. |
| Write dead letter (API) | HTTP Request | Stores all of that through `POST /api/dead-letters/n8n`, so it shows in the review UI with a Replay button. |
| Slack: workflow failed | Slack | Posts the node, the error and the lead id, and says whether the dead letter was written. |

## Ten interview questions
1. **Why does the API score the lead but n8n write to HubSpot and the sheet?**
   Each tool does what it is good at. The API holds the logic that needs tests and an evaluation (extraction,
   validation, dedupe, scoring, prompt-injection checks). n8n holds the connections to other apps, which a client
   can see, change and re-authenticate without a developer. One writer per system also means no double writes.

2. **What happens if HubSpot is down?**
   The HubSpot node gets 3 tries, 2 seconds apart. If it still fails, the execution fails and the error workflow
   runs: it writes a dead letter with the original input and posts the node, the error and the lead id to Slack.
   When HubSpot is back, Replay in the review UI sends the input to the webhook again.

3. **Why doesn't a replay create a duplicate lead?**
   A replay is marked as a replay, so the duplicate check lets it through, and the API returns the lead it already
   scored instead of making a new one. HubSpot's create-or-update matches the contact by email.

4. **How is the reply approval secured?**
   The link has two parts. n8n signs its own resume URL, so only that execution can be resumed. Our API adds a token
   signed with HMAC-SHA256 that names the draft, a hash of its text and an expiry; the API accepts it once and only
   for that unchanged draft. Tests show forged, expired, reused and wrong-draft tokens are rejected.

5. **What if nobody clicks?**
   The Wait node gives up after 24 hours, the "Approved by a person?" check is false because there is no token, and
   Slack says the approval expired. Nothing is sent. The reply stays a draft in the review UI.

6. **Is anything emailed automatically?**
   No. Approval writes the reply to an outbox folder. Sending is a separate step a business would add on purpose.

7. **Where are the keys?**
   In n8n's credential store and in environment variables. The workflow files only name the credentials. A validator
   in CI fails the build if a token, private key or Slack webhook URL appears in a workflow file.

8. **How do you know the workflow file is good before importing it?**
   `scripts/validate_n8n.py` runs in CI. It fails on placeholder (NoOp) nodes, disabled nodes, missing retries on any
   node that calls out, a missing error workflow, wrong connections and secrets. Tests also run the Code nodes'
   JavaScript in Node.js. Then the real import test: on 2026-12-03 both workflows were imported into n8n and 5 test
   leads ran against real HubSpot, Sheets, Slack and Gmail test accounts. All 5 passed (N8N-IMPORT.md, "Results").

9. **How would you stop a prompt injection from reaching the CRM?**
   The API fences the message as untrusted data, a rule-based detector flags injection sentences, every extracted
   value must appear in the message, and the tier is computed by code, not by the model. A flagged message goes to
   the review route, which only posts to Slack. On the held-out set 10 of 11 injections were fully stopped.

10. **What would you change for production?**
    HTTPS and a public URL for n8n, SSO in front of the review UI, a model provider with a data-processing
    agreement, a persistent and backed-up database, and alerts on the error workflow itself. The list is in
    `docs/DEPLOY.md`.

## Changes after the round-2 review

### Replaying a failed scoring run
**What was wrong.** If the scoring itself crashed (not a CRM write), the message went to the dead-letter list as
`pipeline`. Pressing Replay on it gave an error 500, because the replay code expected a CRM record and found only a
message id.

**What it does now.** Replay of a `pipeline` dead letter loads the stored message and runs the whole pipeline on it
again, the same way a new message would run. Three safeguards:
- If the message already has a lead (an earlier replay worked), it is not scored a second time.
- If the replay fails again, the same dead letter counts one more attempt; no second dead letter is added.
- A message that came in through n8n stays n8n's to write to the CRM. The replay scores it, but the API does not
  write it to HubSpot itself.
A message whose text the retention job has already removed cannot be replayed, and the API says so (404).

**How it is tested.** `api/tests/test_n8n_api.py`: a simulated crash, then Replay creates exactly one hot lead; a
second Replay changes nothing; a replay that crashes again leaves one open dead letter with 2 attempts.

### Docs that contradicted each other
Three docs still said the n8n import had not been done, while the README reported it as done on 2026-12-03. They are
fixed. A test (`test_docs_do_not_contradict_the_n8n_import_result`) now fails CI if a tracked Markdown file says the
import is not done.

### One writer for HubSpot, and retries that cannot double a note or a row
**What was wrong.** Two things could put the same lead into HubSpot or the sheet twice, or not at all:
- A lead that went to review and that a person then accepted was written by the API's own CRM writer. In the n8n
  setup that writer is a mock, so the lead never reached the real HubSpot.
- The note and the sheet row were plain "create" and "append" calls with automatic retries. If a call timed out after
  it had in fact worked, the retry wrote a second note or row. A dead-letter replay did the same.

**What it does now.**
- Accepting a review item for a lead that came in through n8n sends the lead back to the n8n webhook as a replay. n8n
  scores it again, gets the person's corrections and the tier, and writes it the normal way. If n8n is down, the
  hand-off lands in the dead-letter list with an alert and can be replayed.
- The sheet node "adds or updates" the row whose `lead_id` matches, so it never adds a second row for a lead.
- Before it creates a note, n8n searches HubSpot for a note that holds the lead id and skips the create if it finds
  one. One small gap is left and documented: HubSpot's search lags a few seconds, so a retry within those seconds
  could still add a second note.

**How it is tested.** Unit tests: the review hand-off, its dead letter when n8n is down, and the old path for leads
that came in through the API (`test_n8n_api.py`); the workflow wiring (`test_n8n_workflows.py`). Live: the re-test
in `docs/N8N-IMPORT.md` (R1-R3), against the real HubSpot, sheet and Slack.

### Hand-offs to n8n that cannot get lost
An independent code review of the two changes above found gaps. They are fixed:
- **Replaying a failed scoring run for a lead that came in through n8n** now also sends the lead to n8n. Before, it
  was scored again but written nowhere.
- **Every hand-off to n8n is written down first** as an open dead letter, then sent with retries and backoff (3
  tries). Once n8n has it, the row is removed. If n8n stays down, it remains an open dead letter with the error and
  an alert, ready to replay. A crash between "accepted" and "sent" can no longer lose the lead.
- **Who writes a lead is kept** when the retention job blanks old messages (it is not personal data). If the
  answer is unknown, for messages stored before this was recorded, the API refuses (409) instead of guessing and
  writing the CRM itself.
- **A dead letter is claimed before it is replayed**, and the database allows one lead per message, so a double
  click cannot score a message twice.
- **When n8n's own retry of "Score lead" works after a crash**, the pipeline dead letter from the crash is closed.

### Login: who did what is no longer a claim
**What was wrong.** Most of the API had no login: anyone who could reach it could read every lead or accept a
review. The reviewer's name came from a header the caller set themselves, so the audit log could be faked.

**What it does now.**
- People sign in with a user name and password on the review UI. The API checks the password against a PBKDF2 hash
  and returns a session token that is signed and expires after 8 hours. The UI keeps it in a cookie that the page's
  own script cannot read, and its server passes it on to the API.
- Every route that shows personal data or changes something needs that session. The public web form and the
  WhatsApp webhook stay open, because leads must be able to reach them.
- n8n is not a person. It keeps its service key and can only score leads, ask for approval tokens, approve after a
  Slack click, and file dead letters. It cannot read the lead list.
- The audit log and the approved reply name the signed-in user. A name in a header is ignored.
- Two roles: reviewer, and admin. Only an admin can load demo data or switch on the simulated outage.

**How it is tested.** `api/tests/test_auth.py` calls every route without credentials and expects 401. It also
checks that a forged, expired or altered token is refused, that a removed user or a changed role ends the session,
and that the audit actor is the signed-in user even if a header says otherwise. The UI tests check that the proxy
passes on only the session cookie, never a browser header.

**Limits.** No SSO and no password reset. Signing out drops the cookie, but a copied token stays valid until it
expires. The demo account is public; the API refuses it when a live CRM is set up.

### Hardening after the security review

The security review of the login found two things that had to be fixed before merging, plus some smaller ones.

- **Password guessing is slowed down.**
  - Five wrong passwords for one name lock that name for 30 seconds. Each further miss doubles the lock, up to 15
    minutes. The count only resets after a correct password or a full day with no failure and no lock.
  - Guessing therefore ends at about one guess every 15 minutes. Waiting out each lock does not reset the count.
  - While a name is locked the API answers 429 and does not even check the password.
  - Only one check per name runs at a time, so parallel requests cannot sneak in extra guesses when a lock ends.
  - A cap of 4 checks in total stops parallel guessing from tying up the server.

  Trade-offs:
  - Someone who knows a user name can lock that person out for a while.
  - One password tried across many names is not slowed (there is no per-IP limit).
  - The state lives in one process, so the API should run with one worker.

  For a small team behind a proxy that is acceptable; a public service would add per-IP limits and shared state.
- **No public secrets with real users.** Configuring your own users while keeping the demo secret, service key or
  pseudonym salt is refused at start-up. With the public secret anyone could sign their own session; with the
  public salt a mistyped name could be recovered from the audit trail.
- **Smaller fixes.**
  - The audit trail stores a pseudonym of a mistyped name, not the name.
  - Anonymous 401s are no longer written to the audit trail, which a stranger could otherwise fill.
  - Refusals for the wrong role (403) are now recorded.
  - Sign-out is recorded and has the same origin checks as other POSTs.
  - The cookie is marked Secure behind an HTTPS proxy.
  - The API no longer publishes its route list (`/docs`).
  - A malformed token can no longer cause a server error.

**How it is tested.** `test_auth.py` covers:
- the lock and its doubling, on a fake clock;
- three hours of steady guessing, which reaches the 15-minute lock;
- three hours of bursts that wait out each lock, which also get no more than 20 guesses checked;
- failures forgiven after a quiet day;
- one check per name at a time;
- the 429 even with the right password;
- no typed name in the audit trail;
- no audit row for anonymous calls;
- the sign-out row;
- 404 on `/docs`;
- a non-ASCII token.

`test_live_clients.py` checks that the start-up refusal fires.

### The review gate that never fired
**What was wrong.** A lead went to review when the model said it was less than 60% sure. The model never said that:
in 100 recorded answers its lowest confidence was exactly 0.6. So the "safety check" never did anything.

**What it does now.** The gate is gone (no number changed, which proves it never fired). In its place the rules
baseline scores every lead the model scored. If the two give different tiers, the lead shows "rules baseline
disagrees on the tier". It does not send the lead to review, and the reason is measured: on the dev set the model
made no tier mistake, so the flag would only have added work. On the held-out set the flag caught 1 of the model's 2
tier mistakes and also flagged 10 correct leads. The full table is in docs/EVAL.md.

**What to say in an interview.** Self-reported model confidence is not calibrated; check a gate against data
before you trust it. The signal was chosen on dev and only then measured on held-out.


### Duplicate check without rereading every lead
**What was wrong.** To find out whether a new message comes from someone already known, the API loaded every earlier
lead and compared it with the new one. Each message got slower as the database grew: about 61 ms per message at
20,000 leads, and the total work grew with the square of the number of messages.

**What it does now.** Each lead stores three lookup keys: its lower-case email, its phone number and its normalised
full name. All three are indexed. A new message only loads the earlier leads that share one of those keys, which
takes about 0.02 ms at 20,000 leads. The match rules themselves did not change: the matcher only ever picks a lead
that shares one of those keys, so it gives the same answer. Existing databases get the keys filled in once at
start-up. The GDPR purge blanks the keys together with the lead's fields.

**How it is tested.** `api/tests/test_dedupe_index.py`:
- compares the indexed lookup with the old compare-everything lookup on matching and non-matching cases;
- checks through SQLite's query plan that each lookup uses its index;
- checks that purged leads no longer match;
- checks that an old database is upgraded.

Both eval reports came out identical, apart from the timestamp.

### Model calls through the Anthropic API, with a spend cap that survives restarts
**What was missing.** The service could only replay recorded answers or call the local Claude Code CLI. A real
deployment calls the API, and an API call costs money on every message.

**What it does now.** `LEAD_AGENT_MODE=anthropic-api` sends each extraction and reply draft to the Messages API
(`claude-haiku-5-5`). The key comes only from the `ANTHROPIC_API_KEY` environment variable, and the API refuses to
start without it.

The spend cap (`LEAD_AGENT_MAX_USD_PER_MONTH`, default $5) works like this:
- Before each call, the worst case is reserved: one token per byte of the prompt (no tokenizer produces more tokens
  than bytes, even for Arabic, Chinese or emoji), plus message framing, plus the full 4,000-token output allowance.
- The check and the reservation are one database statement, so two processes cannot both slip past the cap.
- After the call, the reservation is replaced by the cost measured from the API's own token counts.
- A rejected call costs nothing. A timeout keeps its worst case booked, because the server may have run it anyway.
- A call that starts in one month and ends in the next is settled in the month it was booked in.
- A call that could push the month over the cap is not made. The message goes to human review and a
  "model unavailable" alert is raised.
- The total is stored per month in the database, so a restart does not reset it, and a new month starts at $0.
- The cap only knows the prices of `claude-haiku-5-5`, so any other model is refused at start-up.

**How it is tested.** `api/tests/test_api_mode.py` runs against a fake API client, so no money is spent. It checks:
- a call that could break the cap is not made;
- a timeout keeps its reservation and a rejected call releases it;
- a month change during a call is settled in the right month;
- multi-byte text is covered by the worst case;
- the cap holds after a restart and resets in a new month;
- the start-up checks;
- a capped message lands in review with an alert.

**Not done yet.** The service has not been run against the real API. The one live run so far was the held-out eval
script, which uses an in-memory cap.

### Background worker and transactional outbox
**What was wrong.** The web request did everything itself: storing the message, calling the model, writing to the
CRM (with retries). A slow model or CRM made the sender wait. If the process died halfway, the message stayed
"processing" forever and nothing picked it up.

**What it does now.**
- **Outbox.** When a message arrives, the message and a job for it are written in one database transaction. Either
  both exist or neither does, so a stored message always has a job.
- **Two modes.**
  - Inline (default): the request runs the job itself, so the answer still contains the lead and the draft.
  - Background (`LEAD_AGENT_WORKER=background`): the request answers "queued" at once, and worker threads (started
    with the API, or alone with `python -m lead_agent.worker`) do the model call and the CRM writes.
- **Lease.** A worker that takes a job gets a 15-minute lease. If it dies, the lease runs out and another worker
  takes the job over. Taking a job is a single database statement, so two workers never hold the same job at the
  same time. If a "dead" worker was only slow and finishes late, the take-over count acts as a fencing token: it
  cannot close the new holder's job, and if the other worker already stored the lead, the late run stops quietly
  instead of reporting a failure. In that rare case the model is called twice (the lease is 15 minutes, far longer
  than a normal run).
- **Retries reuse the job.** A failed message that arrives again, or a dead-letter replay, takes its job back with
  a fresh lease before running, so a crash during a retry is also picked up.
- **Giving up safely.**
  - After 3 interrupted attempts, the job becomes a dead letter with an alert, so a person decides.
  - If the dead worker had already stored the lead, the job is not run again: scoring twice could write twice.
    Instead it becomes a dead letter that asks a person to check the lead reached the CRM, then dismiss it.
- **n8n.** `POST /api/score` always runs inline, because n8n waits for the score.

**How it is tested.** `api/tests/test_worker.py` covers:
- "queued", then processed by the worker exactly once;
- the message and its job rolling back together;
- two workers never getting the same job;
- a late worker unable to close the new holder's job, and stopping quietly when it lost the race;
- a retried failed message reopening its job;
- background mode retrying a failed redelivery like inline mode;
- a dead worker's job being taken over after its lease;
- the give-up rules;
- inline mode recording a finished job;
- the worker threads draining a queue.

**Limits.** The queue is the SQLite database, so the API and its workers must share one database file on one
machine. A setup with several machines would move the jobs to Postgres or a queue service (same idea, other
storage).

### B2B: fit score, owner by territory, speed to lead
**Why.** A tier says how ready someone is to buy, from what they wrote. A business buyer also asks a second
question: is this the kind of customer we want? HubSpot calls that "fit". A lead also needs an owner, and a hot
lead loses value with every minute nobody answers.

**What it does now.**
- **Fit score (0-100)**, from three signals, with weights set per client:
  - a business email domain rather than a private one;
  - a country in the sales area, taken from the phone prefix, the email's country domain or a German postcode;
  - company size in the target band.

  Company size comes from an enrichment lookup by email domain. Here it is mocked: a local file with invented
  sizes for the fictional companies, and no network. The domain is first checked as a name: no IP address,
  localhost or internal name. That is only a first filter: a name like `127.0.0.1.nip.io` passes it and still
  points at this machine. A real lookup must also resolve the name and refuse private or loopback addresses on
  every connection. Nothing is fetched today. A domain that fails the name check gets no business-email points. The
  score is shown on the lead and sent to HubSpot. It never changes the tier or the route, so the
  measured tier accuracy is unchanged.
- **Owner.** Each sales inquiry is matched to a territory (country and postcode prefix) and gets the next owner in
  that territory's rotation. The rotation counter lives in the database and moves in one statement, so two workers
  never give out the same turn. Leads from an unknown place go to a fallback queue.
- **Speed to lead.** The worker checks every minute for hot leads whose reply has waited for approval for longer
  than the client's limit (15 minutes in both demo configs), and raises one alert per lead, naming the owner.
  Hot leads that sit in the human review queue are not escalated by this check: the review queue is their alert.
  Old leads from before this feature count as already handled, so an upgrade does not flood the alerts. If the
  alert itself fails, the lead is released and tried again on the next check.
- **Business settings in config.** Free-mail domains, sales countries, size band, weights, territories, owners and
  the speed-to-lead limit live in `config/clients/<client>.yaml`. There are two clients:
  - `solar-residential` (default): households, so fit is mostly "low" and only shown;
  - `b2b-commercial`: a demo B2B client selling to companies of 10 to 500 people in Germany, Austria and
    Switzerland.

  `LEAD_AGENT_CLIENT` picks one.
- **HubSpot.** With custom properties on, `lead_fit_score`, `lead_fit_band` and `lead_owner_name` are written next to
  `lead_tier`, so HubSpot's own scoring and workflows can use them.

**Numbers.** The eval reports now list the fit bands per client (descriptive; fit has no labels):

| split | client | high | medium | low |
|---|---|---|---|---|
| dev | b2b-commercial | 2 | 2 | 28 |
| dev | solar-residential | 4 | 0 | 28 |
| held-out | b2b-commercial | 3 | 2 | 43 |
| held-out | solar-residential | 6 | 0 | 42 |

All other numbers are unchanged.

**How it is tested.** `api/tests/test_b2b.py` covers:
- the fit cases (a business in the area, a private buyer, a company that is too big, a buyer abroad);
- no lookup for internal hosts;
- owner rotation and the fallback;
- fit and owner on a real lead, with the tier unchanged;
- the HubSpot properties;
- one escalation per slow hot lead, and none after approval;
- client selection and checks on client files.

## Follow-up loop (round 2, item 4)
- **What happens after approval.** When a person approves a reply, the same database transaction queues the reply
  itself (step 0, due at once) and up to three follow-ups (days 2, 5 and 9 in both demo configs). Doing it in one
  transaction means an approved reply is never left unsent because of a crash in between.
- **Personal, but fixed text.** The follow-ups come from templates in `config/clients/<client>.yaml`, in German or
  English to match the reply, filled with a greeting ("Hallo Lena," or "Guten Tag," when there is no usable first
  name), the need ("zu Ihrer Wärmepumpe") and the booking link. No model writes them. The draft card shows them,
  filled in, before the person approves, and approval fixes them.
- **Lead text stays text.** Placeholders are filled in one pass, so a name typed as "{company}" is not expanded.
  Only a plain first name is used. Subjects and headers are kept on one line, so a line break in a name or a model
  subject cannot add an email header such as Bcc.
- **Stop on reply.** When a new message (not spam) arrives from the same email address, the remaining follow-ups
  are set to "stopped". The approved reply itself is not stopped. A person can also stop them with the
  "Stop follow-ups" button.
- **Sending.** The worker sends due mails once a minute. It first claims each mail ("sending"), then sends, then
  records "sent". Two workers never send the same mail. Step 2 goes only after step 1 was sent, and one step per
  lead per minute, so a worker that was down does not fire the whole sequence at once. Approving a newer reply to
  the same address ends the older sequence.
- **Retries only when it is safe.** If Gmail could not be reached, rate-limited the request or refused the token,
  nothing was sent, so the mail is tried again after 5 and then 10 minutes. After three tries it is "failed" with
  an alert, and a person can requeue it. A person can also requeue an "unknown" mail after checking the mailbox.
- **Never twice.** Sending an email cannot be undone or checked safely. If the result is unknown (a timeout, a
  server error, or a worker that died while sending), the mail is marked "unknown", an alert goes out, and it is
  never re-sent automatically.
- **Mock first.** By default the mailer writes `.eml` files to `data/outbox/followups`: nothing leaves the machine.
  Real sending through the Gmail API needs `LEAD_AGENT_GMAIL_SEND=1`, an access token and a sender address; the API
  refuses to start with the switch on and either one missing, and also with the public demo login or secrets
  (the same rule as a live CRM). A plain access token expires after about an hour, so the Gmail path is for a
  supervised send test only. The Gmail path is tested with a fake HTTP transport
  only. A live send test needs John's account.
- **Interview answer.** "Why not let n8n send the follow-ups?" The stop-on-reply rule needs to see every inbound
  message, and the API already does. Keeping the sequence next to the inbound pipeline means one place decides
  whether a lead has answered.

## Bigger eval (round 2, item 5)
- **Intervals.** Every eval number now has a 95% range. With 60 messages, "0.96" really means "somewhere between
  0.86 and 0.99"; "10 of 11 injections" means anything from 0.62 to 0.98, so it is an example, not a rate. The
  agent-vs-rules gap is measured on the same messages (paired), and it stays clearly above zero.
- **A second test set, from a different author.** 340 messages from a generator written by a separate agent (a
  different Claude model, told not to open the code, prompts or the first dataset). It is not fully independent:
  its brief and labelling guideline came from the agent that built the system, and the tier rule is the system's. It makes the true facts first and writes the text
  from them, so every label is exact. It covers all months, five extra languages, HTML mail, long threads and 34
  injection attempts. It was frozen in a commit before anything ran on it.
- **What it showed.** The hand-tuned rules drop on it (field accuracy 0.86 -> 0.79, spam recall 0.38 -> 0.10). The AI
  agent, run live once with John's OK ($0.14 for 340 messages), holds up: field accuracy 0.92, tier 0.94, all 41
  spam messages caught. Its weak spots: urgency (0.67, maybe partly the reconstructed guideline) and injections
  (27 of 34 resisted, against 10 of 11 before). Numbers were published as they came out, with no tuning after.
- **Threshold sweep.** "What if we sent more leads to a person when the model is unsure?" The answer is a curve:
  more reviews, fewer misses. The threshold is chosen on dev only, and dev had no errors to remove, so routing
  stays as it is. Choosing from the held-out curve would be cheating.
- **Regression gate.** CI replays the eval on every push and compares it with the reports on master: it fails if
  any tracked number drops (each field, tier, intent, spam and review counts, injections, model failures, cost). A
  changed prompt fails until its answers are re-recorded, so a prompt change is tested like code.
- **Interview answer.** "Why trust 0.96?" Because the interval is stated, the test set was frozen before use, the
  baseline is tuned, and a second set from a different author exists. "What would you do next?" Have a person
  label 50 messages blind and report agreement (that also settles whether urgency is a model or a label problem),
  and harden injection handling for form fields and JSON snippets.
- **Live re-run of held-out (item 2d).** Same 60 messages, after the round-2 changes, $0.02: field accuracy 0.966,
  one more wrong tier (45 of 48), two more wrong review items. Same quality within the run-to-run noise.

