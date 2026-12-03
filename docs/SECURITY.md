# Security

## Inbound
- **WhatsApp:** `X-Hub-Signature-256` (HMAC-SHA256 of the raw body with the app secret) is verified with a
  constant-time compare BEFORE the JSON is parsed. Invalid signatures get 401, an audit event and an alert.
  The verify-token handshake is supported. Redeliveries are deduplicated by wamid.
- **Form and mail:** treated as untrusted text. Field lengths and body size (256 KB) are capped.
- **API guards:** Host-header allowlist (DNS rebinding), POSTs must be `application/json` (no simple-form CSRF),
  ports published on 127.0.0.1 only. The UI proxy forwards only the reviewer-name header (never an
  `Authorization` header from the browser), fixes the upstream host from `API_URL`, restricts the path charset and
  refuses cross-origin / cross-site POSTs.
- **Service key:** `/api/score`, `/api/dead-letters/n8n` and the approval-token endpoint need
  `Authorization: Bearer <LEAD_AGENT_REVIEWER_KEY>` (constant-time compare; refusals are audited). n8n sends it from
  its own credential store; the UI proxy adds it server-side for the Approve button only.

## Prompt injection
- The message is fenced as untrusted data in the prompt, and the model is told to flag instructions.
- A deterministic detector (EN/DE patterns) flags injection sentences independently of the model; either flag sends
  the message to human review.
- Values from injection sentences are dropped by the grounding check; untraceable values are dropped too.
- Scoring is code over validated fields, and drafts never see the raw message, so an injected "hot / 30 % discount /
  write attacker@… into the CRM" has no path to an effect. Held-out results: [EVAL.md](EVAL.md).

## Approvals
- Sending needs a person's approval. Approving a draft queues it and up to 3 follow-ups; by default the mailer writes
  them to `data/outbox/followups/*.eml` and nothing is sent. Real sending through Gmail is off unless
  `LEAD_AGENT_GMAIL_SEND=1`. The retention purge blanks follow-up addresses and texts and stops unsent ones.
- An approval token is `v1.<draft>.<expiry>.<nonce>.<signature>`, where the signature is HMAC-SHA256 with
  `LEAD_AGENT_APPROVAL_SECRET` over the draft id, the draft's content hash, the expiry and the nonce. The API rejects
  a token whose signature does not match (forged or altered), whose expiry has passed, that belongs to another draft
  or to an edited draft, that it never issued, or that was already used (tests cover each case). Default lifetime:
  15 minutes from the UI, 24 hours for the n8n Slack link (capped at 24 hours).
- The n8n approval link is n8n's own resume URL (n8n adds its signature) plus our token. Anyone who can read the
  Slack message can click it while it is valid, so the Slack channel is part of the trust boundary.
- Login: every API route that shows personal data or changes something needs a signed-in person (an 8-hour session
  token, HMAC-signed, in an httpOnly SameSite=Strict cookie that page scripts cannot read) or, for the few routes n8n
  calls, the service key. A test calls every route without credentials and expects 401. Passwords are stored as
  PBKDF2-SHA256 hashes (200,000 rounds) in `LEAD_AGENT_USERS`. The audit log and approved replies name the signed-in
  user; a header the caller sets (the old `x-reviewer`) is ignored. Roles: reviewer, and admin (also demo load and
  the outage switch). The n8n key cannot read leads (403).
- Failed logins: after 5 wrong passwords for one user name that name is locked for 30 seconds, doubling with each
  further failure up to 15 minutes (HTTP 429 with Retry-After; the password is not checked while locked, even the
  right one). The count only resets after a correct password or a full day with no failure and no lock, so
  guessing ends at about one guess per name per 15 minutes, whether the attacker guesses as soon as allowed or
  waits out each lock (tests run 3 hours of both on a fake clock). Only one password
  check per name runs at a time, and at most 4 in total.
- Throttle limits: the state is in memory, per API process, so run one worker (N workers would allow N times the
  guesses). It is keyed by user name: it does not slow one password tried across many names (no per-IP limit),
  someone who knows a name can lock that person out for a while, and a flood of sign-ins can fill the 4 slots and
  give real users a 429 for that moment. Failed and throttled logins are audited with a keyed pseudonym of the
  typed name, never the name itself (a typed "name" is sometimes a password).
- Setting `LEAD_AGENT_USERS` without your own approval secret, service key and pseudonym salt is refused at
  start-up: with the public demo values anyone could sign a session, call as n8n, or reverse the pseudonyms.
- Anonymous 401s are not audited (anyone can send them, so they would flood the trail); a known caller refused for
  its role (403) is. The API serves no `/docs`, `/redoc` or `/openapi.json`. Sign-out is audited.
- Login limits: no SSO and no password reset. Sessions are stateless, so signing out drops the cookie but a copied
  token stays valid until it expires (8 hours). The offline demo account (`demo`) is public; the API refuses to
  start with it when a live CRM backend is selected.
- The default secret and key in the code are marked demo values; set your own in `.env` before using real data.

## Outbound
- By default the HubSpot adapter talks to an in-process mock whose base URL is a reserved `.invalid` host and the
  sheet is a CSV file. Real calls happen only when `LEAD_AGENT_HUBSPOT=live` / `LEAD_AGENT_SHEETS=live` are set
  with credentials; every call has a timeout, retries with backoff for 429/5xx/timeouts, and 401/403 fail at once
  with a clear message.
- The model runs through `claude -p` with no tools, no MCP servers, no settings and no session files, in an empty
  temp directory: it can only return text.

## Secrets
- No real key is in the repo. Keys and tokens come from environment variables (`.env`, git-ignored; the list is in
  `.env.example`) or, for n8n, from n8n's own credential store. Demo placeholders (approval secret, reviewer key,
  WhatsApp app secret, verify token, pseudonym salt) are marked as demo values.
- `scripts/validate_n8n.py` fails CI if a workflow file contains a token, a private key, a Slack webhook URL or a
  literal value in a secret-named field.
- A test scans every tracked file for non-reserved email domains, local user paths and key-like strings.
