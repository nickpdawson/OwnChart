"use client";

import { useCallback, useEffect, useState } from "react";

// Owner-only list of who can see a record, with "Revoke access"
// (ownchart#117). Loaded on demand from
// GET /api/invitations/records/{id}/members; the API refuses
// non-owners, so this is only rendered on cards the caller owns.

type Member = {
  id: string;
  user_id: string;
  email: string;
  display_name: string | null;
  role: "owner" | "caregiver" | "viewer";
  granted_at: string;
  is_self: boolean;
  is_record_subject: boolean;
};

function roleLabel(role: Member["role"]): string {
  if (role === "owner") return "Owner";
  if (role === "caregiver") return "Caregiver";
  return "Viewer";
}

async function errorMessage(r: Response, fallback: string): Promise<string> {
  try {
    const body = await r.json();
    const detail = body?.detail;
    if (typeof detail === "object" && detail?.message) return detail.message;
    if (typeof detail === "string") return detail;
  } catch {
    /* fall through */
  }
  return `${fallback} (HTTP ${r.status}).`;
}

function fmtDate(iso: string): string {
  try {
    return new Date(iso).toLocaleDateString();
  } catch {
    return iso;
  }
}

export function RecordMembersPanel({
  recordId,
  recordName,
}: {
  recordId: string;
  recordName: string;
}) {
  const [members, setMembers] = useState<Member[] | null>(null);
  const [loading, setLoading] = useState(false);
  const [revoking, setRevoking] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const r = await fetch(
        `/api/invitations/records/${encodeURIComponent(recordId)}/members`,
        { credentials: "include" },
      );
      if (!r.ok) {
        setError(await errorMessage(r, "Could not load who has access"));
        return;
      }
      setMembers((await r.json()) as Member[]);
    } catch {
      setError("Network error while loading who has access. Try again.");
    } finally {
      setLoading(false);
    }
  }, [recordId]);

  useEffect(() => {
    void load();
  }, [load]);

  const ownerCount = (members ?? []).filter((m) => m.role === "owner").length;

  async function revoke(m: Member) {
    const who = m.display_name || m.email;
    const ok = confirm(
      `Revoke ${who}'s access to ${recordName}? They lose access right away. ` +
        "To give it back, send a new invitation.",
    );
    if (!ok) return;
    setRevoking(m.id);
    setError(null);
    try {
      const r = await fetch(
        `/api/invitations/records/${encodeURIComponent(recordId)}/members/${encodeURIComponent(m.id)}`,
        { method: "DELETE", credentials: "include" },
      );
      if (!r.ok) {
        setError(await errorMessage(r, "Could not revoke access"));
        return;
      }
      setMembers((prev) => (prev ?? []).filter((x) => x.id !== m.id));
    } catch {
      setError("Network error while revoking access. Refresh and check the list.");
    } finally {
      setRevoking(null);
    }
  }

  function blockedReason(m: Member): string | null {
    if (m.is_record_subject) {
      return m.is_self
        ? "This is your own record. You can't be removed from it."
        : "This is their own record. They can't be removed from it.";
    }
    if (m.role === "owner" && ownerCount <= 1) {
      return "A record must keep at least one owner.";
    }
    if (m.is_self) {
      return "You can't remove yourself. Ask another owner.";
    }
    return null;
  }

  return (
    <div className="mt-3 border-t border-muted/15 pt-3">
      <p className="text-xs uppercase tracking-widest text-muted">
        Who has access
      </p>
      {loading && members === null && (
        <p className="mt-2 text-sm text-muted">Loading…</p>
      )}
      {members !== null && (
        <ul className="mt-2 space-y-2">
          {members.map((m) => {
            const reason = blockedReason(m);
            return (
              <li
                key={m.id}
                className="flex items-start justify-between gap-3 text-sm"
              >
                <div className="min-w-0">
                  <p className="truncate text-ink">
                    {m.display_name || m.email}
                    {m.is_self && " (you)"}
                  </p>
                  <p className="text-xs text-muted">
                    {roleLabel(m.role)}
                    {m.display_name && ` · ${m.email}`} · since{" "}
                    {fmtDate(m.granted_at)}
                  </p>
                </div>
                <div className="shrink-0 text-right">
                  <button
                    type="button"
                    onClick={() => revoke(m)}
                    disabled={reason !== null || revoking !== null}
                    aria-describedby={reason ? `revoke-why-${m.id}` : undefined}
                    className="rounded-md border border-warning/40 px-2.5 py-1 text-xs text-warning transition-colors hover:bg-warning/10 disabled:cursor-not-allowed disabled:opacity-50"
                  >
                    {revoking === m.id ? "Revoking…" : "Revoke access"}
                  </button>
                  {reason && (
                    <p
                      id={`revoke-why-${m.id}`}
                      className="mt-1 max-w-[14rem] text-xs text-muted"
                    >
                      {reason}
                    </p>
                  )}
                </div>
              </li>
            );
          })}
        </ul>
      )}
      {error && (
        <p
          role="alert"
          className="mt-2 rounded-md border border-warning/30 bg-warning/10 px-3 py-2 text-sm text-warning"
        >
          {error}
        </p>
      )}
    </div>
  );
}
