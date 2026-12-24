// Navigation targets that come from the API (OAuth authorize URLs) are
// checked before the browser follows them: a `javascript:` or `data:`
// URL assigned to window.location runs in OwnChart's origin.
export function httpsUrlOrNull(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  try {
    const u = new URL(raw);
    return u.protocol === "https:" ? u.href : null;
  } catch {
    return null;
  }
}
