import { test } from "node:test";
import assert from "node:assert/strict";
import { countBy, eur, ms, needLabel, share, sourceLabel, statusLabel, timelineLabel, usdCents } from "./format.ts";
import { FORWARDED_HEADERS, isSafePath, postRefusal, reviewerAuthHeader } from "./proxy-guard.ts";

test("money and cost formatting never shows NaN", () => {
  assert.equal(eur(25000), "€25.000");
  assert.equal(eur(null), "—");
  assert.equal(eur(Number.NaN), "—");
  assert.equal(usdCents(0.0006), "0.060 ¢");
  assert.equal(usdCents(0.0123), "1.23 ¢");
  assert.equal(usdCents(0), "0 ¢");
  assert.equal(usdCents(undefined), "—");
});

test("durations", () => {
  assert.equal(ms(12.4), "12 ms");
  assert.equal(ms(5300), "5.3 s");
  assert.equal(ms(null), "—");
});

test("labels", () => {
  assert.equal(needLabel("heat_pump"), "Heat pump");
  assert.equal(timelineLabel("1_3_months"), "1–3 months");
  assert.equal(statusLabel("crm_failed"), "CRM failed (dead letter)");
  assert.equal(statusLabel("something_new"), "something new");
  assert.equal(sourceLabel("model (recorded): claude-haiku-5-5"), "Model (recorded)");
  assert.equal(sourceLabel("mock: deterministic rules stand-in"), "Mock (no model)");
  assert.equal(sourceLabel("none: no recorded model answer"), "No model answer");
});

test("countBy and share", () => {
  assert.deepEqual(countBy(["a", "b", "a"], (x) => x), { a: 2, b: 1 });
  assert.equal(share(1, 4), "25%");
  assert.equal(share(1, 0), "0%");
});

test("proxy guard", () => {
  assert.ok(isSafePath("leads/lead-123"));
  assert.ok(!isSafePath("../secrets"));
  assert.ok(!isSafePath("leads?x=1"));
  assert.equal(postRefusal({ origin: "http://localhost:3004", site: "same-origin", contentType: "application/json" }), null);
  assert.equal(postRefusal({ origin: "https://evil.example", site: null, contentType: "application/json" }), "cross-origin request refused");
  assert.equal(postRefusal({ origin: null, site: "cross-site", contentType: "application/json" }), "cross-site request refused");
  assert.equal(postRefusal({ origin: null, site: null, contentType: "text/plain" }), "content-type must be application/json");
});

test("reviewer key is added server-side only for minting an approval token", () => {
  assert.equal(reviewerAuthHeader("drafts/dr_abc123/approval-token", "POST", "k"), "Bearer k");
  assert.equal(reviewerAuthHeader("drafts/dr_abc123/approve", "POST", "k"), null);
  assert.equal(reviewerAuthHeader("drafts/dr_abc123/approval-token", "GET", "k"), null);
  assert.equal(reviewerAuthHeader("drafts/../x/approval-token", "POST", "k"), null);
  assert.equal(reviewerAuthHeader("drafts/dr_abc123/approval-token", "POST", undefined), null);
  assert.ok(!(FORWARDED_HEADERS as readonly string[]).includes("authorization"));
  assert.ok(!(FORWARDED_HEADERS as readonly string[]).includes("x-human-click"));
});
