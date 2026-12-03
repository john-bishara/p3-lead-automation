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
- Nothing is sent. Approved drafts go to `data/outbox/*.eml`.
- An approval token is `v1.<draft>.<expiry>.<nonce>.<signature>`, where the signature is HMAC-SHA256 with
  `LEAD_AGENT_APPROVAL_SECRET` over the draft id, the draft's content hash, the expiry and the nonce. The API rejects
  a token whose signature does not match (forged or altered), whose expiry has passed, that belongs to another draft
  or to an edited draft, that it never issued, or that was already used (tests cover each case). Default lifetime:
  15 minutes from the UI, 24 hours for the n8n Slack link (capped at 24 hours).
- The n8n approval link is n8n's own resume URL (n8n adds its signature) plus our token. Anyone who can read the
  Slack message can click it while it is valid, so the Slack channel is part of the trust boundary.
- Demo limitation: the review UI has no login. Anyone who can open it (it listens on 127.0.0.1 only) can press
  Approve, and the reviewer name is a demo header. Production: put the UI behind SSO and take the identity from it.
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
