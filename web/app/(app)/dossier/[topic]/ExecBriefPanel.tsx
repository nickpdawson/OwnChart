"use client";

import { useEffect, useRef, useState } from "react";
import { errorDetail } from "@/lib/errors";
import {
  briefFlaggedClaims,
  partitionBrief,
  readAudit,
  summarizeAudit,
  type CitationAudit,
  type Claim,
} from "@/lib/claimSupport";
import { AiConsentNotice } from "../../AiConsentNotice";
import { NotSupportedQualifier } from "../../ClaimSupportNotice";
import { AiSummaryFrame } from "@/components/AiSummaryFrame";
import { CrisisCard } from "@/components/CrisisCard";
import { BriefThread } from "./BriefThread";

type Brief = {
  topic_slug: string;
  brief_id: string | null;
  model_run_id: string | null;
  prompt_version: string | null;
  generated_at: string | null;
  error: string | null;
  narrative: string | null;
  // Rows carry `support` / `ungrounded` / `unsupported` since ownchart#22;
  // older saved briefs may have none of them.
  well_supported: Claim[];
  uncertain: Claim[];
  suggested_questions: string[];
  citations: { fact_id: string; note?: string }[];
  safety_response: string | null;
  // Absent on responses from an API older than ownchart#22.
  claims?: Claim[];
  citation_audit?: CitationAudit | null;
};

function FactLinks({ ids }: { ids?: string[] }) {
  if (!ids || ids.length === 0) return null;
  return (
    <span className="ml-2 text-xs">
      {ids.map((fid, j) => (
        <a
          key={fid + j}
          href={`#fact-${fid}`}
          title="Jump to this fact below"
          className="mr-1 inline-block rounded border border-muted/20 px-1 py-0.5 font-mono text-muted hover:border-accent/40 hover:text-ink"
        >
          {fid.slice(0, 8)}…
        </a>
      ))}
    </span>
  );
}

type Blocked = "demo" | "viewer" | "ai_off" | "unknown" | null;

function fmtWhen(iso: string | null): string {
  if (!iso) return "";
  try {
    return new Date(iso).toLocaleString(undefined, {
      year: "numeric",
      month: "short",
      day: "numeric",
      hour: "numeric",
      minute: "2-digit",
    });
  } catch {
    return iso;
  }
}

export function ExecBriefPanel({
  slug,
  aiEnabled,
  canWrite,
  demoMode,
}: {
  slug: string;
  // null when the account lookup failed and consent is unknown.
  aiEnabled: boolean | null;
  canWrite: boolean;
  demoMode: boolean;
}) {
  // A 412 means consent was withdrawn after this page rendered (another
  // tab, Settings). Treat it the same as aiEnabled=false from then on.
  const [consentRevoked, setConsentRevoked] = useState(false);
  const aiState = consentRevoked ? false : aiEnabled;
  // One reason, in order: the demo and view-only access block generation
  // whatever the consent state, so they win over the AI notice.
  const blocked: Blocked = demoMode
    ? "demo"
    : !canWrite
      ? "viewer"
      : aiState === false
        ? "ai_off"
        : aiState === null
          ? "unknown"
          : null;
  const canGenerate = blocked === null;
  const noticeRef = useRef<HTMLDivElement | null>(null);

  // When consent goes away mid-session the controls vanish; move focus to
  // the explanation so keyboard and screen-reader users are not stranded.
  useEffect(() => {
    if (consentRevoked && noticeRef.current) {
      noticeRef.current.scrollIntoView({ behavior: "smooth", block: "center" });
      noticeRef.current.focus({ preventScroll: true });
    }
  }, [consentRevoked]);
  const [brief, setBrief] = useState<Brief | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [hydrated, setHydrated] = useState(false);

  // Hydrate the latest persisted brief on mount. This GET reads the saved
  // row only; it never calls a model, so it runs with AI off too.
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const r = await fetch(`/api/topics/${slug}/brief`, {
          credentials: "include",
          cache: "no-store",
        });
        if (!cancelled && r.ok) {
          const out = (await r.json()) as Brief | null;
          if (out) setBrief(out);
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

  async function run() {
    if (busy || !canGenerate) return;
    if (
      brief &&
      !confirm(
        "Regenerate the brief? This sends this topic's records to your AI provider and costs about $0.10–0.30 in API spend.",
      )
    ) {
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const r = await fetch(`/api/topics/${slug}/brief`, {
        method: "POST",
        credentials: "include",
      });
      if (r.status === 412) {
        setConsentRevoked(true);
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
        setError(`Brief generation failed (HTTP ${r.status})${detail}`);
        return;
      }
      const out = (await r.json()) as Brief;
      setBrief(out);
    } finally {
      setBusy(false);
    }
  }

  const parts = partitionBrief(brief ?? {});
  // Count what the panel marks, so the notice and the marked rows agree
  // even on briefs saved before the API sent `claims`.
  const notice = summarizeAudit(readAudit(brief?.citation_audit), briefFlaggedClaims(parts));

  return (
    <section className="mt-8 rounded-xl border border-muted/15 bg-surface p-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="font-serif text-xl">Executive brief</h2>
          {brief?.generated_at && (
            <p className="mt-0.5 text-xs text-muted">
              Last generated {fmtWhen(brief.generated_at)}
              {brief.prompt_version ? ` · ${brief.prompt_version}` : ""}
            </p>
          )}
        </div>
        {canGenerate && (
          <button
            type="button"
            onClick={run}
            disabled={busy || !hydrated}
            className="min-h-[44px] rounded-lg bg-accent px-4 py-2 text-sm text-surface disabled:opacity-50"
          >
            {busy ? "Generating…" : brief ? "Regenerate" : "Generate"}
          </button>
        )}
      </div>

      {blocked === "ai_off" && (
        <div ref={noticeRef} tabIndex={-1} role="status" className="mt-4 outline-none">
          <AiConsentNotice feature="Generating or extending the brief" />
          {hydrated && brief && (
            <p className="mt-3 text-sm text-muted">
              The brief below was generated earlier, while AI was on. It stays
              as it was and will not pick up new records until AI is turned
              back on and it is regenerated.
            </p>
          )}
        </div>
      )}

      {blocked === "viewer" && (
        <p className="mt-3 text-sm text-muted">
          You have view access to this record, so you can read saved briefs
          but not generate new ones or ask follow-up questions.
        </p>
      )}

      {blocked === "demo" && (
        <p className="mt-3 text-sm text-muted">
          The public demo shows saved briefs only. Generating new briefs and
          asking follow-up questions are turned off here; use Ask to try the
          AI on the sample record.
        </p>
      )}

      {blocked === "unknown" && (
        <p className="mt-3 text-sm text-muted">
          Could not check whether AI is on for your account, so brief
          controls are hidden. Reload the page to try again.
        </p>
      )}

      {blocked !== null && hydrated && !brief && (
        <p className="mt-2 text-sm text-muted">No brief has been generated for this topic yet.</p>
      )}

      {error && <p className="mt-3 text-sm text-caution">{error}</p>}

      {brief?.safety_response && (
        <div className="mt-3">
          <CrisisCard />
          <p className="mt-2 text-sm text-muted">{brief.safety_response}</p>
        </div>
      )}

      {brief && !brief.safety_response && brief.error && (
        <p className="mt-4 rounded-md bg-caution/10 p-3 text-sm text-caution">
          The AI provider returned an error: {brief.error}
        </p>
      )}

      {brief && !brief.safety_response && !(brief.error && !brief.narrative) && (
        // A failed brief has no body, so it gets the error line only.
        // The panel lists unsupported rows itself (partitionBrief), so the
        // frame shows only the citation-check notice and the disclaimer.
        <AiSummaryFrame className="mt-4" notice={notice} showFlaggedClaims={false}>
          <div className="mt-3 space-y-5">
            {brief.narrative && (
              <div>
                <p className="whitespace-pre-line text-base leading-relaxed">{brief.narrative}</p>
              </div>
            )}
            {parts.wellSupported.length > 0 && (
              <div>
                <p className="text-sm font-semibold uppercase tracking-widest text-muted">Well supported</p>
                <ul className="mt-2 space-y-1.5 text-sm">
                  {parts.wellSupported.map((w, i) => (
                    <li key={i}>
                      <span>{w.statement}</span>
                      <FactLinks ids={w.fact_ids} />
                    </li>
                  ))}
                </ul>
              </div>
            )}
            {parts.notSupported.length > 0 && (
              <div>
                <p className="text-sm font-semibold uppercase tracking-widest text-caution">
                  Not supported by cited evidence
                </p>
                <p className="mt-1 text-xs text-muted">
                  The brief listed these as well supported, but no record it
                  cited backs them.
                </p>
                <ul className="mt-2 space-y-2 border-l-2 border-caution/60 pl-3 text-sm">
                  {parts.notSupported.map(({ row, flag }, i) => (
                    <li key={i}>
                      <span>{row.statement}</span>
                      <FactLinks ids={row.fact_ids} />
                      {flag && <NotSupportedQualifier flag={flag} />}
                    </li>
                  ))}
                </ul>
              </div>
            )}
            {parts.uncertain.length > 0 && (
              <div>
                <p className="text-sm font-semibold uppercase tracking-widest text-muted">Uncertain</p>
                <ul className="mt-2 space-y-1.5 text-sm">
                  {parts.uncertain.map(({ row: u, flag }, i) => (
                    <li key={i}>
                      <span>{u.statement}</span>
                      {u.why_uncertain && <span className="ml-1 text-muted">— {u.why_uncertain}</span>}
                      <FactLinks ids={u.fact_ids} />
                      {flag && <NotSupportedQualifier flag={flag} />}
                    </li>
                  ))}
                </ul>
              </div>
            )}
            {brief.suggested_questions.length > 0 && (
              <div>
                <p className="text-sm font-semibold uppercase tracking-widest text-muted">Useful next questions</p>
                <ul className="mt-2 list-disc space-y-1 pl-5 text-sm">
                  {brief.suggested_questions.map((q, i) => (
                    <li key={i}>{q}</li>
                  ))}
                </ul>
              </div>
            )}
            {brief.model_run_id && (
              <p className="text-xs text-muted">
                Audit: model_run_id {brief.model_run_id.slice(0, 8)}…
              </p>
            )}
          </div>
        </AiSummaryFrame>
      )}

      {!brief && !error && !busy && hydrated && canGenerate && (
        <p className="mt-3 text-sm text-muted">
          Generate sends this topic&apos;s records to your AI provider and
          writes a summary that cites them. Briefs are saved, so reloading
          the page keeps them; regenerate after new records arrive.
        </p>
      )}

      {/* Continue thinking with the dossier — threaded follow-up. The
          brief sets the starting point; the thread is where the
          research-partner conversation actually happens. */}
      {brief && !brief.safety_response && (
        <BriefThread
          slug={brief.topic_slug}
          suggestedQuestions={brief.suggested_questions || []}
          canAsk={canGenerate}
          onConsentRevoked={() => setConsentRevoked(true)}
        />
      )}
    </section>
  );
}
