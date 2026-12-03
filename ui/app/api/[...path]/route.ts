// Server-side proxy: /api/* on the UI -> the FastAPI backend. The target host comes from API_URL (never from the
// request); paths are restricted to a safe character set; state-changing requests must be same-origin JSON.
import { NextRequest, NextResponse } from "next/server";
import { ALLOWED_HOSTS, FORWARDED_HEADERS, isSafePath, postRefusal, reviewerAuthHeader } from "@/lib/proxy-guard";

function apiBase(): string {
  return process.env.API_URL ?? "http://127.0.0.1:8004";
}

function refuse(detail: string, status: number): NextResponse {
  return NextResponse.json({ detail }, { status });
}

async function proxy(req: NextRequest, ctx: { params: Promise<{ path: string[] }> }): Promise<NextResponse> {
  if (!ALLOWED_HOSTS.has(req.headers.get("host") ?? "")) return refuse("invalid host header", 400);
  if (req.method === "POST") {
    const why = postRefusal({
      origin: req.headers.get("origin"),
      site: req.headers.get("sec-fetch-site"),
      contentType: req.headers.get("content-type") ?? "",
    });
    if (why) return refuse(why, why.startsWith("content-type") ? 415 : 403);
  }
  const { path } = await ctx.params;
  const joined = path.join("/");
  if (!isSafePath(joined)) return refuse("invalid path", 400);
  const headers = new Headers({ "content-type": "application/json" });
  for (const h of FORWARDED_HEADERS) {
    const v = req.headers.get(h);
    if (v) headers.set(h, v.slice(0, 60));
  }
  // Approval tokens need the reviewer key. It lives in the UI server's environment, never in the browser.
  const auth = reviewerAuthHeader(joined, req.method, process.env.LEAD_AGENT_REVIEWER_KEY ?? "demo-reviewer-key-change-me");
  if (auth) headers.set("authorization", auth);
  const init: RequestInit = { method: req.method, headers, cache: "no-store", redirect: "manual" };
  if (req.method === "POST") init.body = await req.text();
  const query = req.nextUrl.search;
  try {
    const upstream = await fetch(`${apiBase()}/api/${joined}${query}`, init);
    return new NextResponse(await upstream.text(), {
      status: upstream.status,
      headers: { "content-type": upstream.headers.get("content-type") ?? "application/json" },
    });
  } catch {
    return refuse("API unreachable", 502);
  }
}

export { proxy as GET, proxy as POST };
