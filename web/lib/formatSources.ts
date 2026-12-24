// Provenance labels for Home event cards (ownchart#137).
//
// An event backed by several documents from one provider used to read
// "from Clinic A, Clinic A, Clinic A, Clinic A". Labels are grouped here,
// first-seen order kept, with a count when a label repeats.
//
// Pure module: no React, no Next imports, so `node` can run its checks
// (web/scripts/check-format-sources.mjs).

const UNLINKED_ONE = "a source without a linked file";
const UNLINKED_MANY = "sources without a linked file";

// Labels in, display strings out:
//   [A, A, A, A]  -> ["A (4 sources)"]
//   [A]           -> ["A"]
//   [A, B, A]     -> ["A (2)", "B"]
//   [null, null]  -> ["2 sources without a linked file"]
// With one provider the count spells out "sources"; next to other
// providers the bare "(n)" keeps the line short.
export function formatSourceLabels(
  labels: readonly (string | null | undefined)[],
): string[] {
  const counts = new Map<string | null, number>();
  for (const raw of labels) {
    const label = raw?.trim() ? raw.trim() : null;
    counts.set(label, (counts.get(label) ?? 0) + 1);
  }
  const single = counts.size === 1;
  return [...counts].map(([label, n]) => {
    if (label === null) {
      return n === 1 ? UNLINKED_ONE : `${n} ${UNLINKED_MANY}`;
    }
    if (n === 1) return label;
    return single ? `${label} (${n} sources)` : `${label} (${n})`;
  });
}
