"use client";

import { useState, type ReactNode } from "react";
import { useRouter } from "next/navigation";
import { errorDetail } from "@/lib/errors";

// Starts a chat with a suggested question (ownchart#126). The question
// goes in a POST body to /api/conversations, never in a URL: a
// link to /ask with the question in `q` put it in browser history, proxy
// logs and the Referer of the next request.

export async function startConversation(question: string): Promise<string> {
  const r = await fetch("/api/conversations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    credentials: "include",
    body: JSON.stringify({ kind: "ask", first_message: question }),
  });
  if (r.status === 412) {
    throw new Error("AI is off for your account. Turn it on in Settings to ask questions.");
  }
  if (!r.ok) {
    let detail = "";
    try {
      detail = errorDetail(await r.json());
    } catch {
      /* not JSON */
    }
    throw new Error(
      detail
        ? `Couldn't start the conversation: ${detail}`
        : `Couldn't start the conversation (HTTP ${r.status}). Try again.`,
    );
  }
  const out = (await r.json()) as { id: string };
  return out.id;
}

export function AskQuestionButton({
  question,
  className,
  children,
}: {
  question: string;
  className?: string;
  children?: ReactNode;
}) {
  const router = useRouter();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function ask() {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      const id = await startConversation(question);
      // Stay busy through navigation so a second click can't start a
      // second conversation.
      router.push(`/chat/${encodeURIComponent(id)}` as never);
    } catch (e) {
      setError((e as Error).message);
      setBusy(false);
    }
  }

  return (
    <>
      <button
        type="button"
        onClick={ask}
        disabled={busy}
        aria-busy={busy}
        className={className}
      >
        {busy ? "Asking… this can take up to a minute" : (children ?? question)}
      </button>
      {error && (
        <span role="alert" className="mt-1 block text-xs text-caution">
          {error}
        </span>
      )}
    </>
  );
}
