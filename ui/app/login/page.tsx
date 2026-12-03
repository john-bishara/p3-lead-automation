"use client";

import { useState } from "react";
import { api, ApiError } from "@/lib/api";

export default function Login() {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api.login(username, password);
      window.location.href = "/";
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "sign-in failed");
      setBusy(false);
    }
  }

  return (
    <main className="mx-auto flex min-h-screen max-w-sm flex-col justify-center px-4">
      <p className="text-xs font-semibold uppercase tracking-widest text-accent">Sonnenfeld Energietechnik · demo</p>
      <h1 className="mb-1 text-2xl font-bold">Lead Desk</h1>
      <p className="mb-5 text-sm text-muted">Sign in to see leads and act on them. Every action is logged under your name.</p>
      <form onSubmit={submit} className="space-y-3 rounded-lg border border-line bg-panel p-4">
        <label className="block text-sm font-medium">
          User name
          <input
            name="username"
            autoComplete="username"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            className="mt-1 w-full rounded border border-line bg-paper px-2 py-1.5"
            required
          />
        </label>
        <label className="block text-sm font-medium">
          Password
          <input
            name="password"
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            className="mt-1 w-full rounded border border-line bg-paper px-2 py-1.5"
            required
          />
        </label>
        {error ? <p className="text-sm text-alert">{error}</p> : null}
        <button
          type="submit"
          disabled={busy}
          className="w-full rounded border border-accent bg-accent px-3 py-2 text-sm font-semibold text-white hover:bg-accent-dark disabled:opacity-50"
        >
          {busy ? "Signing in…" : "Sign in"}
        </button>
      </form>
      <p className="mt-3 text-xs text-muted">
        Offline demo: user <code>demo</code>, password <code>demo-password-change-me</code>. A live setup refuses this
        account and needs LEAD_AGENT_USERS.
      </p>
    </main>
  );
}
