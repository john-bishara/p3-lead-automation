# Demo video: captions and voice-over script

Video: `docs/media/demo.mp4` (83 s, 1280×720, silent). A step caption ("Step N" + one line) sits at the bottom of
the screen for each step, a visible cursor moves to each control, a ripple marks each click, and an orange
spotlight with a label points at what matters before and after each action. Intro and outro title cards open and
close it; the outro shows the held-out results and the repo URL.

GIF for the README: `docs/media/demo-960.gif` = steps 6-8 at real speed (24.5 s, 880 px, 4 fps): the CRM outage,
the dead letter and the replay.

Recorded with `scripts/record_demo.py` against the offline demo (`scripts/demo_local.py`, fresh data folder):
recorded model answers, mock HubSpot, CSV sheet. The overlay (cursor, ripples, spotlights, captions, cards) is
`scripts/demo/overlay.js`, injected only by the recording script; the app never loads it. The n8n workflows are not
in the video: it was recorded before the n8n import test of 2026-12-03, whose results are in docs/N8N-IMPORT.md.
A re-recording on the real n8n, HubSpot and Slack accounts needs John's accounts and is not done.

## Timeline, captions and voice-over

The captions below are exactly what the video shows. To add a voice-over, read the right-hand column over the video;
each line fits its slot at a calm pace (about 2.5 words per second).

| Time | Caption on screen | Spotlight labels | Voice-over |
|---|---|---|---|
| 0:00-0:06 | Intro card: "Lead Desk: inbound lead automation" | - | "This is a lead desk for a small solar and heat-pump installer. Leads come in by web form, email and WhatsApp." |
| 0:06-0:14 | Step 1: 40 leads arrive through the web form, the mailbox and WhatsApp | Load 40 demo messages · Every message validated and scored · 14 hot leads | "I load forty synthetic messages. Each one is validated, deduplicated and scored." |
| 0:14-0:23 | Step 2: Each lead gets hot / warm / cold, with the reasons in plain words | Open a hot lead · Why it is hot · Fields checked against the message | "Here is a hot lead: why it is hot, and the fields the model extracted, each one checked against the message." |
| 0:23-0:29 | Step 3: Unclear or suspicious messages go to a person, e.g. a prompt injection | Sent to a person, not to the CRM | "Anything uncertain goes to a person, like this prompt injection." |
| 0:29-0:38 | Step 4: A person approves the reply for a hot lead (signed, single-use token) | Draft written by the model, checked by code · Approve · Reply and follow-ups queued for the mock outbox. Nothing was sent. | "Hot leads get a reply draft. Approving it needs a signed, single-use token, and it only goes to an outbox." |
| 0:38-0:41 | Step 5: Now the CRM goes down: HubSpot answers 503 | Simulate an outage | "Now I break the CRM." |
| 0:41-0:52 | Step 6: A reviewed lead is accepted during the outage: retries with backoff, then it stops | Accept as lead · 4 attempts, then a dead letter | "I accept a lead. The write is retried with backoff, and when it still fails, it stops instead of hammering the CRM..." |
| 0:52-0:59 | Step 7: Nothing fails silently: a dead letter and an alert | Failed write, with its error and payload · Alert raised | "...and it lands in the dead-letter list, with an alert." |
| 0:59-1:07 | Step 8: The CRM is back: one click replays it, and it is written exactly once | End the outage · Replay · replayed | "When the CRM is back, one click replays it. An idempotency ledger makes sure it is written exactly once." |
| 1:07-1:18 | Step 9: Every run and every decision is logged | Who did what, when · Cost per lead in this demo (estimate) | "Every run, every automated action and every human decision is logged, with the estimated cost." |
| 1:18-1:23 | Outro card: "Results on 60 held-out messages" + repo URL | - | "On sixty held-out messages it beats a tuned rules baseline. The code and the evaluation are on GitHub." |

Outro card numbers (from docs/EVAL.md): field extraction accuracy 0.97 vs 0.86, hot / warm / cold accuracy 0.96 vs
0.69, prompt injections stopped 10 / 11 vs 6 / 11, about $0.0004 model cost per lead (live API run, list price).

## How the files were made
```powershell
uv run --project api --with playwright python scripts/record_demo.py demo.webm
ffmpeg -ss 0.6 -i demo.webm -an -c:v libx264 -preset slow -crf 26 -pix_fmt yuv420p -movflags +faststart docs/media/demo.mp4
ffmpeg -ss 42.4 -t 24.5 -i demo.webm -vf "fps=4,scale=880:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=96:stats_mode=diff[p];[b][p]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle" docs/media/demo-960.gif
```
`-ss 0.6` cuts the recorder's first frames, which come at the wrong size. `demo.steps.json` (written next to the
recording) gives each step's start time, used to pick the GIF window.

## Short cut for a freelance profile (`docs/demo/upwork-demo.mp4`)
44 s, 1280x720, silent with captions: leads arrive, the AI scores a hot lead and explains why, the CRM record is
written (HubSpot and the sheet are the built-in stand-ins, said on screen), a prompt injection goes to review, a
person approves the reply and its follow-ups (mock outbox, nothing emailed), then the held-out results card (the
README numbers). Recorded with `scripts/record_upwork_demo.py` on a fresh offline demo; the encode command is in
the script. It does not show real HubSpot, Sheets or Slack screens: that recording needs John's accounts.

