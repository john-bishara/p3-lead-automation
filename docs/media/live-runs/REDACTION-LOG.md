# Live-run screenshot redaction log

Purpose: every screenshot in this folder is listed here, and only added after it was opened and checked.

## Redaction rules

- Blur or box any email that is not on a reserved test domain (example.com, .test, .invalid).
- Blur HubSpot portal and hub IDs.
- Blur Slack workspace names and URLs.
- Blur avatars and real names.
- Blur Google account or email and sheet IDs in URLs.
- Blur any n8n URL that is not localhost.
- Never show credential panels.

## Files

| File | Shows | What was blurred | Checked by | Redacted |
| --- | --- | --- | --- | --- |
| hubspot-contact.png | HubSpot contact created by the live run | not captured yet | - | redacted: pending |
| sheets-row.png | Google Sheets row written by the live run | not captured yet | - | redacted: pending |
| slack-approval.png | Slack approval message for the draft reply | not captured yet | - | redacted: pending |
| n8n-execution-retry.png | n8n execution showing a retry | not captured yet | - | redacted: pending |

A row changes to "redacted: yes" only after the PNG has been opened and checked.
