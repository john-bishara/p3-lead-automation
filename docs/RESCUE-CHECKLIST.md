# n8n rescue checklist

For a client or agency whose n8n workflow fails, fails silently, or runs twice. It is short on purpose: what I
ask for, the 8 causes I check first, how I fix and prove the fix, and the note you get at the end.

Everything here is based on what this repo does. The repo's own workflows are in
[`integrations/n8n/`](../integrations/n8n/), and the import test is in [N8N-IMPORT.md](N8N-IMPORT.md).

Ready-made error workflow: [`n8n/error-workflow-alert-replay.json`](../n8n/error-workflow-alert-replay.json)
(Error Trigger -> alert fields -> Slack, with an email fallback if Slack fails).
Template import test: pending (owner to run on self-hosted n8n).

**Before you attach it:** the email fallback sends nowhere until both addresses are changed. The template ships with
`CHANGE-ME@example.invalid` (to) and `CHANGE-ME-sender@example.invalid` (from). Replace both on the "Email: Slack
fallback" node, or a Slack failure goes unnoticed.

## 1. Intake (what to ask the client for)

- **What breaks.** The workflow name, what should happen, what happens instead, and since when.
- **Two or three failed executions.** Links or ids from the Executions list, plus one run that worked.
- **Access.** A user on the n8n instance with rights to the workflow (no owner password by email or chat).
  Cloud or self-hosted, and the n8n version (Settings -> About n8n).
- **Credentials.** Which accounts the workflow uses (CRM, Sheets, Slack, mail, APIs). You keep the secrets; I only
  need to know which account each credential points to.
- **Side effects.** What the workflow writes or sends (CRM records, rows, emails, messages), so a test or a
  replay does not write or send twice.
- **Alerts today.** Is an error workflow set? Who should get the alert, and where (Slack channel, email)?
- **Limits.** Anything that must not be touched, and a test record or sandbox account I can use.

## 2. Top 8 causes

Each cause: **symptom -> how to confirm -> fix.**

1. **Expired OAuth token or revoked key**
   - Symptom: runs that worked start failing with 401 or 403, often on one node only.
   - Confirm: the failed execution shows 401/403 on that node; the credential's "Test" button fails, or the key was
     rotated or the user who connected it left.
   - Fix: reconnect the credential with an account that will stay (a service or shared account, not a person who
     may leave). Then replay the failed runs (section 3).

2. **Webhook signature or URL changed**
   - Symptom: the sender says "delivered", but n8n shows no execution, or the webhook answers 401/404.
   - Confirm: compare the URL the sender calls with the node's **production** URL (not the test URL), and check
     that the workflow is published. If the sender signs requests, check that the secret on both sides matches.
   - Fix: point the sender at the production URL, update the shared secret, publish the workflow, and send one test
     request.

3. **Rate limit (429)**
   - Symptom: failures in bursts, at busy times or on big batches; the error says 429 or "Too Many Requests".
   - Confirm: the failed node's error output; how many items reach that node per run.
   - Fix: node-level retries with a wait (this repo uses 3 tries, 2 s apart, on every node that calls outside;
     [`scripts/validate_n8n.py`](../scripts/validate_n8n.py) fails CI if one is missing). For big batches, use
     Loop Over Items with a Wait node between batches.

4. **Upstream payload schema changed**
   - Symptom: no error at all, but fields arrive empty; or an expression fails with "cannot read properties of
     undefined".
   - Confirm: compare the trigger's input in a failed run with a run that worked; look for a renamed or moved field.
   - Fix: map the new field in one normalise step at the start (this repo uses one Code node, `Normalise lead`), and
     make that step fail loudly on empty input instead of passing empty data on.

5. **Duplicate runs without an idempotency key**
   - Symptom: the same lead, order or email shows up twice, often after a retry, a replay or a sender that re-sends.
   - Confirm: two executions with the same input; the target system has two records.
   - Fix: give each item a stable key and write with "create or update" on that key. In this repo: a duplicate
     check on a key built from the input, an execution-based `request_id` on the scoring call, the sheet row
     updated by `lead_id`, and a search before the CRM note is created
     ([EXPLAIN.md](EXPLAIN.md#one-writer-for-hubspot-and-retries-that-cannot-double-a-note-or-a-row)).

6. **Silent failures with no error workflow**
   - Symptom: someone notices days later; nobody got an alert.
   - Confirm: Workflow Settings -> Error workflow is empty, or the error workflow is not published.
   - Fix: attach an error workflow (the template above, or this repo's
     [error handler](../integrations/n8n/lead_automation_errors.workflow.json), which also writes a dead letter)
     and publish it. It does not run for manual test executions, so test it with a production run. If you use the
     ready-made template, first change both placeholder addresses on its email fallback node: it sends nowhere until
     you do.

7. **Timezone or cron drift**
   - Symptom: a schedule runs an hour early or late, or twice or not at all around a clock change.
   - Confirm: compare the workflow timezone (Workflow Settings -> Timezone) with the instance timezone and with
     the time the client expects.
   - Fix: set the timezone on the workflow (this repo sets it in the workflow settings), and avoid schedules in the
     hour when the clocks change.

8. **Credential on the wrong account**
   - Symptom: the run "succeeds" but the record is not where the client looks (wrong CRM portal, sheet, Slack
     workspace or mailbox), or a 403/404 on a resource that exists.
   - Confirm: open the credential and check which account it is connected to; compare with the target the client
     expects.
   - Fix: connect the credential to the right account, rename it so the account is clear, and replay the runs that
     went to the wrong place.

## 3. Fix and prove it

1. **Reproduce.** Run the failing case once, with a test record, and keep the failed execution link.
2. **Fix the cause**, not only the symptom (for example: reconnect the credential *and* add retries and an alert).
3. **Replay what failed.** Two ways:
   - **n8n's own Retry.** Open the failed execution and use Retry (with the current workflow or the original one).
     It starts from the failed node with the same input. Only safe if the earlier nodes' writes are idempotent
     (cause 5).
   - **Dead-letter replay (how this repo does it).** When a node still fails after its retries, the
     [error handler](../integrations/n8n/lead_automation_errors.workflow.json) fetches the failed execution and
     stores the original input as a dead letter (`POST /api/dead-letters/n8n`). After the fix, **Replay** in the
     review UI (`POST /api/dead-letters/{id}/replay`) sends that input to the workflow again, marked as a replay,
     so the duplicate check lets it through and the writes update instead of adding a second record.
     This was run on real accounts during the import test
     ([Test 5](N8N-IMPORT.md#results-of-the-import-test-2026-12-03),
     [R2](N8N-IMPORT.md#re-test-after-the-round-2-changes-2026-12-03-evening)).
4. **Prove it.** A new execution that succeeds, the record in the target system, no second record, and an alert
   that arrived for the forced failure. Send the client the execution links.
5. **Leave a guard.** Retries on every outside call, an error workflow attached and published, and a check in CI
   if the client keeps workflows in git ([`scripts/validate_n8n.py`](../scripts/validate_n8n.py)).

## 4. Handover note template

```text
Workflow:            <name and link>
Problem:             <what failed, since when, how many runs were affected>
Root cause:          <one or two sentences>
What I changed:      <nodes, credentials, settings; one line each>
Replayed:            <which executions or dead letters, and the result>
Proof:               <execution links of the test run and the replays>
Alerts:              <error workflow name, where alerts go (channel, email)>
Guards added:        <retries, idempotency key, error workflow, CI check>
Still open / risks:  <anything not fixed, and why>
How to replay next time: <steps, in two or three lines>
Access to remove:    <my n8n user, any keys I was given>
```
