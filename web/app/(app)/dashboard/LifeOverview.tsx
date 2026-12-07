"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import type { TimelineBucket, TimelineResponse } from "@/lib/api";

// The year strip loads in the browser, not during server render.
// Home used to give /api/timeline 2.5 s inside SSR; on a record with a
// few hundred thousand wearable readings the year aggregation takes
// longer, so the preview always showed "Couldn't load" (ownchart#25).
// Loading here lets the rest of Home render at once, gives the request
// the time it needs, and offers a retry when it really fails.

const TIMEOUT_MS = 45_000;

type State =
  | { kind: "loading" }
  // retrying: a retry is in flight; the error stays on screen so the
  // Retry button keeps keyboard focus instead of unmounting.
  | { kind: "error"; message: string; retrying: boolean }
  | { kind: "ready"; timeline: TimelineResponse };

function fmtNum(n: number): string {
  return n.toLocaleString();
}

function describeFailure(e: unknown, status?: number): string {
  if (status === 401) return "Your session ended. Sign in again to see the year strip.";
  if (status !== undefined) return `The timeline service returned an error (HTTP ${status}).`;
  if (e instanceof DOMException && e.name === "AbortError") {
    return "The timeline took too long to respond.";
  }
  return "The timeline could not be reached.";
}

export function LifeOverview() {
  const [state, setState] = useState<State>({ kind: "loading" });
  const [attempt, setAttempt] = useState(0);

  const retry = useCallback(() => setAttempt((n) => n + 1), []);

  useEffect(() => {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), TIMEOUT_MS);
    let cancelled = false;
    setState((prev) =>
      prev.kind === "error" ? { ...prev, retrying: true } : { kind: "loading" },
    );
    (async () => {
      try {
        const r = await fetch("/api/timeline?grain=year", {
          credentials: "same-origin",
          cache: "no-store",
          signal: ctrl.signal,
        });
        if (!r.ok) {
          if (!cancelled) setState({
            kind: "error",
            message: describeFailure(null, r.status),
            retrying: false,
          });
          return;
        }
        const timeline = (await r.json()) as TimelineResponse;
        if (!cancelled) setState({ kind: "ready", timeline });
      } catch (e) {
        if (!cancelled) {
          setState({ kind: "error", message: describeFailure(e), retrying: false });
        }
      } finally {
        clearTimeout(timer);
      }
    })();
    return () => {
      cancelled = true;
      clearTimeout(timer);
      ctrl.abort();
    };
  }, [attempt]);

  if (state.kind === "loading") {
    return (
      <p className="mt-3 text-sm text-muted" role="status" aria-live="polite">
        Loading the year strip…
      </p>
    );
  }

  if (state.kind === "error") {
    return (
      <div className="mt-3 text-sm" role="alert">
        <p className="text-caution">Couldn&apos;t load the year strip. {state.message}</p>
        <div className="mt-2 flex flex-wrap gap-3">
          <button
            type="button"
            onClick={state.retrying ? undefined : retry}
            aria-disabled={state.retrying}
            className="rounded-md border border-muted/30 px-3 py-1.5 hover:bg-muted/5 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent"
          >
            {state.retrying ? "Retrying…" : "Retry"}
          </button>
          <Link
            href="/timeline"
            className="rounded-md border border-muted/30 px-3 py-1.5 hover:bg-muted/5 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent"
          >
            Open the full timeline
          </Link>
        </div>
      </div>
    );
  }

  const buckets = state.timeline.buckets;
  if (buckets.length === 0) {
    return (
      <p className="mt-3 text-sm text-muted">
        No dated events yet. As facts get dates attached, the year strip will
        fill in.
      </p>
    );
  }

  let totalClinical = 0;
  let totalWearable = 0;
  let totalSources = 0;
  for (const b of buckets) {
    totalClinical += b.clinical.event_count;
    totalWearable += b.wearable.fact_count;
    totalSources += b.source.document_count;
  }

  return (
    <>
      <p className="mt-2 text-sm text-muted">
        <span className="text-ink tabular-nums">{fmtNum(buckets.length)}</span>{" "}
        year{buckets.length === 1 ? "" : "s"} ·{" "}
        <span className="text-ink tabular-nums">{fmtNum(totalClinical)}</span>{" "}
        clinical records ·{" "}
        <span className="text-ink tabular-nums">{fmtNum(totalWearable)}</span>{" "}
        wearable readings ·{" "}
        <span className="text-ink tabular-nums">{fmtNum(totalSources)}</span>{" "}
        source files.
      </p>
      {/* Oldest → newest left to right. Scrolls horizontally on narrow
          screens; cells stay the same width so the lanes line up. */}
      <div className="mt-4 -mx-1 overflow-x-auto pb-2">
        <ul className="flex min-w-full gap-1 px-1">
          {buckets.map((b) => (
            <YearCell key={b.start} bucket={b} />
          ))}
        </ul>
      </div>
      <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted">
        <span className="inline-flex items-center gap-1.5">
          <span aria-hidden="true" className="inline-block h-2 w-2 rounded-sm bg-ink" /> clinical
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span aria-hidden="true" className="inline-block h-2 w-2 rounded-sm bg-evidence" /> wearable
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span aria-hidden="true" className="inline-block h-2 w-2 rounded-sm bg-accent" /> source files
        </span>
        <span className="ml-auto text-muted/70">Select a year to open it on the timeline.</span>
      </div>
    </>
  );
}

function YearCell({ bucket }: { bucket: TimelineBucket }) {
  const year = new Date(bucket.start).getUTCFullYear();
  // Square-rooted and capped so a year with 30k wearable readings does
  // not dwarf a year with one clinical record, and 1 still differs from 0.
  const intensity = (n: number, cap: number) =>
    n === 0 ? 0 : Math.min(1, Math.sqrt(n) / Math.sqrt(cap));
  const cIn = intensity(bucket.clinical.event_count, 50);
  const wIn = intensity(bucket.wearable.fact_count, 50_000);
  const sIn = intensity(bucket.source.document_count, 30);
  const summary =
    `${year}: ${fmtNum(bucket.clinical.event_count)} clinical records, ` +
    `${fmtNum(bucket.wearable.fact_count)} wearable readings, ` +
    `${fmtNum(bucket.source.document_count)} source files`;
  const any =
    bucket.clinical.event_count + bucket.wearable.fact_count + bucket.source.document_count > 0;

  return (
    <li className="min-w-[3.25rem] flex-1">
      <a
        href={`/timeline#year-${year}`}
        aria-label={summary}
        title={summary}
        className="block rounded-md border border-muted/15 bg-surface p-2 text-center hover:border-accent/40 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent"
      >
        <span className="block font-mono text-xs tabular-nums text-muted">
          {String(year).slice(-2)}
        </span>
        <span className="mt-1 flex items-end justify-center gap-0.5">
          <LaneBar intensity={cIn} colorClass="bg-ink" />
          <LaneBar intensity={wIn} colorClass="bg-evidence" />
          <LaneBar intensity={sIn} colorClass="bg-accent" />
        </span>
        <span
          className={
            "mt-1 block text-[10px] tabular-nums " + (any ? "text-muted" : "text-muted/40")
          }
        >
          {/* Clinical records only: adding source files or wearable
              readings to one number mixed units. */}
          {bucket.clinical.event_count > 0 ? fmtNum(bucket.clinical.event_count) : "—"}
        </span>
      </a>
    </li>
  );
}

function LaneBar({ intensity, colorClass }: { intensity: number; colorClass: string }) {
  const heightPx = Math.max(2, Math.round(intensity * 14));
  const opacity = intensity === 0 ? 0.15 : 0.4 + intensity * 0.6;
  return (
    <span
      aria-hidden="true"
      className={`inline-block w-1 rounded-sm ${colorClass}`}
      style={{ height: `${heightPx}px`, opacity }}
    />
  );
}
