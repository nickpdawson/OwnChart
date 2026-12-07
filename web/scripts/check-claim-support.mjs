#!/usr/bin/env node
// Checks for web/lib/claimSupport.ts (ownchart#107).
//
// Usage: node --test web/scripts/check-claim-support.mjs
// Needs Node 23.6+ (or 22.6+ with --experimental-strip-types) to import
// the .ts module directly.

import { test } from "node:test";
import assert from "node:assert/strict";
import {
  auditNoticeLines,
  briefFlaggedClaims,
  claimFlag,
  flaggedClaims,
  isUnsupportedClaim,
  partitionBrief,
  readAudit,
  readClaims,
  summarizeAudit,
} from "../lib/claimSupport.ts";

const F1 = "11111111-1111-1111-1111-111111111111";

test("isUnsupportedClaim reads ungrounded, unsupported and absence conflicts", () => {
  assert.equal(isUnsupportedClaim({ statement: "a", ungrounded: true }), true);
  assert.equal(isUnsupportedClaim({ statement: "a", unsupported: true }), true);
  assert.equal(isUnsupportedClaim({ statement: "a", absence_scope_conflict: true }), true);
  assert.equal(isUnsupportedClaim({ statement: "a", ungrounded: false, fact_ids: [F1] }), false);
  assert.equal(isUnsupportedClaim(null), false);
  // Truthy non-boolean values from a bad payload do not count as flags,
  // but they also never mark a row as clean (see partition tests).
  assert.equal(isUnsupportedClaim({ statement: "a", ungrounded: "yes" }), false);
});

test("claimFlag prefers the absence-scope message", () => {
  assert.equal(claimFlag({ statement: "a", ungrounded: true, absence_scope_conflict: true }), "absence_scope");
  assert.equal(claimFlag({ statement: "a", ungrounded: true }), "ungrounded");
  assert.equal(claimFlag({ statement: "a" }), null);
});

test("legacy answer: no claims, only dropped", () => {
  const s = summarizeAudit(readAudit({ accepted: 3, dropped: 2, reasons: { "not_in_evidence:fact": 2 } }), readClaims(undefined));
  assert.deepEqual(s, { stripped: 2, ungrounded: 0, absenceConflicts: 0, needsNotice: true });
  const lines = auditNoticeLines(s);
  assert.match(lines[0], /^2 citations .* were removed\.$/);
  assert.equal(lines.length, 2);
});

test("legacy answer with nothing dropped shows no notice", () => {
  const s = summarizeAudit({ accepted: 3, dropped: 0 }, []);
  assert.equal(s.needsNotice, false);
  assert.deepEqual(auditNoticeLines(s), []);
});

test("no audit at all is clean", () => {
  assert.equal(summarizeAudit(null).needsNotice, false);
  assert.equal(summarizeAudit(readAudit("junk")).needsNotice, false);
  assert.equal(summarizeAudit(readAudit([1, 2])).needsNotice, false);
});

test("dropped empty but ids stripped from claims still shows the notice", () => {
  const s = summarizeAudit({ accepted: 2, dropped: 0, claim_ids_stripped: 1, stripped_ids_count: 1 }, []);
  assert.equal(s.stripped, 1);
  assert.equal(s.needsNotice, true);
  assert.match(auditNoticeLines(s)[0], /^1 citation .* was removed\.$/);
});

test("dropped given as an array is counted", () => {
  assert.equal(summarizeAudit({ dropped: [{}, {}, {}] }).stripped, 3);
});

test("negative, NaN and string counters are ignored", () => {
  const s = summarizeAudit({ dropped: -4, stripped_ids_count: Number.NaN, claims_ungrounded: "2" });
  assert.equal(s.needsNotice, false);
});

test("ungrounded claims count from the audit or from the list, whichever is larger", () => {
  const claims = readClaims([
    { statement: "A1c was 6.1.", fact_ids: [F1], support: "direct", ungrounded: false },
    { statement: "Started metformin.", fact_ids: [], support: "direct", ungrounded: true },
  ]);
  assert.equal(summarizeAudit({ claims_ungrounded: 0 }, claims).ungrounded, 1);
  assert.equal(summarizeAudit({ claims_ungrounded: 3 }, claims).ungrounded, 3);
  const lines = auditNoticeLines(summarizeAudit({ claims_ungrounded: 1 }, claims));
  assert.match(lines[0], /^1 statement is not supported by cited evidence and is marked\.$/);
  assert.deepEqual(flaggedClaims(claims).map((f) => f.claim.statement), ["Started metformin."]);
});

test("absence-scope conflict gets its own line and is not double counted", () => {
  const claims = readClaims([
    {
      statement: "No MRI in your imported records.",
      fact_ids: [],
      support: "absent_in_retrieved",
      support_claimed: "absent_in_imported",
      absence_scope_conflict: true,
      ungrounded: true,
    },
  ]);
  const s = summarizeAudit({ claims_ungrounded: 1, absence_scope_conflicts: 1, stripped_ids_count: 0 }, claims);
  assert.deepEqual(s, { stripped: 0, ungrounded: 1, absenceConflicts: 1, needsNotice: true });
  const lines = auditNoticeLines(s);
  assert.equal(lines.length, 2);
  assert.match(lines[0], /^1 statement says something is not in your imported records/);
  assert.equal(flaggedClaims(claims)[0].flag, "absence_scope");
});

test("absence conflict counter alone still raises the notice", () => {
  const s = summarizeAudit({ absence_scope_conflicts: 2 }, []);
  assert.equal(s.ungrounded, 2);
  assert.equal(s.needsNotice, true);
});

test("all-grounded answer: no notice, no flagged claims", () => {
  const claims = readClaims([
    { statement: "A1c was 6.1.", fact_ids: [F1], support: "direct", ungrounded: false },
    { statement: "Probably related to diet.", fact_ids: [], support: "inferred", ungrounded: false },
  ]);
  const s = summarizeAudit(
    { accepted: 1, dropped: 0, claims_total: 2, claims_grounded: 1, claims_ungrounded: 0, claims_uncited: 1, claim_ids_stripped: 0, absence_scope_conflicts: 0, stripped_ids_count: 0 },
    claims,
  );
  assert.equal(s.needsNotice, false);
  assert.deepEqual(flaggedClaims(claims), []);
});

test("readClaims drops junk entries and keeps string ids only", () => {
  const out = readClaims([null, 3, "x", { statement: "" }, { statement: "   " }, { fact_ids: [F1] }, { statement: "ok", fact_ids: [F1, 7, null] }]);
  assert.equal(out.length, 1);
  assert.deepEqual(out[0].fact_ids, [F1]);
  assert.deepEqual(readClaims({ statement: "not a list" }), []);
});

test("brief: ungrounded row in well_supported is moved out", () => {
  const p = partitionBrief({
    well_supported: [
      { statement: "Takes lisinopril.", fact_ids: [F1], support: "direct", ungrounded: false },
      { statement: "Had a stent in 2019.", fact_ids: [], support: "direct", ungrounded: true, unsupported: true },
    ],
    uncertain: [],
  });
  assert.deepEqual(p.wellSupported.map((r) => r.statement), ["Takes lisinopril."]);
  assert.deepEqual(p.notSupported.map((f) => [f.row.statement, f.flag]), [["Had a stent in 2019.", "ungrounded"]]);
});

test("brief: legacy row with only `unsupported` is moved out", () => {
  const p = partitionBrief({ well_supported: [{ statement: "X", fact_ids: [], unsupported: true }], uncertain: [] });
  assert.equal(p.wellSupported.length, 0);
  assert.equal(p.notSupported.length, 1);
});

test("brief: pre-audit row with no ids and no flags is moved out", () => {
  const p = partitionBrief({ well_supported: [{ statement: "X" }], uncertain: [] });
  assert.equal(p.wellSupported.length, 0);
  assert.equal(p.notSupported[0].flag, "ungrounded");
});

test("brief: row flags missing but the claims list flags it", () => {
  const p = partitionBrief({
    well_supported: [{ statement: "Has asthma. ", fact_ids: [F1] }],
    uncertain: [],
    claims: [{ statement: "Has asthma.", fact_ids: [F1], support: "direct", ungrounded: true, section: "well_supported" }],
  });
  assert.equal(p.wellSupported.length, 0);
  assert.equal(p.notSupported.length, 1);
});

test("brief: a claim in another section does not flag a same-text row", () => {
  const p = partitionBrief({
    well_supported: [{ statement: "Same text.", fact_ids: [F1] }],
    uncertain: [{ statement: "Same text.", fact_ids: [] }],
    claims: [{ statement: "Same text.", ungrounded: true, section: "uncertain" }],
  });
  assert.equal(p.wellSupported.length, 1);
  assert.equal(p.uncertain[0].flag, "ungrounded");
});

test("brief: absence-scope conflict from the claims list", () => {
  const p = partitionBrief({
    well_supported: [{ statement: "No colonoscopy on file.", fact_ids: [], support: "absent_in_retrieved" }],
    uncertain: [],
    claims: [{ statement: "No colonoscopy on file.", ungrounded: true, absence_scope_conflict: true, section: "well_supported" }],
  });
  assert.equal(p.notSupported[0].flag, "absence_scope");
});

test("brief: uncertain rows keep their place and carry a flag", () => {
  const p = partitionBrief({
    well_supported: [],
    uncertain: [
      { statement: "Maybe gout.", why_uncertain: "one reading", fact_ids: [F1], support: "inferred", ungrounded: false },
      { statement: "Maybe CKD.", fact_ids: [], support: "inferred", unsupported: true },
    ],
  });
  assert.deepEqual(p.uncertain.map((f) => f.flag), [null, "ungrounded"]);
  const s = summarizeAudit({ claims_ungrounded: 0 }, briefFlaggedClaims(p));
  assert.equal(s.ungrounded, 1);
  assert.equal(s.needsNotice, true);
});

test("brief: clean brief has nothing flagged", () => {
  const p = partitionBrief({
    well_supported: [{ statement: "A", fact_ids: [F1], support: "direct", ungrounded: false }],
    uncertain: [{ statement: "B", fact_ids: [F1], support: "inferred", ungrounded: false }],
    claims: [
      { statement: "A", fact_ids: [F1], ungrounded: false, section: "well_supported" },
      { statement: "B", fact_ids: [F1], ungrounded: false, section: "uncertain" },
    ],
  });
  assert.equal(p.notSupported.length, 0);
  assert.equal(summarizeAudit({ stripped_ids_count: 0, dropped: 0 }, briefFlaggedClaims(p)).needsNotice, false);
});

test("brief: missing or malformed sections do not throw", () => {
  const p = partitionBrief({ well_supported: null, uncertain: "x", claims: 5 });
  assert.deepEqual(p, { wellSupported: [], notSupported: [], uncertain: [] });
  assert.deepEqual(partitionBrief({}), { wellSupported: [], notSupported: [], uncertain: [] });
});

test("every well_supported row lands in exactly one bucket", () => {
  const rows = [
    { statement: "a", fact_ids: [F1] },
    { statement: "b", fact_ids: [F1], ungrounded: true },
    { statement: "c", fact_ids: [F1], unsupported: true },
    { statement: "d", fact_ids: [F1], absence_scope_conflict: true },
    { statement: "e", fact_ids: [] },
    { statement: "f" },
  ];
  const p = partitionBrief({ well_supported: rows, uncertain: [] });
  assert.deepEqual(p.wellSupported.map((r) => r.statement), ["a"]);
  assert.deepEqual(p.notSupported.map((f) => f.row.statement), ["b", "c", "d", "e", "f"]);
  for (const f of p.notSupported) assert.notEqual(f.flag, null);
});
