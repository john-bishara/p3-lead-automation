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
ESTIMATE, not a bill (the recording used a flat-rate subscription): recorded token counts × the published list
price of `claude-haiku-5-5` (USD per million tokens: input 0.10, output 0.50; cache write 0.20 and cache read 0.01,
i.e. 2× and 0.1× input — these multipliers reproduce the CLI's own reported list-price cost). Held-out total:
120 input, 67,171 cache-write, 86,460 cache-read and 28,062 output tokens (output includes the model's thinking)
= **$0.034 for 60 messages**, i.e. $0.00057 per message or **$0.00066 per lead** (52 non-spam messages). Includes the
reply-draft calls for hot leads. Token counts include the Claude Code CLI's own system-prompt overhead, so a direct
API integration would likely be cheaper. 1,000 leads a month cost well under $1 in model tokens at list price.

## Not measured
Real customer data, other industries, long email threads with attachments, voice notes, images, real CRM API
behaviour, and model drift over time. Re-run the recorder on the client's own anonymised sample before go-live.
