// FastAPI errors carry `detail` as a string or as {error, message}.
export function errorDetail(j: unknown): string {
  const detail = (j as { detail?: unknown } | null)?.detail;
  if (typeof detail === "string") return detail;
  if (detail && typeof detail === "object") {
    const msg = (detail as { message?: unknown }).message;
    if (typeof msg === "string") return msg;
  }
  return "";
}
