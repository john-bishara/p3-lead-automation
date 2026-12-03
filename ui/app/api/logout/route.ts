// Sign out: same host and origin checks as every other POST, tell the API (it records the sign-out in the audit
// trail), then drop the session cookie. The token also expires on its own after 8 hours.
import { NextRequest, NextResponse } from "next/server";
import { ALLOWED_HOSTS, SESSION_COOKIE, postRefusal, sessionAuthHeader } from "@/lib/proxy-guard";

export async function POST(req: NextRequest): Promise<NextResponse> {
  if (!ALLOWED_HOSTS.has(req.headers.get("host") ?? "")) return NextResponse.json({ detail: "invalid host header" }, { status: 400 });
  const why = postRefusal({
    origin: req.headers.get("origin"),
    site: req.headers.get("sec-fetch-site"),
    contentType: req.headers.get("content-type") ?? "",
  });
  if (why) return NextResponse.json({ detail: why }, { status: why.startsWith("content-type") ? 415 : 403 });
  const auth = sessionAuthHeader(req.cookies.get(SESSION_COOKIE)?.value);
  if (auth) {
    try {
      await fetch(`${process.env.API_URL ?? "http://127.0.0.1:8004"}/api/logout`, {
        method: "POST",
        headers: { "content-type": "application/json", authorization: auth },
        body: "{}",
        cache: "no-store",
        redirect: "manual",
        signal: AbortSignal.timeout(5000),
      });
    } catch {
      // the API is down: the cookie is still dropped, only the audit row is missing
    }
  }
  const res = NextResponse.json({ ok: true });
  res.cookies.set(SESSION_COOKIE, "", { httpOnly: true, sameSite: "strict", path: "/", maxAge: 0 });
  return res;
}
