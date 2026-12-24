import type { ReactNode } from "react";
import {
  flaggedClaims,
  summarizeAudit,
  type AuditSummary,
  type CitationAudit,
  type Claim,
} from "@/lib/claimSupport";
import { AuditNotice, FlaggedClaimList } from "@/app/(app)/ClaimSupportNotice";

// One frame for every AI-written summary (ownchart#121): Home insight,
// Event narrative, dossier brief and follow-ups, chat answers. Says who
// wrote it (and which model, and when, when known), puts the claim
// check next to the text it qualifies, and ends with the same short
// not-medical-advice line everywhere. Model text is rendered by the
// caller as React children; nothing here parses HTML.

export const AI_DISCLAIMER =
  "AI-generated summary — not medical advice; discuss with your clinician.";

function fmtWhen(iso: string | null | undefined): string | null {
  if (!iso) return null;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return null;
  return d.toLocaleString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}

export function AiSummaryFrame({
  children,
  model,
  generatedAt,
  generatedLabel = "Written",
  claims,
  audit,
  notice,
  showFlaggedClaims = true,
  predatesChanges = false,
  className = "",
}: {
  children: ReactNode;
  model?: string | null;
  generatedAt?: string | null;
  // "Written", "Saved", "Generated" — whichever is true for the surface.
  generatedLabel?: string;
  // Checked claims and audit from the API; drive the flagged list and
  // the citation-check notice.
  claims?: Claim[];
  audit?: CitationAudit | null;
  // Precomputed summary, for surfaces (the brief) that count flags from
  // their own partition. Overrides claims/audit for the notice.
  notice?: AuditSummary;
  // The brief lists its unsupported rows itself; it turns this off.
  showFlaggedClaims?: boolean;
  // A correction or import landed after this was written.
  predatesChanges?: boolean;
  className?: string;
}) {
  const when = fmtWhen(generatedAt);
  const checked = claims ?? [];
  const summary = notice ?? summarizeAudit(audit ?? null, checked);
  const flagged = showFlaggedClaims ? flaggedClaims(checked) : [];
  return (
    <div className={className}>
      <p className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[10px] uppercase tracking-widest text-muted">
        <span className="rounded border border-muted/30 px-1.5 py-0.5 font-medium text-ink/80">
          AI-written
        </span>
        {model && <span className="normal-case tracking-normal">{model}</span>}
        {when && (
          <span className="normal-case tracking-normal">
            {generatedLabel} {when}
          </span>
        )}
      </p>
      {predatesChanges && (
        <p className="mt-2 rounded-md border border-caution/30 bg-caution/5 px-3 py-1.5 text-xs text-caution">
          Written before later changes to your record (a correction or new
          records). Ask again for an answer that reflects them.
        </p>
      )}
      {children}
      <FlaggedClaimList items={flagged} />
      {summary.needsNotice && <AuditNotice summary={summary} className="mt-2" />}
      <p className="mt-3 text-xs text-muted">{AI_DISCLAIMER}</p>
    </div>
  );
}
