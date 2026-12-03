"""Short (under 60 s) captioned demo for a freelance profile: a lead arrives, the AI scores it, the CRM record is
written, a person approves the reply. Same app, data and overlay as scripts/record_demo.py (the full walkthrough).

Start the app on a fresh data folder first (`uv run --project api python scripts/demo_local.py`), then:

    uv run --project api --with playwright python scripts/record_upwork_demo.py upwork.webm
    ffmpeg -ss 0.6 -i upwork.webm -an -c:v libx264 -preset slow -crf 23 -pix_fmt yuv420p -movflags +faststart \
        docs/demo/upwork-demo.mp4

Offline demo: the model answers are recorded real answers; HubSpot, the Google Sheet and the alert channel are
the built-in stand-ins, and the video says so on screen.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright
from record_demo import OVERLAY, REPO, URL, Demo


def record(out: Path) -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="msedge", headless=True)
        ctx = browser.new_context(viewport={"width": 1280, "height": 720}, record_video_dir=str(out.parent),
                                  record_video_size={"width": 1280, "height": 720})
        ctx.add_init_script(OVERLAY)
        login = ctx.request.post(URL + "api/login", headers={"origin": URL.rstrip("/")},
                                 data={"username": "demo", "password": "demo-password-change-me"})
        assert login.ok, login.text()
        page = ctx.new_page()
        page.goto(URL)
        page.wait_for_load_state("networkidle")
        d = Demo(page)
        overview = page.get_by_role("region", name="Overview")
        tile = overview.locator(":scope > *")

        d.caption(None, "")
        d.card("Inbound lead automation",
               "A lead comes in, the AI scores it, the CRM record is written, and a person approves the reply.",
               url="Synthetic demo data · offline mode: HubSpot, Sheets and alerts are simulated")
        time.sleep(1.0 + 4.0)
        d.card("")

        d.caption(1, "Leads arrive by web form, email and WhatsApp")
        d.click(page.get_by_role("button", name="Load demo inbox"), "Load 40 demo messages", hold=0.8)
        page.get_by_role("status").wait_for(timeout=120000)
        time.sleep(0.6)
        d.highlight(tile.nth(1), "Hot leads, found by the AI", hold=2.2)
        d.clear()

        d.caption(2, "The AI scores each lead hot / warm / cold and explains why")
        hot_row = page.locator("table tbody tr").filter(has_text="hot").first
        d.click(hot_row.get_by_role("button").first, "Open a hot lead", hold=0.6)
        dialog = page.get_by_role("dialog", name="Lead detail")
        dialog.wait_for()
        lead_name = dialog.get_by_role("heading").first.inner_text().strip()  # approve this lead's reply later
        time.sleep(0.4)
        d.highlight(dialog.get_by_text("Why:").first, "Why it is hot", hold=2.4)
        d.highlight(dialog.locator("dl").first, "Name, contact, need, budget, timeline: checked against the text",
                    hold=2.6)
        d.clear()

        d.caption(3, "The CRM record is written: HubSpot contact and Google Sheets row (simulated here)")
        status = dialog.get_by_text("In CRM").first
        d.highlight(status if status.count() else dialog.locator("dl").first, "Written once, with retries", hold=2.4)
        fit = dialog.get_by_text("Owner:").first
        if fit.count():
            d.highlight(fit, "Fit score and an owner by territory", hold=2.2)
        d.clear()
        d.click(dialog.get_by_role("button", name="Close").first, hold=0.3)

        d.caption(4, "Unclear or suspicious messages go to a person, not to the CRM")
        d.tab("Review queue")
        injection = page.get_by_text("possible prompt injection").first
        d.highlight(injection if injection.count() else page.locator("main li").first,
                    "A prompt injection, stopped", hold=2.4)
        d.clear()

        d.caption(5, "A person approves the reply; up to 3 follow-ups stop when the lead answers")
        d.tab("Reply drafts")
        button = page.get_by_role("button", name="Approve reply + follow-ups")
        draft = page.locator("main li").filter(has=button).filter(has_text=lead_name).first
        d.highlight(draft.locator("pre").first, "Reply drafted by the AI, checked by code", hold=2.2)
        d.click(draft.get_by_role("button", name="Approve reply + follow-ups"), "Approve", hold=0.6)
        notice = page.get_by_role("status")
        notice.wait_for()
        d.highlight(notice, "Queued for the mock outbox: nothing was emailed", hold=2.6)
        d.clear()

        d.caption(None, "")
        d.card("Results on 60 held-out messages",
               "AI agent vs a tuned rules baseline (synthetic data; same numbers in a live API run)",
               [["0.97 vs 0.86", "field extraction accuracy"],
                ["0.96 vs 0.69", "hot / warm / cold accuracy"],
                ["10 / 11 vs 6 / 11", "prompt injections stopped"],
                ["≈ $0.0004", "model cost per lead (live API run, list price)"]],
               REPO)
        time.sleep(5.0)
        video = page.video
        ctx.close()
        browser.close()
        assert video is not None
        Path(video.path()).replace(out)
        print("saved", out, f"({time.monotonic() - d.t0:.0f} s)")


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).parent))
    record(Path(sys.argv[1]).resolve())
