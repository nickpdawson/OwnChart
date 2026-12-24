"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";

// Error boundary for (app) pages (ownchart#132). The error message is
// not shown: a server error can quote record content, and the digest is
// enough for an administrator to find it in the logs.
export default function AppError({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  const router = useRouter();
  const [signingOut, setSigningOut] = useState(false);

  function retry() {
    // Refetch the server components, then re-render this segment.
    router.refresh();
    reset();
  }

  async function signInAgain() {
    setSigningOut(true);
    try {
      await fetch("/api/auth/logout", { method: "POST", credentials: "include" });
    } catch {
      /* go to sign-in either way */
    }
    window.location.assign("/login");
  }

  return (
    <div className="max-w-xl" role="alert">
      <h1 className="font-serif text-2xl">This page didn&apos;t load</h1>
      <p className="mt-3 text-sm text-muted">
        Nothing was lost by this error. Try again. If it keeps
        happening, sign in again, or ask your administrator to check the
        server.
      </p>
      {error.digest && (
        <p className="mt-2 text-xs text-muted">
          Reference for your administrator: <code>{error.digest}</code>
        </p>
      )}
      <div className="mt-6 flex flex-wrap gap-3">
        <button
          type="button"
          onClick={retry}
          className="min-h-11 rounded-lg bg-accent px-4 py-2 text-sm text-surface"
        >
          Try again
        </button>
        <button
          type="button"
          onClick={signInAgain}
          disabled={signingOut}
          className="min-h-11 rounded-lg border border-muted/30 px-4 py-2 text-sm hover:border-muted/60 disabled:opacity-60"
        >
          {signingOut ? "Signing out…" : "Sign in again"}
        </button>
      </div>
    </div>
  );
}
