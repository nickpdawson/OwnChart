// Claim-level support flags from the API (ownchart#22, shown on web by
// ownchart#107). Field names match api/ownchart/llm/citations.py.
//
// Pure module: no React, no Next imports, so `node` can run its checks
// (web/scripts/check-claim-support.mjs) and client components can import
// it. Every reader accepts saved answers and briefs written before #22,
// which have no `claims` and only `accepted` / `dropped` in the audit.

export type ClaimSupport =
  | "direct"
  | "inferred"
  | "absent_in_retrieved"
  | "absent_in_imported";

// One entry of `structured_output.claims` (chat, Ask, EI) or of a topic
// brief's `claims` / `well_supported` / `uncertain`.
export type Claim = {
  statement: string;
  fact_ids?: string[];
  source_ids?: string[];
  support?: ClaimSupport | string;
  ungrounded?: boolean;
  // Older brief flag: a row left with no fact ids after the 2026-11-10
  // audit fix. Treated the same as `ungrounded`.
  unsupported?: boolean;
  absence_scope_conflict?: boolean;
  // What the model said before OwnChart downgraded it.
  support_claimed?: string;
  ids_stripped?: number;
  // Brief claims only.
  section?: "well_supported" | "uncertain" | string;
  why_uncertain?: string;
};

// `structured_output.citation_audit` / brief `citation_audit`. All keys
// optional: pre-#22 rows carry only `accepted`, `dropped`, `reasons`.
export type CitationAudit = {
  accepted?: number;
  // A count in the API. An array is accepted too, for safety.
  dropped?: number | unknown[];
  reasons?: Record<string, number>;
  claims_total?: number;
  claims_grounded?: number;
  claims_ungrounded?: number;
  claims_uncited?: number;
  claim_ids_stripped?: number;
  absence_scope_conflicts?: number;
  claims_malformed?: number;
  claims_truncated?: number;
  by_support?: Record<string, number>;
  stripped_ids_count?: number;
  citations_added_from_claims?: number;
};

export type AuditSummary = {
  // Citation ids removed: flat citations dropped plus ids stripped from claims.
  stripped: number;
  // Claims marked ungrounded, absence-scope conflicts included.
  ungrounded: number;
  absenceConflicts: number;
  needsNotice: boolean;
};

export type ClaimFlag = "ungrounded" | "absence_scope";

export type BriefRow = Claim;

export type FlaggedRow = { row: BriefRow; flag: ClaimFlag | null };

export type BriefPartition = {
  // Rows the brief called well supported whose evidence holds up.
  wellSupported: BriefRow[];
  // Rows the brief called well supported that are not backed by cited
  // evidence. Never shown under "Well supported".
  notSupported: FlaggedRow[];
  uncertain: FlaggedRow[];
};

export const NOT_SUPPORTED_LABEL = "Not supported by cited evidence";

function isObject(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function count(v: unknown): number {
  if (typeof v === "number" && Number.isFinite(v) && v > 0) return Math.floor(v);
  if (Array.isArray(v)) return v.length;
  return 0;
}

function stringList(v: unknown): string[] | undefined {
  if (!Array.isArray(v)) return undefined;
  return v.filter((x): x is string => typeof x === "string");
}

/** Read a claims array from untyped JSON; drops entries with no statement. */
export function readClaims(value: unknown): Claim[] {
  if (!Array.isArray(value)) return [];
  const out: Claim[] = [];
  for (const raw of value) {
    if (!isObject(raw)) continue;
    const statement = raw.statement;
    if (typeof statement !== "string" || !statement.trim()) continue;
    out.push({
      ...(raw as Partial<Claim>),
      statement,
      fact_ids: stringList(raw.fact_ids),
      source_ids: stringList(raw.source_ids),
    });
  }
  return out;
}

export function readAudit(value: unknown): CitationAudit | null {
  return isObject(value) ? (value as CitationAudit) : null;
}

export function isUnsupportedClaim(c: Claim | null | undefined): boolean {
  if (!c) return false;
  return c.ungrounded === true || c.unsupported === true || c.absence_scope_conflict === true;
}

export function claimFlag(c: Claim | null | undefined): ClaimFlag | null {
  if (!c) return null;
  if (c.absence_scope_conflict === true) return "absence_scope";
  return isUnsupportedClaim(c) ? "ungrounded" : null;
}

/**
 * Counts for the "some citations were removed" notice. Takes the larger of
 * the audit counter and what the claims list shows, so a missing counter
 * (older answers) or a missing claims list cannot hide a problem.
 */
export function summarizeAudit(
  audit: CitationAudit | null | undefined,
  claims: Claim[] = [],
): AuditSummary {
  const a = audit ?? {};
  const stripped = Math.max(count(a.stripped_ids_count), count(a.dropped));
  const flaggedInList = claims.filter(isUnsupportedClaim).length;
  const conflictsInList = claims.filter((c) => c.absence_scope_conflict === true).length;
  const absenceConflicts = Math.max(count(a.absence_scope_conflicts), conflictsInList);
  // A conflict is always also ungrounded in the API; keep that true here.
  const ungrounded = Math.max(count(a.claims_ungrounded), flaggedInList, absenceConflicts);
  return {
    stripped,
    ungrounded,
    absenceConflicts,
    needsNotice: stripped > 0 || ungrounded > 0 || absenceConflicts > 0,
  };
}

function plural(n: number, one: string, many: string): string {
  return n === 1 ? one : many;
}

/** Plain sentences for the notice, in display order. Empty when clean. */
export function auditNoticeLines(s: AuditSummary): string[] {
  const lines: string[] = [];
  if (s.stripped > 0) {
    lines.push(
      `${s.stripped} ${plural(s.stripped, "citation", "citations")} the model offered could not be matched to your records and ${plural(s.stripped, "was", "were")} removed.`,
    );
  }
  const plainUngrounded = Math.max(0, s.ungrounded - s.absenceConflicts);
  if (plainUngrounded > 0) {
    lines.push(
      `${plainUngrounded} ${plural(plainUngrounded, "statement is", "statements are")} not supported by cited evidence and ${plural(plainUngrounded, "is", "are")} marked.`,
    );
  }
  if (s.absenceConflicts > 0) {
    lines.push(
      `${s.absenceConflicts} ${plural(s.absenceConflicts, "statement says", "statements say")} something is not in your imported records, but only part of the record was searched. Read ${plural(s.absenceConflicts, "it", "them")} as "not found in what was searched."`,
    );
  }
  if (lines.length > 0) {
    lines.push("Treat statements without evidence links as the model's reading, not your record.");
  }
  return lines;
}

/** Short qualifier shown next to a flagged statement. */
export function flagDetail(flag: ClaimFlag): string {
  return flag === "absence_scope"
    ? "Says this is not in your imported records, but only part of the record was searched."
    : "No cited record backs this statement.";
}

function key(section: string, statement: string): string {
  return `${section}\u0000${statement.trim()}`;
}

/**
 * Split a brief's rows so no flagged row is listed under "Well supported".
 *
 * A row is flagged when the row itself says so (`ungrounded`,
 * `unsupported`, `absence_scope_conflict`), when the matching entry in the
 * brief's `claims` list says so (the API derives those flags on read, so
 * older stored rows may lack them), or, for well-supported rows, when it
 * has no fact ids at all.
 */
export function partitionBrief(brief: {
  well_supported?: unknown;
  uncertain?: unknown;
  claims?: unknown;
}): BriefPartition {
  const claimFlags = new Map<string, ClaimFlag>();
  for (const c of readClaims(brief.claims)) {
    const f = claimFlag(c);
    if (!f || typeof c.section !== "string") continue;
    const k = key(c.section, c.statement);
    // absence_scope is the more specific message; keep it if seen.
    if (claimFlags.get(k) !== "absence_scope") claimFlags.set(k, f);
  }

  const flagFor = (section: string, row: BriefRow): ClaimFlag | null => {
    const own = claimFlag(row);
    const fromClaims = claimFlags.get(key(section, row.statement)) ?? null;
    if (own === "absence_scope" || fromClaims === "absence_scope") return "absence_scope";
    if (own || fromClaims) return "ungrounded";
    if (section === "well_supported" && (row.fact_ids?.length ?? 0) === 0) return "ungrounded";
    return null;
  };

  const wellSupported: BriefRow[] = [];
  const notSupported: FlaggedRow[] = [];
  for (const row of readClaims(brief.well_supported)) {
    const flag = flagFor("well_supported", row);
    if (flag) notSupported.push({ row, flag });
    else wellSupported.push(row);
  }
  const uncertain = readClaims(brief.uncertain).map((row) => ({
    row,
    flag: flagFor("uncertain", row),
  }));
  return { wellSupported, notSupported, uncertain };
}

/** Flagged claims from a chat / Ask / EI answer, in answer order. */
export function flaggedClaims(claims: Claim[]): { claim: Claim; flag: ClaimFlag }[] {
  const out: { claim: Claim; flag: ClaimFlag }[] = [];
  for (const claim of claims) {
    const flag = claimFlag(claim);
    if (flag) out.push({ claim, flag });
  }
  return out;
}

/** The partition's flagged rows as claims, for `summarizeAudit`. */
export function briefFlaggedClaims(parts: BriefPartition): Claim[] {
  return [...parts.notSupported, ...parts.uncertain]
    .filter((f) => f.flag !== null)
    .map(({ row, flag }) => ({
      ...row,
      ungrounded: true,
      absence_scope_conflict: flag === "absence_scope" ? true : row.absence_scope_conflict,
    }));
}
