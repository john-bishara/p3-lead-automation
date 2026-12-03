# Demo video: voice-over script

Video: `docs/media/demo.mp4` (65 s, 1280×720, silent, on-screen captions). GIF for the README:
`docs/media/demo-960.gif` (the same recording, 1.6× speed). Recorded with `scripts/record_demo.py` against the
offline demo (`scripts/demo_local.py`, fresh data folder): recorded model answers, mock HubSpot, CSV sheet.
The n8n workflows are not in the video; they have not been imported and tested yet (docs/N8N-IMPORT.md).

To record a voice-over, read the lines below over the video. Each line fits its time slot at a calm pace
(about 2.5 words per second).

| Time | On screen | Voice-over |
|---|---|---|
| 0:00-0:04 | Empty Lead Desk | "This is a lead desk for a small solar and heat-pump installer. Leads come in by web form, email and WhatsApp." |
| 0:04-0:13 | "Load demo inbox": 40 messages arrive, overview tiles fill | "I load forty synthetic messages. Each one is checked, deduplicated and scored hot, warm or cold, with the reasons." |
| 0:13-0:21 | A lead's detail panel | "Here is one lead: the fields the model extracted, each one checked against the message, and why it is hot." |
| 0:21-0:28 | Review queue | "Anything uncertain goes to a person: messages in other languages, missing contact details, prompt injections." |
| 0:28-0:35 | Reply drafts, "Approve to outbox" | "Hot leads get a reply draft. Approving it needs a signed, single-use token, and it only goes to an outbox. Nothing is sent automatically." |
| 0:35-0:38 | "Simulate CRM outage" | "Now I break the CRM: HubSpot answers 503." |
| 0:38-0:45 | Accept a lead from the review queue | "I accept a lead. The write is retried with backoff, and when it still fails it does not disappear..." |
| 0:45-0:49 | Dead letters & alerts | "...it lands in the dead-letter list, with an alert." |
| 0:49-0:54 | "End CRM outage", Replay | "When the CRM is back, one click replays it. An idempotency ledger makes sure it is written exactly once." |
| 0:54-0:58 | Runs | "Every run is logged: channel, outcome, model source, latency and estimated cost." |
| 0:58-1:02 | Audit log | "And every automated action and every human decision is in the audit log." |
| 1:02-1:05 | Closing caption | "The code, the evaluation and the n8n workflows are on GitHub." |

## How the files were made
```powershell
uv run --project api --with playwright python scripts/record_demo.py demo.webm
ffmpeg -i demo.webm -an -c:v libx264 -preset slow -crf 26 -pix_fmt yuv420p -movflags +faststart docs/media/demo.mp4
ffmpeg -i demo.webm -vf "setpts=PTS/1.6,fps=3,scale=880:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=32[p];[b][p]paletteuse=dither=none:diff_mode=rectangle" docs/media/demo-960.gif
```
