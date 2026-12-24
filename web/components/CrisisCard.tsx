// Fixed crisis resources (ownchart#131). The text is written here, not
// by the model, so it is the same every time and cannot be talked out
// of shape by a prompt. Shown when the API marks a reply as a safety
// response (`is_safety_response` / `safety_kind`) or a saved reply
// carries `safety_response`.

export type SafetyKind = "self_harm" | "emergency";

export function readSafetyKind(value: unknown): SafetyKind | null {
  return value === "self_harm" || value === "emergency" ? value : null;
}

const LINK =
  "inline-flex min-h-11 items-center rounded-md border border-caution/40 bg-surface px-3 text-sm font-medium text-ink hover:border-caution/70";

export function CrisisCard({
  kind = "self_harm",
  className = "",
}: {
  kind?: SafetyKind;
  className?: string;
}) {
  return (
    <section
      role="region"
      aria-label="Crisis and emergency help"
      className={"rounded-lg border border-caution/40 bg-caution/5 p-4 " + className}
    >
      <h3 className="font-serif text-base text-ink">
        {kind === "emergency" ? "If these symptoms are happening now" : "If you need help now"}
      </h3>
      {kind === "emergency" ? (
        <p className="mt-1 text-sm text-ink">
          Call 911 or your local emergency number. Don&apos;t wait for an
          answer here, and don&apos;t drive yourself if you feel unwell.
        </p>
      ) : (
        <p className="mt-1 text-sm text-ink">
          In the US, call or text 988 to reach the Suicide &amp; Crisis
          Lifeline, any time, free and confidential. If you are in
          immediate danger, call 911.
        </p>
      )}
      <div className="mt-3 flex flex-wrap gap-2">
        {kind === "self_harm" && (
          <>
            <a href="tel:988" className={LINK}>
              Call 988
            </a>
            <a href="sms:988" className={LINK}>
              Text 988
            </a>
          </>
        )}
        <a href="tel:911" className={LINK}>
          Call 911
        </a>
      </div>
      <p className="mt-3 text-xs text-muted">
        Outside the US, call your local emergency number. OwnChart cannot
        contact anyone for you.
      </p>
    </section>
  );
}
