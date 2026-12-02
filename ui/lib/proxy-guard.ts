// Pure checks used by the /api proxy route (unit-tested with node --test).
export const SAFE_PATH = /^[A-Za-z0-9_\-/]{1,200}$/;
export const ALLOWED_HOSTS = new Set(["localhost:3004", "127.0.0.1:3004", "ui:3004"]);
export const ALLOWED_ORIGINS = new Set(["http://localhost:3004", "http://127.0.0.1:3004"]);

// Headers the browser may pass through to the API (everything else is dropped).
export const FORWARDED_HEADERS = ["x-reviewer", "x-human-click"] as const;

export function isSafePath(path: string): boolean {
  return SAFE_PATH.test(path) && !path.includes("..");
}

export function postRefusal(headers: { origin: string | null; site: string | null; contentType: string }): string | null {
  if (headers.origin !== null && !ALLOWED_ORIGINS.has(headers.origin)) return "cross-origin request refused";
  if (headers.site !== null && headers.site !== "same-origin" && headers.site !== "none") return "cross-site request refused";
  if (!headers.contentType.startsWith("application/json")) return "content-type must be application/json";
  return null;
}
