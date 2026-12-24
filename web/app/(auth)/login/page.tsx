"use client";

import { useEffect, useState } from "react";
import Link from "next/link";

export default function LoginPage() {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  // Coming back to this page restores it from the back-forward cache with
  // the button still "Signing in…"; clear that.
  useEffect(() => {
    function onShow(e: PageTransitionEvent) {
      if (e.persisted) setBusy(false);
    }
    window.addEventListener("pageshow", onShow);
    return () => window.removeEventListener("pageshow", onShow);
  }, []);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setError(null);
    setBusy(true);
    try {
      const r = await fetch(`/api/auth/login`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ email, password }),
        credentials: "include",
      });
      if (!r.ok) {
        setError(
          r.status === 401
            ? "Email or password is incorrect."
            : `Sign-in failed (HTTP ${r.status}). Try again in a minute.`,
        );
        setBusy(false);
        return;
      }
      const me = await r.json();
      // Stay in the signing-in state until the next page replaces this
      // one (ownchart#135). A full navigation also drops any client
      // state from before sign-in; the (app) loading screen shows while
      // the server renders.
      window.location.assign(me.phi_consent_granted ? "/dashboard" : "/consent");
    } catch {
      setError("Couldn't reach the server. Check your connection and try again.");
      setBusy(false);
    }
  }

  return (
    <main id="main-content" tabIndex={-1} className="mx-auto flex min-h-screen max-w-sm flex-col justify-center px-6">
      <h1 className="font-serif text-3xl">OwnChart</h1>
      <p className="mt-2 text-sm text-muted">
        Patient-owned longitudinal health intelligence.
      </p>

      <form onSubmit={submit} className="mt-10 flex flex-col gap-3">
        <label className="text-sm">
          Email
          <input
            type="email"
            required
            autoComplete="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            className="mt-1 w-full rounded-lg border border-muted/30 bg-surface px-3 py-2"
          />
        </label>
        <label className="text-sm">
          Password
          <input
            type="password"
            required
            autoComplete="current-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            className="mt-1 w-full rounded-lg border border-muted/30 bg-surface px-3 py-2"
          />
        </label>

        {error && (
          <p role="alert" className="text-sm text-caution">
            {error}
          </p>
        )}

        <button
          type="submit"
          disabled={busy}
          aria-busy={busy}
          className="mt-2 rounded-lg bg-accent px-4 py-2 text-surface disabled:opacity-50"
        >
          {busy ? "Signing in…" : "Sign in"}
        </button>
      </form>

      <p className="mt-4 text-sm text-muted">
        <Link
          href="/forgot-password"
          className="underline-offset-4 hover:underline"
        >
          Forgot your password?
        </Link>
      </p>

      <p className="mt-8 text-sm text-muted">
        Setting up this server?{" "}
        <Link href="/setup" className="underline-offset-4 hover:underline">
          Create the owner account
        </Link>
        .
      </p>
    </main>
  );
}
