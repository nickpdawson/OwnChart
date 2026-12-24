// Shown while an (app) page renders on the server: after sign-in, on a
// record switch, or on any slow page (ownchart#135). Quiet on purpose;
// no spinner text that implies something went wrong.
export default function AppLoading() {
  return (
    <div className="max-w-4xl" role="status" aria-live="polite" aria-busy="true">
      <span className="sr-only">Loading your record…</span>
      <div className="space-y-3 motion-safe:animate-pulse" aria-hidden="true">
        <div className="h-3 w-24 rounded bg-muted/15" />
        <div className="h-7 w-64 rounded bg-muted/15" />
        <div className="h-4 w-full max-w-xl rounded bg-muted/10" />
      </div>
      <div className="mt-8 grid gap-3 sm:grid-cols-2 motion-safe:animate-pulse" aria-hidden="true">
        <div className="h-24 rounded-xl border border-muted/10 bg-surface" />
        <div className="h-24 rounded-xl border border-muted/10 bg-surface" />
        <div className="h-24 rounded-xl border border-muted/10 bg-surface" />
        <div className="h-24 rounded-xl border border-muted/10 bg-surface" />
      </div>
    </div>
  );
}
