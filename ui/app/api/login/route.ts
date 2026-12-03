// Sign in: the user name and password go to the API; the session token it returns is stored in an httpOnly,
// SameSite=Strict cookie and never handed to the page's script.
import { NextRequest, NextResponse } from "next/server";
import { ALLOWED_HOSTS, SESSION_COOKIE, postRefusal, wantsSecureCookie } from "@/lib/proxy-guard";

export async function POST(req: NextRequest): Promise<NextResponse> {
  if (!ALLOWED_HOSTS.has(req.headers.get("host") ?? "")) return NextResponse.json({ detail: "invalid host header" }, { status: 400 });
  const why = postRefusal({
    origin: req.headers.get("origin"),
    site: req.headers.get("sec-fetch-site"),
    contentType: req.headers.get("content-type") ?? "",
  });
  if (why) return NextResponse.json({ detail: why }, { status: why.startsWith("content-type") ? 415 : 403 });
  let upstream: Response;
  try {
    upstream = await fetch(`${process.env.API_URL ?? "http://127.0.0.1:8004"}/api/login`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: await req.text(),
      cache: "no-store",
      redirect: "manual",
    });
  } catch {
    return NextResponse.json({ detail: "API unreachable" }, { status: 502 });
  }
  const data = await upstream.json().catch(() => ({}));
  if (!upstream.ok) {
    const headers: Record<string, string> = {};
    const retry = upstream.headers.get("retry-after");
    if (retry) headers["retry-after"] = retry;
    return NextResponse.json({ detail: data.detail ?? "sign-in failed" }, { status: upstream.status, headers });
  }
  const res = NextResponse.json({ user: data.user, role: data.role });
  res.cookies.set(SESSION_COOKIE, data.token, {
    httpOnly: true,
    sameSite: "strict",
    secure: wantsSecureCookie(req.nextUrl.protocol, req.headers.get("x-forwarded-proto")),
    path: "/",
    expires: new Date(data.expires_at),
  });
  return res;
}
