"""Silent, captioned demo walkthrough of the Lead Desk UI, recorded with Playwright (uses the installed Edge).

Start the app on a fresh data folder first (`uv run --project api python scripts/demo_local.py`), then:

    uv run --project api --with playwright python scripts/record_demo.py demo.webm

The cursor, click ripples, highlights, step captions and title cards come from scripts/demo/overlay.js, which only
this script injects; the app never loads it. Next to the video it writes <name>.steps.json (when each step starts),
used to cut the README GIF. docs/media/demo.mp4 and demo-960.gif are made from the recording with ffmpeg
(commands in docs/DEMO_SCRIPT.md).
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import Locator, Page, sync_playwright

URL = "http://127.0.0.1:3004/"
OVERLAY = (Path(__file__).parent / "demo" / "overlay.js").read_text(encoding="utf-8")
REPO = "github.com/john-bishara/p3-lead-automation"


class Demo:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.pos = (640.0, 360.0)
        self.t0 = time.monotonic()
        self.steps: list[dict[str, Any]] = []

    def js(self, expr: str, arg: Any = None) -> Any:
        return self.page.evaluate(f"(a) => window.__demo.{expr}", arg)

    def caption(self, step: int | None, text: str) -> None:
        self.steps.append({"step": step, "text": text, "t": round(time.monotonic() - self.t0, 2)})
        self.js("caption(a[0], a[1])", [step, text])

    def card(self, title: str, subtitle: str = "", items: list[list[str]] | None = None, url: str = "") -> None:
        self.js("card(a[0], a[1], a[2], a[3])", [title, subtitle, items or [], url])

    def move(self, target: Locator, ms: int = 550) -> tuple[float, float]:
        box = target.bounding_box()
        assert box, "target not visible"
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        n = max(8, ms // 20)
        x0, y0 = self.pos
        for i in range(1, n + 1):
            f = i / n
            f = f * f * (3 - 2 * f)  # ease in-out
            self.page.mouse.move(x0 + (x - x0) * f, y0 + (y - y0) * f)
            time.sleep(ms / 1000 / n)
        self.pos = (x, y)
        return x, y

    def highlight(self, target: Locator, label: str = "", hold: float = 1.2) -> None:
        target.scroll_into_view_if_needed()
        box = target.bounding_box()
        assert box, "target not visible"
        self.js("highlight(a[0], a[1])", [box, label])
        time.sleep(hold)

    def clear(self) -> None:
        self.js("clearHighlight()")

    def click(self, target: Locator, label: str = "", hold: float = 1.0) -> None:
        self.highlight(target, label, hold=0.2)
        x, y = self.move(target)
        time.sleep(max(0.0, hold - 0.2))
        self.js("ripple(a[0], a[1])", [x, y])
        target.click()
        time.sleep(0.25)
        self.clear()

    def tab(self, name: str) -> None:
        self.click(self.page.get_by_role("navigation", name="Sections").get_by_role("button", name=name), hold=0.5)
        time.sleep(0.6)


def record(out: Path) -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="msedge", headless=True)
        ctx = browser.new_context(viewport={"width": 1280, "height": 720}, record_video_dir=str(out.parent),
                                  record_video_size={"width": 1280, "height": 720})
        ctx.add_init_script(OVERLAY)
        # sign in before the recording's first page (the login page itself is not part of the demo)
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
        # The recorder needs a moment to settle (its first frames come at the wrong size); those frames are cut
        # in post-processing (see docs/DEMO_SCRIPT.md), so show the intro card already during the warm-up.
        d.card("Lead Desk: inbound lead automation",
               "Leads from web form, email and WhatsApp are checked, scored and routed. Nothing is sent without "
               "a person's approval, and nothing gets lost without a person seeing it.", url="Synthetic demo data · offline mode")
        time.sleep(2.0 + 4.0)
        d.card("")

        d.caption(1, "40 leads arrive through the web form, the mailbox and WhatsApp")
        d.click(page.get_by_role("button", name="Load demo inbox"), "Load 40 demo messages")
        page.get_by_role("status").wait_for(timeout=120000)
        time.sleep(1.0)
        d.highlight(overview, "Every message validated and scored", hold=2.4)
        d.highlight(tile.nth(1), "14 hot leads", hold=2.0)
        d.clear()

        d.caption(2, "Each lead gets hot / warm / cold, with the reasons in plain words")
        hot_row = page.locator("table tbody tr").filter(has_text="hot").first
        d.click(hot_row.get_by_role("button").first, "Open a hot lead")
        dialog = page.get_by_role("dialog", name="Lead detail")
        dialog.wait_for()
        time.sleep(0.6)
        d.highlight(dialog.get_by_text("Why:").first, "Why it is hot", hold=2.6)
        d.highlight(dialog.locator("dl").first, "Fields checked against the message", hold=2.4)
        d.clear()
        d.click(dialog.get_by_role("button", name="Close").first, hold=0.4)

        d.caption(3, "Unclear or suspicious messages go to a person, e.g. a prompt injection")
        d.tab("Review queue")
        injection = page.get_by_text("possible prompt injection").first
        target = injection if injection.count() else page.locator("main li").first
        d.highlight(target, "Sent to a person, not to the CRM", hold=3.0)
        d.clear()

        d.caption(4, "A person approves the reply for a hot lead (signed, single-use token)")
        d.tab("Reply drafts")
        draft = page.locator("main li").filter(has=page.get_by_role("button", name="Approve reply + follow-ups")).first
        d.highlight(draft.locator("pre").first, "Draft written by the model, checked by code", hold=2.2)
        d.click(draft.get_by_role("button", name="Approve reply + follow-ups"), "Approve")
        notice = page.get_by_role("status")
        notice.wait_for()
        d.highlight(notice, "Reply and follow-ups queued for the mock outbox. Nothing was sent.", hold=2.6)
        d.clear()

        d.caption(5, "Now the CRM goes down: HubSpot answers 503")
        d.click(page.get_by_role("button", name="Simulate CRM outage"), "Simulate an outage", hold=1.2)
        time.sleep(1.2)

        d.caption(6, "A reviewed lead is accepted during the outage: retries with backoff, then it stops")
        d.tab("Review queue")
        accept = page.get_by_role("button", name="Accept as lead").and_(page.locator(":enabled")).first
        d.click(accept, "Accept as lead")
        page.get_by_role("status").filter(has_text="write failed").wait_for(timeout=60000)
        d.highlight(page.get_by_role("status"), "4 attempts, then a dead letter", hold=2.6)
        d.clear()

        d.caption(7, "Nothing fails silently: a dead letter and an alert")
        d.tab("Dead letters & alerts")
        d.highlight(page.locator("section").filter(has_text="Dead letters").locator("li").first,
                    "Failed write, with its error and payload", hold=2.4)
        d.highlight(tile.nth(7), "Alert raised", hold=1.6)
        d.clear()

        d.caption(8, "The CRM is back: one click replays it, and it is written exactly once")
        d.click(page.get_by_role("button", name="End CRM outage"), "End the outage", hold=0.8)
        time.sleep(0.8)
        d.click(page.get_by_role("button", name="Replay").first, "Replay", hold=0.8)
        time.sleep(1.0)
        d.highlight(page.locator("section").filter(has_text="Dead letters").locator("li").first,
                    "replayed", hold=2.6)
        d.clear()

        d.caption(9, "Every run and every decision is logged")
        d.tab("Runs")
        time.sleep(1.6)
        d.tab("Audit log")
        d.highlight(page.locator("table tbody tr").first, "Who did what, when", hold=2.4)
        d.clear()
        d.highlight(tile.nth(6), "Cost per lead in this demo (estimate)", hold=2.4)
        d.clear()

        d.caption(None, "")
        d.card("Results on 60 held-out messages",
               "LLM agent vs a tuned rules baseline (synthetic data; same numbers in a live API run)",
               [["0.97 vs 0.86", "field extraction accuracy"],
                ["0.96 vs 0.69", "hot / warm / cold accuracy"],
                ["10 / 11 vs 6 / 11", "prompt injections stopped"],
                ["≈ $0.0004", "model cost per lead (live API run, list price)"]],
               REPO)
        time.sleep(4.5)
        video = page.video
        ctx.close()
        browser.close()
        assert video is not None
        Path(video.path()).replace(out)
        out.with_suffix(".steps.json").write_text(json.dumps(d.steps, indent=1), encoding="utf-8")
        print("saved", out, f"({time.monotonic() - d.t0:.0f} s)")


if __name__ == "__main__":
    record(Path(sys.argv[1]).resolve())
