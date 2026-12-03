// Sign out: drop the session cookie (the token also expires on its own after 8 hours).
import { NextResponse } from "next/server";
import { SESSION_COOKIE } from "@/lib/proxy-guard";

export async function POST(): Promise<NextResponse> {
  const res = NextResponse.json({ ok: true });
  res.cookies.set(SESSION_COOKIE, "", { httpOnly: true, sameSite: "strict", path: "/", maxAge: 0 });
  return res;
}
