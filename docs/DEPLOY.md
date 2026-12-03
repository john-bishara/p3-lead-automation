# Deploy: what is done and what is still open

Nothing in this project is deployed. Everything runs on one computer: `docker compose up` (API + review UI), and
with `--profile n8n` also n8n. All ports listen on 127.0.0.1 only.

The steps below need accounts, keys or a host. Only the project owner can do them; none of them is done yet.

## TODO list
| # | Step | Needed for | Status |
|---|---|---|---|
| 1 | Create the HubSpot, Google Cloud, Google Sheets and Slack accounts listed in [N8N-IMPORT.md](N8N-IMPORT.md) step 1 (the test mailbox is optional and comes later, section 9) | n8n test, live CRM | DONE 2026-12-03 |
| 2 | Put your own `LEAD_AGENT_APPROVAL_SECRET` and `LEAD_AGENT_REVIEWER_KEY` in `.env` (see `.env.example`) | any use beyond the demo | TODO |
| 3 | Import and test the two n8n workflows, record the results and screenshots in N8N-IMPORT.md | the "n8n" claim in the README | DONE 2026-12-03 (results in N8N-IMPORT.md; no screenshots) |
| 4 | Live API evaluation run (`scripts/live_eval_api.py`, about $0.03-0.05, cap $0.50) with `ANTHROPIC_API_KEY` in your environment or in the git-ignored `.env` (the script reads only that variable from it) | measured cost in EVAL.md | DONE 2026-12-03 ($0.0215, 74 calls) |
| 5 | API-only live CRM (without n8n): `LEAD_AGENT_HUBSPOT=live` + `LEAD_AGENT_HUBSPOT_TOKEN` (a HubSpot service key from Development -> Keys -> Service Keys; private apps are legacy and not offered on new accounts; EU portals use the same `api.hubapi.com`), `LEAD_AGENT_SHEETS=live` + sheet id + service-account file | the API writing to real accounts itself | TODO |
| 6 | Choose a host (a small VM with Docker is enough) | anything reachable from the internet | TODO |
| 6b | n8n Cloud instead of the self-hosted profile: give the API a public HTTPS address (reverse proxy or tunnel), add that host to the API's host allowlist (`host_allowlist` in `config.py`, today fixed to localhost names), and point the workflow's three API URLs at it | using an n8n Cloud account | TODO |
| 7 | HTTPS in front of n8n and the API (reverse proxy such as Caddy), set `WEBHOOK_URL` in compose to the public n8n URL | public web form, Slack approval links that work outside your computer | TODO |
| 8 | Put the review UI behind a login | own login with roles and signed sessions; SSO and login rate limits are not done | DONE (basic) |
| 9 | A model provider with a data-processing agreement behind `LLMClient` (the `claude-cli` mode is for local tests only) | real leads scored by the model | TODO |
| 10 | Give the API a persistent volume (the demo compose keeps its data in memory, `tmpfs`, so a restart empties it), back it up together with `n8n_data`, and run the retention job (`python -m lead_agent.retention`) on a schedule | GDPR retention, recovery | TODO |

## Notes
- Do not open ports 8004 or 3004 to the internet directly; only the reverse proxy should be public.
- Never paste keys into workflow files or this repo. n8n keeps its keys in its own credential store; the API reads
  them from environment variables.
- After a deploy, run test 1 and test 5 from N8N-IMPORT.md again against the public URL.
