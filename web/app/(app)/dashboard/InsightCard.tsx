"use client";

import { useEffect, useState } from "react";
import type { HomeInsight } from "@/lib/api";
import { AiSummaryFrame } from "@/components/AiSummaryFrame";
import { AskQuestionButton } from "@/components/AskQuestionButton";

// Home renders from the cached insight only (ownchart#135). When today's
// insight is not built yet (`pending`), this card asks for it from the
// browser with POST /api/home/insight, so a cold model call (15-60 s)
// no longer holds up the page or the redirect after sign-in. The manual
// "Make sense of what changed" button hits POST /api/home/insight/refresh,
// which bypasses the daily cache.

export function InsightCard({
  initial,
  pending,
}: {
  initial: HomeInsight | null;
  pending: boolean;
}) {
  const [insight, setInsight] = useState<HomeInsight | null>(initial);
  const [loading, setLoading] = useState(pending && !initial);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!pending || initial) return;
    const ctrl = new AbortController();
    (async () => {
      try {
        const r = await fetch("/api/home/insight", {
          method: "POST",
          credentials: "include",
          signal: ctrl.signal,
        });
        if (r.ok) {
          const out = (await r.json()) as { insight: HomeInsight | null };
          setInsight(out.insight);
        }
        // Any failure falls through to the quiet "no observation" state;
        // the button below lets the user try again.
      } catch {
        /* aborted on unmount, or offline */
      } finally {
        if (!ctrl.signal.aborted) setLoading(false);
      }
    })();
    return () => ctrl.abort();
  }, [pending, initial]);

  async function refresh() {
    setBusy(true);
    setError(null);
    try {
      const r = await fetch("/api/home/insight/refresh", {
        method: "POST",
        credentials: "include",
      });
      if (!r.ok) {
        if (r.status === 422) {
          setError(
            "No observation this time. The insight reads only records dated in the last 90 days, and nothing there could be tied to specific evidence.",
          );
        } else {
          setError(`Refresh failed (HTTP ${r.status}). Try again in a minute.`);
        }
        return;
      }
      const fresh = (await r.json()) as HomeInsight;
      setInsight(fresh);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  if (loading) {
    return (
      <section
        className="mt-8 rounded-xl border border-muted/15 bg-surface p-5"
        aria-busy="true"
        aria-live="polite"
      >
        <p className="text-xs uppercase tracking-widest text-muted">
          Something I noticed
        </p>
        <p className="mt-2 text-sm text-muted">
          Reading your records from the last 90 days. The rest of Home is
          ready to use while this finishes.
        </p>
        <div className="mt-3 space-y-2 motion-safe:animate-pulse" aria-hidden="true">
          <div className="h-3 w-11/12 rounded bg-muted/15" />
          <div className="h-3 w-9/12 rounded bg-muted/15" />
          <div className="h-3 w-7/12 rounded bg-muted/15" />
        </div>
      </section>
    );
  }

  if (!insight) {
    // No insight (sparse record, or the model declined). Still allow a
    // manual try after new data arrives.
    return (
      <section className="mt-8 rounded-xl border border-muted/15 bg-surface p-5">
        <p className="text-xs uppercase tracking-widest text-muted">
          Something I noticed
        </p>
        {/* Says what the insight read, not what the record lacks: a
            quiet stream is not a quiet record (ownchart#25). */}
        <p className="mt-2 text-sm text-muted">
          No observation today. The insight reads records dated in the
          last 90 days and shows something only when it can point to
          specific evidence. See Where your data comes from below for
          each source&apos;s dates and last sync.
        </p>
        <button
          type="button"
          onClick={refresh}
          disabled={busy}
          className="mt-3 rounded-md border border-muted/30 px-3 py-1.5 text-sm hover:bg-muted/5 disabled:opacity-50"
        >
          {busy ? "Looking…" : "Make sense of what changed"}
        </button>
        {error && <p className="mt-2 text-xs text-caution">{error}</p>}
      </section>
    );
  }

  return (
    <section className="mt-8 rounded-xl border border-accent/30 bg-accent/5 p-5">
      <div className="flex items-baseline justify-between gap-2">
        <p className="text-xs uppercase tracking-widest text-accent">
          Something I noticed
        </p>
        <button
          type="button"
          onClick={refresh}
          disabled={busy}
          className="text-xs text-muted underline-offset-4 hover:underline disabled:opacity-50"
          title="Bypass the daily cache and ask the model to look at what's changed since the last refresh."
        >
          {busy ? "Looking…" : "Make sense of what changed"}
        </button>
      </div>
      <AiSummaryFrame
        className="mt-2"
        model={insight.model}
        generatedAt={insight.generated_at}
        generatedLabel="Generated"
      >
        <p className="mt-2 font-serif text-base leading-relaxed text-ink">
          {insight.body}
        </p>
        {/* Curiosity framing — the insight is an *observation*, not a
            diagnostic claim. P1-5 from 2026-05-15 PM smoke read. */}
        <div className="mt-2 inline-flex items-center gap-1.5 text-[10px] uppercase tracking-widest text-muted">
          <span className="inline-block h-1 w-1 rounded-full bg-evidence" />
          Observation, not a finding · verify in the cited evidence
        </div>
        {insight.question && (
          <div className="mt-3">
            <AskQuestionButton
              question={insight.question}
              className="inline-block rounded-md border border-accent/40 px-3 py-1 text-left text-sm text-accent hover:bg-accent/10 disabled:opacity-60"
            />
          </div>
        )}
        {insight.related_fact_ids.length > 0 && (
          <div className="mt-3">
            <details className="group">
              <summary className="cursor-pointer text-xs text-muted hover:text-ink">
                Why I&apos;m showing this · {insight.related_fact_ids.length}{" "}
                evidence row{insight.related_fact_ids.length === 1 ? "" : "s"}
              </summary>
              <ul className="mt-2 flex flex-wrap gap-1.5">
                {insight.related_fact_ids.slice(0, 8).map((fid) => (
                  <li key={fid}>
                    <a
                      href={`/discover?fact=${encodeURIComponent(fid)}`}
                      className="inline-flex items-center rounded-md border border-accent/30 bg-accent/5 px-1.5 py-0.5 text-[0.75rem] font-mono text-accent hover:bg-accent/10"
                      title={`Open fact ${fid}`}
                    >
                      fact {fid.slice(0, 8)}
                    </a>
                  </li>
                ))}
                {insight.related_fact_ids.length > 8 && (
                  <li className="text-xs text-muted">
                    +{insight.related_fact_ids.length - 8} more
                  </li>
                )}
              </ul>
            </details>
          </div>
        )}
      </AiSummaryFrame>
      <p className="mt-3 text-[10px] uppercase tracking-widest text-muted">
        Refreshes daily
      </p>
      {error && <p className="mt-2 text-xs text-caution">{error}</p>}
    </section>
  );
}
