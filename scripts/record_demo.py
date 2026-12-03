"""Silent 65-second demo walkthrough of the Lead Desk UI, recorded with Playwright (uses the installed Edge).

Start the app on a fresh data folder first (`uv run --project api python scripts/demo_local.py`), then:

    uv run --project api --with playwright python scripts/record_demo.py demo.webm

The captions and the red cursor dot are drawn by this script, not by the app. docs/media/demo.mp4 and
docs/media/demo-960.gif were made from the recording with ffmpeg (see docs/DEMO_SCRIPT.md).
"""

import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

OUT = Path(sys.argv[1])
URL = "http://127.0.0.1:3004/"

OVERLAY = """
(() => {
  const add = () => {
    if (document.getElementById('demo-cursor')) return;
    const c = document.createElement('div'); c.id = 'demo-cursor';
    Object.assign(c.style, {position:'fixed', width:'18px', height:'18px', borderRadius:'50%', background:'rgba(220,38,38,.55)',
      border:'2px solid #fff', zIndex:99999, pointerEvents:'none', transform:'translate(-50%,-50%)', left:'-50px', top:'-50px',
      transition:'left .25s, top .25s'});
    document.body.appendChild(c);
    document.addEventListener('mousemove', e => { c.style.left = e.clientX + 'px'; c.style.top = e.clientY + 'px'; });
    const cap = document.createElement('div'); cap.id = 'demo-caption';
    Object.assign(cap.style, {position:'fixed', left:'50%', bottom:'22px', transform:'translateX(-50%)', maxWidth:'1100px',
      background:'rgba(17,24,39,.88)', color:'#fff', font:'600 19px system-ui, sans-serif', padding:'10px 18px',
      borderRadius:'10px', zIndex:99998, pointerEvents:'none', textAlign:'center'});
    document.body.appendChild(cap);
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', add); else add();
})();
"""

def caption(page, text, hold=0.0):
    page.evaluate("t => { const c = document.getElementById('demo-caption'); if (c) { c.textContent = t; c.style.display = t ? 'block' : 'none'; } }", text)
    if hold: time.sleep(hold)

def tab(page, label):
    page.get_by_role("navigation", name="Sections").get_by_role("button", name=label).click()
    time.sleep(0.6)

with sync_playwright() as p:
    browser = p.chromium.launch(channel="msedge", headless=True)
    ctx = browser.new_context(viewport={"width": 1280, "height": 720}, record_video_dir=str(OUT.parent),
                              record_video_size={"width": 1280, "height": 720}, device_scale_factor=1)
    ctx.add_init_script(OVERLAY)
    page = ctx.new_page()
    page.goto(URL); page.wait_for_load_state("networkidle")
    caption(page, "Lead Desk: inbound leads from web form, email and WhatsApp (synthetic demo data)", 3.5)

    caption(page, "Load 40 messages through all three channels: validated, deduplicated, scored")
    page.get_by_role("button", name="Load demo inbox").click()
    page.get_by_role("status").wait_for(timeout=120000)
    time.sleep(3)
    page.mouse.wheel(0, 350); time.sleep(2.5); page.mouse.wheel(0, -350); time.sleep(1)

    caption(page, "Each lead: extracted fields, hot / warm / cold with the reasons")
    page.locator("table button").first.click()
    page.get_by_role("dialog", name="Lead detail").wait_for()
    time.sleep(2.5)
    page.get_by_role("dialog").locator("aside").evaluate("el => el.scrollBy({top: 400, behavior: 'smooth'})"); time.sleep(3)
    page.get_by_role("dialog").get_by_role("button", name="Close").first.click(); time.sleep(0.8)

    caption(page, "Review queue: spam look-alikes, prompt injections, missing contact details go to a person")
    tab(page, "Review queue"); time.sleep(2.5)
    page.mouse.wheel(0, 300); time.sleep(2.5); page.mouse.wheel(0, -300); time.sleep(0.5)

    caption(page, "Hot leads get a reply draft. A signed, single-use token approves it to the outbox; nothing is sent")
    tab(page, "Reply drafts"); time.sleep(2.5)
    page.get_by_role("button", name="Approve to outbox").first.click()
    time.sleep(3.5)

    caption(page, "Simulate a CRM outage: HubSpot answers 503")
    page.get_by_role("button", name="Simulate CRM outage").click(); time.sleep(2.5)
    caption(page, "Accept a reviewed lead: the write is retried with backoff, then lands in the dead-letter list")
    tab(page, "Review queue")
    accept = page.get_by_role("button", name="Accept as lead").and_(page.locator(":enabled")).first
    accept.click()
    page.wait_for_timeout(6000)

    caption(page, "Nothing fails silently: dead letter + alert")
    tab(page, "Dead letters & alerts"); time.sleep(3.5)
    caption(page, "Outage over: replay the dead letter through the same idempotency ledger")
    page.get_by_role("button", name="End CRM outage").click(); time.sleep(1.5)
    page.get_by_role("button", name="Replay").first.click(); time.sleep(3.5)

    caption(page, "Every run is logged: channel, outcome, model source, latency, estimated cost")
    tab(page, "Runs"); time.sleep(3.5)
    caption(page, "Audit log of every automated action and every human decision")
    tab(page, "Audit log"); time.sleep(3.5)
    caption(page, "Code, evaluation and n8n workflows: github.com/john-bishara/p3-lead-automation", 3.5)
    video = page.video
    ctx.close(); browser.close()
    Path(video.path()).replace(OUT)
    print("saved", OUT)
