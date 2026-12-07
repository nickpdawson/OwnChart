import { useId } from "react";
import {
  NOT_SUPPORTED_LABEL,
  auditNoticeLines,
  flagDetail,
  type AuditSummary,
  type Claim,
  type ClaimFlag,
} from "@/lib/claimSupport";

// Shared by chat answers and the dossier brief (ownchart#107). Text is
// rendered as React children only; statements come from the model and
// are never parsed as HTML.

export function AuditNotice({ summary, className = "" }: { summary: AuditSummary; className?: string }) {
  const lines = auditNoticeLines(summary);
  if (lines.length === 0) return null;
  return (
    <div
      role="note"
      aria-label="Citation check"
      className={"rounded-md border border-caution/30 bg-caution/5 px-3 py-2 text-xs text-ink " + className}
    >
      {lines.map((line, i) => (
        <p key={i} className={i > 0 ? "mt-1" : undefined}>
          {line}
        </p>
      ))}
    </div>
  );
}

// Visible qualifier plus a one-line reason, placed after a statement.
export function NotSupportedQualifier({ flag }: { flag: ClaimFlag }) {
  return (
    <span className="mt-0.5 block text-xs">
      <span className="mr-1.5 inline-block rounded border border-caution/50 px-1.5 py-0.5 font-semibold text-caution">
        {NOT_SUPPORTED_LABEL}
      </span>
      <span className="text-muted">{flagDetail(flag)}</span>
    </span>
  );
}

// Per-claim qualifiers under a chat / Ask / EI answer. Renders nothing when
// every claim is grounded.
export function FlaggedClaimList({ items }: { items: { claim: Claim; flag: ClaimFlag }[] }) {
  const headingId = useId();
  if (items.length === 0) return null;
  return (
    <div role="note" aria-labelledby={headingId} className="mt-3 border-l-2 border-caution/60 pl-3">
      <p id={headingId} className="text-xs font-semibold uppercase tracking-widest text-caution">
        {NOT_SUPPORTED_LABEL}
      </p>
      <ul className="mt-1 space-y-1.5 text-sm">
        {items.map(({ claim, flag }, i) => (
          <li key={i}>
            <span>{claim.statement}</span>
            <span className="block text-xs text-muted">{flagDetail(flag)}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}
