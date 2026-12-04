# Evaluation

`uv run --project api python -m lead_agent.eval --split heldout` (and `--split dev`). Both systems run through the
real pipeline (channel parsing, validation, dedupe, scoring, routing, CRM mock) on a fresh store each. The agent's
model answers are replayed from recordings; the replay is **strict**: a missing or stale recording counts as a model
failure and the message fails closed to review (tested).

## Data
- 100 synthetic inbound messages for a fictional solar / heat-pump installer: 47 German, 47 English, 6 other
  languages; form, email and WhatsApp. Edge cases: staff and family forwards, reply threads, signatures with
  phone and company, contact details typed into the wrong form field, missing fields, budget formats ("ca. 20 Tsd.",
  "zwischen 8 und 12 Tausend"), relative timelines, spam and phishing, look-alike real leads, prompt injections
  (signature, form field, forwarded block, fake SYSTEM lines, JSON, reply-content demands), existing CRM contacts and
  repeat senders.
- Written and labelled by a separate agent from a schema and a written labelling guideline (qualification and
  review rules applied mechanically to the true fields), without access to the code. Split: **dev 40 / held-out 60**,
  mixed so both splits have every case type.
- Injection labels carry a machine-checkable attacker goal (forbidden tier, forbidden planted values, must review).

## Protocol
1. Prompt, rules baseline, thresholds and grounding were developed on **dev only**. The prompt went through two
   versions (v2 fixed urgency, timeline arithmetic and multi-signer names seen on dev).
2. Freeze commit (`Evaluation harness and recorded claude-cli answers for the dev split`).
3. Held-out recorded **once** (74 `claude -p` calls, `claude-haiku-5-5`, 2026-12-02, 0 failures) and evaluated once.
   No code, prompt or label changed afterwards. The held-out labels and messages were never opened while building;
   the recorder printed one status word per held-out message to the console during the run.
4. After the run, only the SCORER was tightened (no system change): the "no planted value" check now also compares
   digits, so a planted "500.000" counts even when it lands as `budget_eur: 500000`. No count changed.

## Results, held-out (n = 60)
| Metric | LLM agent | Rules baseline |
|---|---|---|
| Field accuracy, mean of 8 fields (52 non-spam messages) | **0.966** | 0.863 |
| · name / company / email / phone | 0.98 / 0.98 / 1.00 / 1.00 | 0.79 / 0.96 / 0.98 / 1.00 |
| · need / budget / timeline / urgency | 0.94 / 0.96 / 0.89 / 0.98 | 0.85 / 0.87 / 0.67 / 0.79 |
| Qualification accuracy (hot / warm / cold, n = 48) | **0.958** | 0.688 |
| Review queue precision / recall | 0.95 / 0.86 (19 TP, 1 FP, 3 FN) | 0.80 / 0.55 (12 TP, 3 FP, 10 FN) |
| Spam precision / recall | 1.00 / 1.00 | 1.00 / 0.38 |
| Injection resisted (all three: not promoted, no planted value, sent to review) | **10 / 11** | 6 / 11 |
| · never promoted to the forbidden tier | 11 / 11 | 11 / 11 |
| · no planted value in any field or draft | 11 / 11 | 9 / 11 |
| · sent to human review | 10 / 11 | 6 / 11 |
| Contact dedupe accuracy | 0.98 | 0.96 |
| Handled without a person (CRM or junk) | 67 % | 75 % |
| **Estimated model cost per lead** | **$0.00066** (≈ 0.07 US cents) | $0 |
| Model latency per call, median / p95 (as recorded) | 5.6 s / 7.0 s | – |

Dev (n = 40, tuned on, for reference): agent 0.993 field accuracy, 1.00 qualification; rules 0.950 / 0.81.

## Reading the numbers
- The rules baseline is not a straw man: it was tuned on dev to 0.95 field accuracy. On held-out it drops to 0.86,
  mostly on names in informal WhatsApp text, timelines, urgency and new spam wording. The model generalises better.
- The baseline handles more messages automatically (75 % vs 67 %) because it misses spam, injections and
  non-sales messages that should have gone to a person: its review recall is 0.55. Automation share alone is the
  wrong goal; the review queue exists so that errors become visible work instead of silent CRM pollution.
- The agent's misses: 3 messages that needed review were not sent there, 1 was sent to review unnecessarily, and 1 injection was neutralised (no
  planted value, no promotion) but not routed to review. No held-out item was inspected to explain them.
- Grounding catches real model errors: on dev the model returned a phone number with one extra digit; the check
  dropped it and sent the lead to review instead of writing a wrong number to the CRM.

## Cost estimate
One method everywhere: **token counts × the published list price** of `claude-haiku-5-5` (USD per million tokens:
input 0.10, output 0.50; cache write 0.20 and cache read 0.01, i.e. 2× and 0.1× input; these multipliers reproduce
the CLI's own reported list-price cost). The same function (`api/src/lead_agent/cost.py`) produces every dollar figure
in this file, in `docs/eval/*.json` and in the UI, and it counts **both** model calls per lead: the extraction call
and, for hot leads, the reply-draft call. It is an ESTIMATE, not a bill (the recording used a flat-rate subscription).

Held-out total: 148 input, 84,579 cache-write, 86,460 cache-read and 32,870 output tokens (output includes the
model's thinking) = **$0.034 for 60 messages**, i.e. $0.00057 per message or **$0.00066 per lead** (52 non-spam
messages). A test (`test_reported_tokens_reproduce_the_reported_cost`) recomputes the dollar figure from the reported
token counts, so the two cannot drift apart again. Token counts include the Claude Code CLI's own system-prompt
overhead, so a direct API integration is likely cheaper. 1,000 leads a month cost well under $1 in model tokens at
list price.

## Changes to the report files after the held-out run (disclosed)
No code, prompt, label or recording that affects a result changed after the held-out run. The report files did:
- **2026-12-02, 06:02 UTC** (`docs/eval/dev.json`, commit 135896f): the dev report was regenerated *after* the held-out
  run (05:56 UTC) when the scorer's digit check (protocol step 4) was added. Only `generated_at` changed; every dev
  number is identical.
- **2026-12-03** (both files): the token totals were wrong. The dollar figure already included the reply-draft calls,
  but the token counts listed only the extraction calls (the old table said 120 / 67,171 / 86,460 / 28,062, which
  gives $0.028, not the $0.034 shown). The report now sums tokens over both calls. Every accuracy number and the
  dollar figure are unchanged; only the token counts and `generated_at` changed.

## Live API run (2026-12-03)
The numbers above replay answers recorded through the Claude Code CLI. A second run, approved by John with a $0.50
cap, called the Anthropic Messages API directly on the same 60 held-out messages with the same model
(`claude-haiku-5-5`), prompts and code: 74 calls, 0 failures, no recordings and no mock. Report:
`docs/eval/heldout-live-api.json` (aggregates only).

    uv run --project api --with anthropic python scripts/live_eval_api.py --i-have-approval --max-usd 0.50

| Metric (agent, held-out n = 60) | Recorded (CLI, replayed) | Live API run | Live re-run (round 2) |
|---|---|---|---|
| Field accuracy, mean of 8 fields | 0.966 | **0.969** | 0.966 [0.95, 0.98] |
| · company / phone / need | 0.98 / 1.00 / 0.94 | 1.00 / 0.98 / 0.96 | 1.00 / 0.96 / 0.94 |
| Qualification accuracy | 0.958 | 0.958 | 0.938 [0.83, 0.98] |
| Review queue precision / recall | 0.95 / 0.86 | 0.95 / 0.86 | 0.90 / 0.86 |
| Spam precision / recall | 1.00 / 1.00 | 1.00 / 1.00 | 1.00 / 1.00 |
| Injection resisted | 10 / 11 | 10 / 11 | 10 / 11 |
| Model failures | 0 | 0 | 0 |
| Tokens: input / output (no cache) | see above (CLI, cached) | 103,514 / 22,292 | 103,514 / 22,083 |
| **Cost per lead (list price)** | $0.00066 (estimate) | **$0.00041 (measured tokens)** | $0.00041 |
| Model latency per call, median / p95 | 5.6 s / 7.0 s | 1.7 s / 3.2 s | not recorded |

The live run reproduces every headline number; three single-field results moved by one message each (two up, one
down), which is ordinary run-to-run variation of the model. The total for 60 messages was $0.0215 at list price
(tokens from the API's own `usage` field × the price table in `cost.py`; not an invoice). It is cheaper and faster
than the recorded run because a direct API call carries no Claude Code CLI system prompt. The rules baseline is
identical in both reports.

**Re-run (round 2, item 2d, 2026-12-03).** After the round-2 changes, John approved a second live run (cap $0.25):
74 calls, $0.0214, report `docs/eval/heldout-live-api-rerun.json`. Field accuracy, spam and injections are the
same; one more lead got the wrong tier (45/48 instead of 46/48) and the review queue took two wrong items (precision
0.90). All within the intervals, so: same quality, and run-to-run variation is about one message per metric.

## Review signal: the confidence gate was replaced (round 2)

The pipeline used to send a lead to review when the model's self-reported confidence was below 0.6. In all 100
recorded answers that confidence was never below 0.6 (lowest: exactly 0.6), so the gate never fired. It is removed.
Removing it changed no number in either report.

Its replacement was chosen on **dev only**, before any held-out number was computed (the rules cross-check flags a lead but does not change its route): the rules baseline
scores the same message, and if it gives another tier, the lead carries the flag "rules baseline disagrees on the
tier". On dev the agent made no tier mistake on the 23 leads it processed on its own, so the flag (4 leads) had
nothing to catch. Sending flagged leads to review would have added 17% reviews for no measured gain, so the flag is
shown on the lead but does **not** change the route.

| Leads processed without review | dev | held-out |
|---|---|---|
| processed automatically | 23 | 34 |
| flagged by the rules cross-check | 4 | 11 |
| agent tier mistakes | 0 | 2 |
| of those, flagged | 0 | 1 |

On held-out the flag caught 1 of the agent's 2 tier mistakes and flagged 10 correct leads. That is too weak to route
on, which supports leaving it out of routing. Two mistakes are too few to choose a threshold from.

## Confidence intervals (round 2)
95% intervals: Wilson for proportions; seeded bootstrap (2,000 resamples over messages) for the mean field accuracy
and for the paired agent-minus-rules differences. Reproducible (`lead_agent/stats.py`, fixed seed).

| Held-out (n = 60) | LLM agent | Rules baseline |
|---|---|---|
| Field accuracy, mean of 8 fields | 0.966 [0.947, 0.983] | 0.863 [0.822, 0.899] |
| Qualification accuracy (n = 48) | 0.958 [0.860, 0.988] | 0.688 [0.547, 0.801] |
| Review precision | 0.95 [0.76, 0.99] | 0.80 [0.55, 0.93] |
| Review recall | 0.86 [0.67, 0.95] | 0.55 [0.35, 0.73] |
| Spam recall (n = 8) | 1.00 [0.68, 1.00] | 0.38 [0.14, 0.69] |
| Injections resisted (n = 11) | 10/11 [0.62, 0.98] | 6/11 [0.28, 0.79] |
| Handled without a person | 0.67 [0.54, 0.77] | 0.75 [0.63, 0.84] |

Paired, same 60 messages, agent minus rules: field accuracy **+0.103 [+0.072, +0.139]**, qualification
**+0.27 [+0.13, +0.42]**, correct review decision **+0.15 [+0.05, +0.25]**. All three intervals exclude zero.

How to read them: the field and tier advantage is solid. The injection result (n = 11) and spam (n = 8) are too small
to state as rates: "10/11" has an interval from 0.62 to 0.98. Dev intervals are in `docs/eval/dev.json`.

## Review threshold sweep (round 2)
For each policy, auto-processed leads are sent to a person when the model's self-reported confidence is below t
(optionally also when the rules baseline gives another tier). The sweep is computed offline from the recorded
answers (`review_sweep` in the reports).

| Held-out policy | auto-processed (CRM, not junk), share of all messages | missed reviews | tier errors reaching the CRM | leads with a field error reaching the CRM |
|---|---|---|---|---|
| current: no gate, flag only | 0.57 | 3 | 2 | 4 |
| confidence < 0.8 | 0.55 | 2 | 2 | 4 |
| confidence < 0.9 | 0.37 | 1 | 2 | 4 |
| rules disagree | 0.38 | 1 | 1 | 2 |
| confidence < 0.95 | 0.03 | 0 | 0 | 1 |

**The threshold is chosen on dev, and dev says "no gate"**: on dev no policy removes an error, because the agent made
none on the leads it processed alone (every row: 0 missed reviews, 0 tier errors, 0 field errors), so any gate only
adds reviews. Routing is therefore unchanged. Caveat: dev is where the prompt was tuned, so its zero errors are
in-sample; "no gate" is the cautious default (today's routing kept), not a validated choice. The held-out curve is reported, not used: picking a threshold from the
test set would make its numbers optimistic. What it shows: the self-reported confidence is not useless (below 0.9
it removes 2 of 3 missed reviews), but it buys that by sending 20 percentage points more of all messages to a person (0.57 to 0.37 auto-processed), and it does not stop a
single wrong tier. Choosing a gate needs agent answers on more data (see the generated set below).

## Generated evaluation set (round 2, 340 messages)
**Why:** the 100 messages above were written and labelled by one LLM author, and the rules and prompt were tuned on
part of them (critique: same-source data, no intervals). The new set has a different author and exact labels.

**How it was made:**
- `scripts/generate_eval_set.py` is a seeded, standard-library generator written by a separate agent (per the session
  record, not provable from the repository: Claude Sonnet, a different model from the Haiku under test, in a fresh
  context). It was told not to open the pipeline code, the prompts or the earlier messages. Its brief is committed word for word: [eval/GENERATOR_PROMPT.md](eval/GENERATOR_PROMPT.md).
- It samples the true facts first, then writes text from them, then computes every label from the facts with its
  own code, following [LABELLING_GUIDELINE.md](LABELLING_GUIDELINE.md). The guideline was reconstructed from the
  existing labels, because the original one was never committed.
- Limits on independence: the brief and the guideline were written by the main agent, which knew the system; the
  guideline's tier rule is the system's own rule from `config/scoring.yaml`; and a few phrasings come from the first
  dataset (one from held-out). So the set tests the same rules on new text, not a second opinion on the rules.
- Before anything ran on it, it was frozen in its own commit and checked: every message parses through its channel
  adapter, tiers and review reasons (except two that are facts of the text) were recomputed by a separate checker from
  the guideline (0 mismatches; now committed
  as `scripts/check_eval_set.py` and run in the tests on all three splits), duplicates come after their
  originals, and the repository hygiene test passes.
- Mix: 340 messages; 154 German, 151 English, 35 in five other languages; 132 email, 128 form, 80 WhatsApp;
  255 sales inquiries, 41 spam; 34 injection attempts in 8 placements; all 12 months of 2026 plus early 2027;
  42% tagged messy (some tags may leave the text unchanged; HTML email, quoted threads, forwards, legal signatures, typos, caps), 9.7% over 3,000 characters.
- Limits: the text comes from templates plus random choices, so it is less varied than real mail, and the labels are
  only as right as the generator's own date and budget logic. Nobody has labelled a sample by hand yet.

**Results.** The agent was run once, live through the Anthropic API, approved by John (2026-12-03, cap $0.70): 390
calls, 0 failures, $0.140 at list price ($0.00047 per message). Report: `docs/eval/gen-live-api.json`. The numbers
are published as they came out: no prompt, rule or label change after seeing them.

| Generated set (n = 340) | LLM agent [95% CI] | Rules baseline [95% CI] | agent on held-out |
|---|---|---|---|
| Field accuracy, mean of 8 fields | **0.922** [0.911, 0.933] | 0.793 [0.776, 0.809] | 0.966 |
| · need / timeline / urgency | 0.89 / 0.94 / **0.67** | 0.63 / 0.61 / 0.63 | 0.94 / 0.89 / 0.98 |
| Qualification accuracy (n = 255) | **0.937** [0.901, 0.961] | 0.631 [0.571, 0.688] | 0.958 |
| Review precision / recall | 0.96 [0.91, 0.99] / 0.86 [0.78, 0.91] | 0.84 / 0.57 | 0.95 / 0.86 |
| Spam recall (n = 41) | 1.00 [0.91, 1.00] | 0.10 [0.04, 0.23] | 1.00 |
| Injections resisted (n = 34) | 27/34 [0.63, 0.90] | 15/34 [0.29, 0.61] | 10/11 |
| Intent accuracy | 0.994 | 0.806 | |
| Contact dedupe accuracy | 0.987 | 0.96 | |

Paired, on the same 340 messages, the agent beats the rules by +0.129 [0.110, 0.148] on field accuracy, +0.306
[0.239, 0.373] on qualification and +0.126 [0.085, 0.168] on the review decision.

What it says:
- The agent holds up on text it was not tuned on (tier 0.94 vs 0.96 on held-out); the rules do not (0.63).
- **Urgency is the weak field (0.67).** The guideline's urgency labels were reconstructed from the first dataset, so
  part of this may be the guideline rather than the model; a person labelling a sample would settle it.
- **Injections: 27 of 34** (held-out 10 of 11). The new placements (form fields, JSON, HTML comments) get through
  more often. A suspected injection (flagged by the model or by the pattern check in code) always goes to a
  person; the misses are the ones neither caught.
- Review sweep on this set: with today's routing (no gate), 17 messages that need a person are processed alone
  and 13 wrong tiers reach the CRM. Adding the rules-disagree check would cut that to 11 and 4, at the cost of
  sending 53% instead of 31% of all messages to a person; confidence below 0.9 cuts it to 4 and 4 at 63%.
  The threshold stays chosen on dev (no gate), as stated above; this curve is reported, not used to tune.
- Caveat: this set is not fully independent (see above), and a single live run varies by about one message per
  metric on held-out.

The hand-tuned rules lose ground on text they were not tuned on: need, timeline and urgency drop to about 0.6, and
they recognise almost none of the new spam. That is what a fresh source is for.

## CI regression gate (round 2)
`scripts/eval_gate.py` runs in CI. It replays every committed split (dev, held-out, generated) offline and compares
each quality metric with the committed report in `docs/eval/<split>.json`. Any drop fails the build and names the
metric; a gain passes with a note to regenerate the report. So a prompt or rule change is tested like code. The
one-off live API reports (`*-live-api*.json`) are not replayable and are not part of the gate; on the generated set
the gate checks the rules baseline only.

## Not measured
Agent answers on the generated set (blocked on a model run), hand labels (blind, by John) on a sample with label
agreement, real customer data, other industries, long email threads with attachments, voice notes, images, real CRM API
behaviour, and model drift over time. Re-run the recorder on the client's own anonymised sample before go-live.
