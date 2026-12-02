# GDPR notes (EU deployment)

Engineering notes for a German / EU deployment. Not legal advice; the client's data-protection officer decides.

## Roles and legal basis
- The installer (client) is the **controller** of lead data. A person who sends an enquiry starts pre-contractual
  steps (Art. 6(1)(b) GDPR); following up is in the controller's legitimate interest (Art. 6(1)(f)).
- Whoever hosts the system and any model provider are **processors**: an Art. 28 data processing agreement is needed
  with each, including the CRM (HubSpot) and sheet (Google) vendors.

## Hosting
- Run the API, database and n8n in an EU region (e.g. a German VPS or an EU cloud region). The compose file binds to
  127.0.0.1 only; put it behind the client's reverse proxy with TLS and SSO.
- HubSpot and Google offer EU data residency on some plans; check the client's plan. Meta processes WhatsApp
  messages under its own terms; that is the client's existing choice of channel.
- Model calls: for production use a provider with a DPA and, where offered, EU processing / no training on inputs.
  The `claude-cli` mode in this repo is a developer's local test setup only, not a production path.

## Data minimisation
- The model receives one message body plus the channel metadata needed to extract fields (sender header, form
  fields, WhatsApp number). Quoted reply history is stripped before it is sent.
- Reply drafts are generated from validated fields only (first name, need, timeline, language), not from the message.
- The model request log stores a SHA-256 of the prompt, sizes, source and token counts, never the text.
- MCP tools mask email addresses and phone numbers; MCP clients can be LLMs and do not need raw contact data.
- Only the fields the sales team uses are extracted: name, company, email, phone, need, budget, timeline, urgency.

## Pseudonymised logs
- Audit events refer to people by a keyed hash (`p_…`, HMAC-SHA256 with a salt kept outside the logs, set via
  `LEAD_AGENT_PSEUDONYM_SALT`). The same person maps to the same token, so incidents can be traced without
  storing contact details in the log.

## Retention and deletion
- `python -m lead_agent.retention` blanks raw payloads, message texts, extracted fields, draft bodies and closed
  dead-letter payloads older than the retention period (default 90 days, `LEAD_AGENT_RETENTION_DAYS`) and deletes
  old outbox files; the pseudonymised audit trail and run metrics stay. Schedule it daily (cron or an n8n Schedule
  node).
- Not covered by the job: open dead letters (kept until a person replays or closes them), and records already in
  the CRM, the lead sheet and the local contacts mirror, which follow the CRM's own retention settings.
- Erasure requests (Art. 17): delete the CRM contact, then purge the person's messages; the audit trail holds only
  the pseudonym.
- The Docker demo keeps everything in memory (tmpfs); nothing survives `docker compose down`.

## Transparency and human oversight
- Every reply is a draft; a person approves it before anything leaves (Art. 22: no solely automated decision with
  legal or similarly significant effect; lead scoring only orders the sales team's work).
- Drafts are labelled as AI-generated in the UI. The privacy notice on the website form should mention automated
  pre-sorting of enquiries.

## Security of processing (Art. 32)
See [SECURITY.md](SECURITY.md): signature checks, host and origin checks, single-use approval tokens, no secrets in
the repository.
