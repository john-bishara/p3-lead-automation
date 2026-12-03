import { test } from "node:test";
import assert from "node:assert/strict";
import { countBy, eur, ms, needLabel, share, sourceLabel, statusLabel, timelineLabel, usdCents } from "./format.ts";
import { FORWARDED_HEADERS, isSafePath, postRefusal, sessionAuthHeader, wantsSecureCookie } from "./proxy-guard.ts";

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

test("the API sees who is signed in only through the httpOnly session cookie", () => {
  const tok = "s1.eyJ1IjoiZGVtbyJ9.abcdefghijklmnopqrstuvwxyz012345";
  assert.equal(sessionAuthHeader(tok), `Session ${tok}`);
  assert.equal(sessionAuthHeader(undefined), null);
  assert.equal(sessionAuthHeader(""), null);
  assert.equal(sessionAuthHeader("Bearer demo-reviewer-key-change-me"), null); // never a service key from a cookie
  assert.equal(sessionAuthHeader(tok + "\r\nx-evil: 1"), null); // no header injection
  // nothing the browser sends is passed through: not Authorization, not the old x-reviewer or X-Human-Click
  assert.equal(FORWARDED_HEADERS.length, 0);
});

test("the session cookie is Secure over HTTPS, also behind a TLS proxy", () => {
  assert.ok(wantsSecureCookie("https:", null));
  assert.ok(wantsSecureCookie("http:", "https"));
  assert.ok(wantsSecureCookie("http:", "HTTPS, http"));
  assert.ok(!wantsSecureCookie("http:", null));
  assert.ok(!wantsSecureCookie("http:", "http"));
});
