"use client";

import { useEffect, useRef, useState } from "react";
import { errorDetail } from "@/lib/errors";
import { readAudit, readClaims, type CitationAudit, type Claim } from "@/lib/claimSupport";
import { AiSummaryFrame } from "@/components/AiSummaryFrame";
import { CrisisCard, readSafetyKind } from "@/components/CrisisCard";

type Message = {
  id: string;
  role: "user" | "assistant";
  content: string;
  citations: { fact_id: string; note?: string }[];
  retrieved_fact_count: number | null;
  model_run_id: string | null;
  safety_response: string | null;
  error: string | null;
  created_at: string;
  // Additive (ownchart#121, #131). Replies written before these fields
  // existed have no claims, audit or safety_kind.
  model?: string | null;
  safety_kind?: string | null;
  claims?: Claim[];
  citation_audit?: CitationAudit | null;
  predates_changes?: boolean;
};

export function BriefThread({
  slug,
  suggestedQuestions,
  canAsk,
  onConsentRevoked,
}: {
  slug: string;
  suggestedQuestions: string[];
  // False when AI is off or the user only has view access. The saved
  // thread still shows; only sending is off. The parent explains why.
  canAsk: boolean;
  onConsentRevoked: () => void;
}) {
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [hydrated, setHydrated] = useState(false);
  const tailRef = useRef<HTMLLIElement | null>(null);

  // Hydrate the existing thread on mount.
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const r = await fetch(`/api/topics/${slug}/thread`, {
          credentials: "include",
          cache: "no-store",
        });
        if (!cancelled && r.ok) {
          const out = (await r.json()) as Message[];
          setMessages(out);
        }
      } catch {
        /* ignore */
      } finally {
        if (!cancelled) setHydrated(true);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [slug]);

  // Scroll the newest turn into view as the conversation grows.
  useEffect(() => {
    tailRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [messages.length]);

  async function send(question: string) {
    const q = question.trim();
    if (!q || busy || !canAsk) return;
    setBusy(true);
    setError(null);
    // Optimistic local user turn so the textbox feels responsive.
    const optimisticId = `opt-${Date.now()}`;
    setMessages((prev) => [
      ...prev,
      {
        id: optimisticId,
        role: "user",
        content: q,
        citations: [],
        retrieved_fact_count: null,
        model_run_id: null,
        safety_response: null,
        error: null,
        created_at: new Date().toISOString(),
      },
    ]);
    setInput("");
    try {
      const r = await fetch(`/api/topics/${slug}/ask`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        credentials: "include",
        body: JSON.stringify({ question: q }),
      });
      if (r.status === 412) {
        // Consent was withdrawn after the page loaded. Roll back the
        // optimistic turn and let the panel show the AI-off notice.
        setMessages((prev) => prev.filter((m) => m.id !== optimisticId));
        onConsentRevoked();
        return;
      }
      if (!r.ok) {
        let detail = "";
        try {
          const text = errorDetail(await r.json());
          detail = text ? ` — ${text}` : "";
        } catch {
          /* ignore */
        }
        setError(`Couldn't send (HTTP ${r.status})${detail}`);
        setMessages((prev) => prev.filter((m) => m.id !== optimisticId));
        return;
      }
      const pair = (await r.json()) as Message[];
      // Replace the optimistic turn with the persisted user message
      // and append the assistant reply.
      setMessages((prev) => [...prev.filter((m) => m.id !== optimisticId), ...pair]);
    } finally {
      setBusy(false);
    }
  }

  function onSubmit(e: React.FormEvent) {
    e.preventDefault();
    send(input);
  }

  // Nothing to read and nothing allowed: skip the empty box.
  if (!canAsk && messages.length === 0) return null;

  return (
    <section className="mt-6 rounded-xl border border-muted/15 bg-surface p-5">
      <div className="flex items-baseline justify-between gap-3">
        <h2 className="font-serif text-lg">Follow-up questions on this topic</h2>
        {messages.length > 0 && (
          <p className="text-xs text-muted">
            {messages.length} message{messages.length === 1 ? "" : "s"}
          </p>
        )}
      </div>

      {/* Suggested questions — shown when the thread is empty so the
          user has a friction-free way to start. */}
      {canAsk && hydrated && messages.length === 0 && suggestedQuestions.length > 0 && (
        <div className="mt-3">
          <p className="text-xs uppercase tracking-widest text-muted">Try asking</p>
          <ul className="mt-2 flex flex-wrap gap-2">
            {suggestedQuestions.map((q, i) => (
              <li key={i}>
                <button
                  type="button"
                  onClick={() => send(q)}
                  disabled={busy}
                  className="min-h-[44px] rounded-full border border-muted/30 bg-bg px-3 py-1.5 text-xs hover:border-accent/50 hover:bg-surface disabled:opacity-50"
                >
                  {q}
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}

      {/* Empty-state copy when there are no suggested questions either. */}
      {canAsk && hydrated && messages.length === 0 && suggestedQuestions.length === 0 && (
        <p className="mt-3 text-sm text-muted">
          Ask a follow-up about anything in the brief — the system will pull additional facts from
          this topic and reply with citations.
        </p>
      )}

      {/* Conversation */}
      {messages.length > 0 && (
        <ol className="mt-4 space-y-4">
          {messages.map((m) => (
            <li
              key={m.id}
              className={
                m.role === "user"
                  ? "rounded-lg bg-bg/60 p-3"
                  : "rounded-lg border border-muted/15 p-3"
              }
            >
              <p className="text-xs uppercase tracking-widest text-muted">
                {m.role === "user" ? "You" : "Research partner"}
                {m.retrieved_fact_count !== null && m.role === "assistant" && (
                  <span className="ml-2 normal-case tracking-normal">
                    · retrieved {m.retrieved_fact_count} fact{m.retrieved_fact_count === 1 ? "" : "s"}
                  </span>
                )}
              </p>
              {m.safety_response ? (
                <>
                  <CrisisCard className="mt-2" />
                  <p className="mt-2 whitespace-pre-line text-sm text-muted">
                    {m.safety_response}
                  </p>
                </>
              ) : m.error ? (
                <p className="mt-2 text-sm text-caution">The AI provider returned an error: {m.error}</p>
              ) : m.role === "assistant" ? (
                <>
                {readSafetyKind(m.safety_kind) === "emergency" && (
                  <CrisisCard kind="emergency" className="mt-2" />
                )}
                <AiSummaryFrame
                  className="mt-2"
                  model={m.model}
                  generatedAt={m.created_at}
                  claims={readClaims(m.claims)}
                  audit={readAudit(m.citation_audit)}
                  predatesChanges={m.predates_changes === true}
                >
                  <p className="mt-2 whitespace-pre-line text-sm leading-relaxed">{m.content}</p>
                </AiSummaryFrame>
                </>
              ) : (
                <p className="mt-2 whitespace-pre-line text-sm leading-relaxed">{m.content}</p>
              )}
              {m.role === "assistant" && m.citations.length > 0 && (
                <p className="mt-2 text-xs text-muted">
                  Citations:{" "}
                  {m.citations.map((c, i) => (
                    <a
                      key={c.fact_id + i}
                      href={`#fact-${c.fact_id}`}
                      title={c.note || "Jump to this record below"}
                      className="mr-2 inline-block rounded border border-muted/20 bg-bg/60 px-1.5 py-0.5 hover:border-accent/40 hover:text-ink"
                    >
                      <code>{c.fact_id.slice(0, 8)}…</code>
                      {c.note ? <span className="ml-1">{c.note.slice(0, 60)}{c.note.length > 60 ? "…" : ""}</span> : null}
                    </a>
                  ))}
                </p>
              )}
            </li>
          ))}
          <li ref={tailRef} />
        </ol>
      )}

      {error && <p className="mt-3 text-sm text-caution">{error}</p>}

      {/* Input */}
      {canAsk && hydrated && (
        <form onSubmit={onSubmit} className="mt-4 flex flex-wrap items-end gap-2">
          <label className="flex-1 text-sm">
            <span className="sr-only">Your question</span>
            <input
              type="text"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              placeholder={
                messages.length === 0
                  ? "Ask a follow-up about this topic…"
                  : "Continue the conversation…"
              }
              disabled={busy}
              className="block w-full rounded-md border border-muted/30 bg-bg px-3 py-2 disabled:opacity-50"
            />
          </label>
          <button
            type="submit"
            disabled={busy || !input.trim()}
            className="min-h-[44px] rounded-lg bg-accent px-4 py-2 text-sm text-surface disabled:opacity-50"
          >
            {busy ? "Thinking…" : "Send"}
          </button>
        </form>
      )}
    </section>
  );
}
