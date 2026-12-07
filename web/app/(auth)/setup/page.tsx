"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";
import Link from "next/link";
import { errorDetail } from "@/lib/errors";

// The API's own `detail.message` for 422/429 is plain text written for
// users (password policy, rate limit). Show it as React text only, and
// fall back to our own copy if it is missing or looks like something
// else (a long dump or markup). For 429 with a Retry-After header, our
// copy names the wait time instead.
function plainMessage(detail: string): string | null {
  const text = detail.trim();
  if (!text || text.length > 300 || /[<>]/.test(text)) return null;
  return text;
}

function rateLimitMessage(detail: string, retryAfter: string | null): string {
  const seconds = retryAfter && /^\d+$/.test(retryAfter) ? Number(retryAfter) : NaN;
  if (!Number.isFinite(seconds) || seconds <= 0) {
    return plainMessage(detail) ?? "Too many attempts. Wait a few minutes and try again.";
  }
  const minutes = Math.ceil(seconds / 60);
  const wait =
    seconds < 60
      ? `${seconds} second${seconds === 1 ? "" : "s"}`
      : `${minutes} minute${minutes === 1 ? "" : "s"}`;
  return `Too many attempts. Try again in about ${wait}.`;
}

/**
 * First-owner bootstrap (P0-1 release review).
 *
 * Creating the instance owner requires the one-time **setup token** minted
 * at API startup — logged once to the api container log and written to
 * `data/setup_token`. This page is useless without that token, so linking
 * to it from the login page is not an attack surface: the register call it
 * makes is gated server-side by the token + a Postgres advisory lock.
 */
export default function SetupPage() {
  const router = useRouter();
  const [token, setToken] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setError(null);
    setBusy(true);
    try {
      const r = await fetch(`/api/auth/register`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ email, password, setup_token: token.trim() }),
        credentials: "include",
      });
      if (!r.ok) {
        let code: string | undefined;
        let detail = "";
        try {
          const body: unknown = await r.json();
          detail = errorDetail(body);
          const d = (body as { detail?: unknown } | null)?.detail;
          if (d && typeof d === "object" && !Array.isArray(d)) {
            const c = (d as { code?: unknown }).code;
            code = typeof c === "string" ? c : undefined;
          }
        } catch {
          /* non-JSON body: never show it */
        }
        if (code === "setup_token_required" || code === "setup_token_invalid") {
          setError(
            "That setup token isn’t valid. Find it in the API startup log " +
              "(docker compose logs api | grep setup_token) or in " +
              "data/setup_token, then try again.",
          );
        } else if (r.status === 403) {
          setError(
            "This server already has an owner. Use Sign in instead.",
          );
        } else if (r.status === 429) {
          setError(rateLimitMessage(detail, r.headers.get("retry-after")));
        } else if (r.status === 422) {
          setError(
            plainMessage(detail) ??
              "Check the email address and use a password of at least 8 characters.",
          );
        } else {
          setError("Something went wrong.");
        }
        return;
      }
      const me = await r.json();
      router.replace(me.phi_consent_granted ? "/dashboard" : "/consent");
    } finally {
      setBusy(false);
    }
  }

  return (
    <main id="main-content" tabIndex={-1} className="mx-auto flex min-h-screen max-w-sm flex-col justify-center px-6">
      <h1 className="font-serif text-3xl">Set up OwnChart</h1>
      <p className="mt-2 text-sm text-muted">
        Create the owner account for this instance. This runs once, on a
        fresh install.
      </p>

      <form onSubmit={submit} className="mt-10 flex flex-col gap-3">
        <label className="text-sm">
          Setup token
          <input
            type="text"
            required
            autoComplete="off"
            autoCapitalize="none"
            spellCheck={false}
            value={token}
            onChange={(e) => setToken(e.target.value)}
            className="mt-1 w-full rounded-lg border border-muted/30 bg-surface px-3 py-2 font-mono text-xs"
          />
          <span className="mt-1 block text-xs text-muted">
            From the API startup log (<code>docker compose logs api | grep
            setup_token</code>) or <code>data/setup_token</code>.
          </span>
        </label>
        <label className="text-sm">
          Owner email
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
            autoComplete="new-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            className="mt-1 w-full rounded-lg border border-muted/30 bg-surface px-3 py-2"
          />
        </label>

        {error && <p className="text-sm text-caution">{error}</p>}

        <button
          type="submit"
          disabled={busy}
          className="mt-2 rounded-lg bg-accent px-4 py-2 text-surface disabled:opacity-50"
        >
          {busy ? "…" : "Create owner account"}
        </button>
      </form>

      <p className="mt-8 text-sm text-muted">
        Already have an account?{" "}
        <Link href="/login" className="underline-offset-4 hover:underline">
          Sign in
        </Link>
        .
      </p>
    </main>
  );
}
