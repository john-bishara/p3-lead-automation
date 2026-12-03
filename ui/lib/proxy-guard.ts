// Pure checks used by the /api proxy route (unit-tested with node --test).
export const SAFE_PATH = /^[A-Za-z0-9_\-/]{1,200}$/;
export const ALLOWED_HOSTS = new Set(["localhost:3004", "127.0.0.1:3004", "ui:3004"]);
export const ALLOWED_ORIGINS = new Set(["http://localhost:3004", "http://127.0.0.1:3004"]);

// No browser header is passed through to the API (any Authorization or x-reviewer header is dropped). Who the
// caller is comes only from the httpOnly session cookie the login route sets.
export const FORWARDED_HEADERS = [] as const;

export const SESSION_COOKIE = "ld_session";
const SESSION_TOKEN = /^s1\.[A-Za-z0-9_-]{1,400}\.[A-Za-z0-9_-]{20,100}$/;

// The Authorization header for the API, built from the session cookie (null if there is none or it is malformed).
export function sessionAuthHeader(cookie: string | undefined): string | null {
  return cookie && SESSION_TOKEN.test(cookie) ? `Session ${cookie}` : null;
}

export function isSafePath(path: string): boolean {
  return SAFE_PATH.test(path) && !path.includes("..");
}

export function postRefusal(headers: { origin: string | null; site: string | null; contentType: string }): string | null {
  if (headers.origin !== null && !ALLOWED_ORIGINS.has(headers.origin)) return "cross-origin request refused";
  if (headers.site !== null && headers.site !== "same-origin" && headers.site !== "none") return "cross-site request refused";
  if (!headers.contentType.startsWith("application/json")) return "content-type must be application/json";
  return null;
}

// The session cookie gets the Secure flag when the browser reached us over HTTPS, also behind a TLS proxy that
// forwards plain HTTP (it says so in x-forwarded-proto). A caller who fakes the header only breaks its own cookie.
export function wantsSecureCookie(protocol: string, forwardedProto: string | null): boolean {
  return protocol === "https:" || (forwardedProto ?? "").split(",")[0].trim().toLowerCase() === "https";
}
