// pdf_render_status from GET /api/sources/{id} (#21). null/absent means a
// non-PDF source or a PDF rendered before rendering moved to the worker.
export type PdfRenderStatus = "pending" | "rendering" | "completed" | "failed";

export function isRenderInFlight(s: unknown): s is "pending" | "rendering" {
  return s === "pending" || s === "rendering";
}

// Why "Extract facts" is unavailable, matching the API's 409 cases.
// null = extraction may start.
export function extractBlockedReason(s: string | null | undefined): string | null {
  if (isRenderInFlight(s)) {
    return "Available once the pages are ready.";
  }
  if (s === "failed") {
    return "Not available: the pages of this PDF could not be read.";
  }
  return null;
}
