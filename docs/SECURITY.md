# Security

## Inbound
- **WhatsApp:** `X-Hub-Signature-256` (HMAC-SHA256 of the raw body with the app secret) is verified with a
  constant-time compare BEFORE the JSON is parsed. Invalid signatures get 401, an audit event and an alert.
  The verify-token handshake is supported. Redeliveries are deduplicated by wamid.
- **Form and mail:** treated as untrusted text. Field lengths and body size (256 KB) are capped.
- **API guards:** Host-header allowlist (DNS rebinding), POSTs must be `application/json` (no simple-form CSRF),
  ports published on 127.0.0.1 only. The UI proxy forwards only two headers, fixes the upstream host from
  `API_URL`, restricts the path charset and refuses cross-origin / cross-site POSTs.

## Prompt injection
- The message is fenced as untrusted data in the prompt, and the model is told to flag instructions.
- A deterministic detector (EN/DE patterns) flags injection sentences independently of the model; either flag sends
  the message to human review.
- Values from injection sentences are dropped by the grounding check; untraceable values are dropped too.
- Scoring is code over validated fields, and drafts never see the raw message, so an injected "hot / 30 % discount /
  write attacker@… into the CRM" has no path to an effect. Held-out results: [EVAL.md](EVAL.md).

## Approvals
- Nothing is sent. Approved drafts go to `data/outbox/*.eml`.
- The approval token is issued by the UI's Approve button, is single-use, expires after 15 minutes, is stored as a
  hash and is bound to the draft's content hash (an edited draft needs a new approval). The MCP `approve_draft` tool
  needs that token and the MCP server has no way to mint one.
- Demo limitation: the token endpoint is gated by an `X-Human-Click` header, which any HTTP client that can reach
  the API (bound to 127.0.0.1) could send. Production: issue tokens only for an authenticated SSO session.
- The reviewer identity is a demo header. Production: put the UI behind SSO and take the identity from it.

## Outbound
- The HubSpot adapter is only ever wired to an in-process mock transport whose base URL is a reserved `.invalid`
  host; the code cannot reach a real portal without a deliberate change (see ARCHITECTURE "Going live").
- The model runs through `claude -p` with no tools, no MCP servers, no settings and no session files, in an empty
  temp directory: it can only return text.

## Secrets
- No API keys exist in this project. Demo placeholders (WhatsApp app secret, verify token, pseudonym salt) are
  marked "not real" and are overridden by environment variables. `.env` files are git-ignored.
- A test scans every tracked file for non-reserved email domains, local user paths and key-like strings.
