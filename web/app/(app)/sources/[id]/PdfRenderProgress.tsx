"use client";

import { useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { isRenderInFlight } from "./pdfRenderStatus";

// The render + OCR job (#21) usually finishes in seconds; a long scan
// can take minutes. Poll every 3 s for up to 10 minutes, then stop and
// tell the user to reload rather than poll an abandoned page forever.
const POLL_MS = 3000;
const MAX_POLL_MS = 10 * 60 * 1000;
const REQUEST_TIMEOUT_MS = 15000;

type Phase = "polling" | "finished" | "gave_up" | "lost_access";

export function PdfRenderProgress({
  sourceId,
  status,
}: {
  sourceId: string;
  status: "pending" | "rendering";
}) {
  const router = useRouter();
  const [current, setCurrent] = useState(status);
  const [phase, setPhase] = useState<Phase>("polling");
  const refreshed = useRef(false);

  useEffect(() => {
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    const deadline = Date.now() + MAX_POLL_MS;
    let inflight: AbortController | null = null;

    async function tick() {
      if (stopped) return;
      // A hung request must not stall the loop: abort it after 15 s and
      // count it like any other failed poll.
      const req = new AbortController();
      inflight = req;
      const reqTimer = setTimeout(() => req.abort(), REQUEST_TIMEOUT_MS);
      try {
        const r = await fetch(`/api/sources/${encodeURIComponent(sourceId)}`, {
          credentials: "include",
          cache: "no-store",
          signal: req.signal,
        });
        if (stopped) return;
        if (r.status === 401 || r.status === 403 || r.status === 404) {
          setPhase("lost_access");
          return;
        }
        if (r.ok) {
          const j = (await r.json()) as { pdf_render_status?: unknown };
          if (stopped) return;
          const next = j?.pdf_render_status;
          if (isRenderInFlight(next)) {
            setCurrent(next);
          } else {
            // completed, failed, or absent: the server page renders the
            // final state (pages, OCR summary, pdf → fax_pdf refinement).
            setPhase("finished");
            if (!refreshed.current) {
              refreshed.current = true;
              router.refresh();
            }
            return;
          }
        }
        // 5xx and network errors fall through and retry until the cap.
      } catch {
        if (stopped) return;
      } finally {
        clearTimeout(reqTimer);
        inflight = null;
      }
      if (Date.now() >= deadline) {
        setPhase("gave_up");
        return;
      }
      timer = setTimeout(tick, POLL_MS);
    }

    timer = setTimeout(tick, POLL_MS);
    return () => {
      stopped = true;
      inflight?.abort();
      if (timer) clearTimeout(timer);
    };
  }, [sourceId, router]);

  let message: string;
  if (phase === "finished") {
    message = "Processing finished. Reload if this page did not update.";
  } else if (phase === "gave_up") {
    message =
      "Still preparing pages after 10 minutes. Reload the page to check again.";
  } else if (phase === "lost_access") {
    message = "OwnChart can no longer check this source. Reload the page.";
  } else if (current === "pending") {
    message = "Waiting to render pages and run OCR. This page updates when it finishes.";
  } else {
    message = "Rendering pages and running OCR. This page updates when it finishes.";
  }

  return (
    <p role="status" aria-live="polite" className="mt-1 flex items-center gap-2 text-sm text-ink">
      {phase === "polling" && (
        <span
          aria-hidden="true"
          className="inline-block h-2 w-2 shrink-0 rounded-full bg-accent motion-safe:animate-pulse"
        />
      )}
      {message}
    </p>
  );
}
