"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";
import type { ConnectorSummary } from "@/lib/api";
import { httpsUrlOrNull } from "@/lib/safeUrl";

function fmtDate(iso: string | null): string {
  if (!iso) return "never";
  try {
    return new Date(iso).toLocaleString();
  } catch {
    return iso;
  }
}

function totalResources(counts: Record<string, number> | null): number {
  if (!counts) return 0;
  return Object.values(counts).reduce((a, b) => a + b, 0);
}

export function ConnectorRow({
  c,
  isInstanceAdmin = false,
}: {
  c: ConnectorSummary;
  // PM #214 Beta 1 patch: only instance admins see the Remove
  // button on unconnected catalog rows. Default false keeps
  // non-admin callers behavior-compatible.
  isInstanceAdmin?: boolean;
}) {
  const router = useRouter();
  const [busy, setBusy] = useState<
    "connect" | "sync" | "disconnect" | "remove" | null
  >(null);
  const [error, setError] = useState<string | null>(null);
  const [syncResult, setSyncResult] = useState<string | null>(null);

  async function startConnect() {
    setBusy("connect");
    setError(null);
    try {
      const r = await fetch(`/api/connectors/${c.slug}/connect`, {
        method: "POST",
        credentials: "include",
      });
      if (!r.ok) {
        let detail = "";
        try {
          const j = await r.json();
          const d = j?.detail;
          const text =
            typeof d === "string" ? d : typeof d?.message === "string" ? d.message : "";
          detail = text ? ` — ${text}` : "";
        } catch {
          /* ignore */
        }
        setError(`Connect failed (HTTP ${r.status})${detail}`);
        return;
      }
      const body = await r.json();
      const target = httpsUrlOrNull(body?.authorize_url);
      if (!target) {
        setError(
          "Connect failed: the provider's sign-in address is not a secure https link. Ask your OwnChart admin to check this provider's settings.",
        );
        return;
      }
      // EHR will redirect back to /api/connectors/callback → /connectors?connected=slug
      window.location.href = target;
    } finally {
      setBusy(null);
    }
  }

  async function sync() {
    if (!c.connection) return;
    setBusy("sync");
    setError(null);
    setSyncResult(null);
    try {
      const r = await fetch(`/api/connectors/${c.connection.id}/sync`, {
        method: "POST",
        credentials: "include",
      });
      if (!r.ok) {
        let detail = "";
        try {
          const j = await r.json();
          detail = typeof j?.detail === "string" ? j.detail : "";
        } catch {
          /* ignore */
        }
        // 409 = the provider session is dead (expired or revoked).
        // The server has already marked the connection, so refresh
        // the row to swap "Sync now" for "Reconnect".
        setError(detail || `Sync failed (HTTP ${r.status})`);
        router.refresh();
        return;
      }
      const body = await r.json();
      setSyncResult(
        `Pulled ${totalResources(body.counts)} resource${
          totalResources(body.counts) === 1 ? "" : "s"
        }; ${body.fact_count} fact${body.fact_count === 1 ? "" : "s"} created.`,
      );
      router.refresh();
    } finally {
      setBusy(null);
    }
  }

  async function disconnect() {
    if (!c.connection) return;
    if (!confirm(`Disconnect ${c.name}? Your tokens will be wiped and the connection marked revoked.`)) return;
    setBusy("disconnect");
    setError(null);
    try {
      const r = await fetch(`/api/connectors/${c.connection.id}/disconnect`, {
        method: "POST",
        credentials: "include",
      });
      if (!r.ok) {
        setError(`Disconnect failed (HTTP ${r.status})`);
        return;
      }
      router.refresh();
    } finally {
      setBusy(null);
    }
  }

  async function remove() {
    // PM #214 Beta 1 patch — remove a typo'd / wrong-URL catalog
    // row. Backend gates this to is_instance_admin; the button is
    // only rendered for admins, but the route is authoritative.
    if (c.connection) return;
    if (
      !confirm(
        "Remove this provider endpoint from the instance catalog? " +
          "This only removes the endpoint row. It does not disconnect " +
          "any patient portal account.",
      )
    ) {
      return;
    }
    setBusy("remove");
    setError(null);
    try {
      const r = await fetch(`/api/connectors/${c.slug}`, {
        method: "DELETE",
        credentials: "include",
      });
      if (r.status === 204) {
        router.refresh();
        return;
      }
      if (r.status === 409) {
        setError(
          "Someone has connected this provider. Disconnect active " +
            "connections first.",
        );
        return;
      }
      if (r.status === 403) {
        setError(
          "Only an instance admin can remove provider catalog rows.",
        );
        return;
      }
      if (r.status === 404) {
        setError("Provider not found (it may already have been removed).");
        return;
      }
      setError(`Remove failed (HTTP ${r.status})`);
    } finally {
      setBusy(null);
    }
  }

  // Connection states (api/ownchart/models/provider_connection.py):
  //   connected — tokens held, last sync fine
  //   error     — tokens held, last sync pulled nothing (outage, 5xx)
  //   expired   — the provider rejected or stopped renewing the token;
  //               only a fresh OAuth round trip fixes it
  //   revoked   — user disconnected; tokens wiped
  const status = c.connection?.status ?? null;
  const hasTokens = status === "connected" || status === "error";
  const needsReconnect = status === "expired";
  const tokenCount = totalResources(c.connection?.cached_resource_counts ?? null);
  const statusText: Record<string, string> = {
    connected: "Connected",
    error: "Last sync failed",
    expired: "Session expired — reconnect to keep syncing",
    revoked: "Disconnected",
  };

  return (
    <li className="rounded-xl border border-muted/15 bg-surface p-4">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0 flex-1">
          <p className="font-medium">{c.name}</p>
          <p className="mt-0.5 text-xs text-muted">
            {c.ehr_vendor || "unknown vendor"}
          </p>
          <p className="mt-0.5 break-all text-xs text-muted">{c.fhir_base}</p>
          {!c.has_client_id && (
            <span className="mt-2 inline-block rounded-md bg-caution/15 px-2 py-0.5 text-xs text-caution">
              client_id not configured
            </span>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2 sm:flex-nowrap sm:gap-2">
          {hasTokens ? (
            <>
              <button
                onClick={sync}
                disabled={busy !== null}
                className="inline-flex min-h-[44px] flex-1 items-center justify-center rounded-lg bg-accent px-4 py-2.5 text-sm text-surface disabled:opacity-50 sm:flex-initial"
              >
                {busy === "sync" ? "Syncing…" : "Sync now"}
              </button>
              <button
                onClick={disconnect}
                disabled={busy !== null}
                className="inline-flex min-h-[44px] flex-1 items-center justify-center rounded-lg border border-muted/30 px-4 py-2.5 text-sm hover:bg-bg disabled:opacity-50 sm:flex-initial"
              >
                {busy === "disconnect" ? "…" : "Disconnect"}
              </button>
            </>
          ) : needsReconnect ? (
            <>
              <button
                onClick={startConnect}
                disabled={busy !== null || !c.has_client_id || !c.enabled}
                className="inline-flex min-h-[44px] flex-1 items-center justify-center rounded-lg bg-accent px-4 py-2.5 text-sm text-surface disabled:opacity-50 sm:flex-initial"
              >
                {busy === "connect" ? "Opening…" : "Reconnect"}
              </button>
              <button
                onClick={disconnect}
                disabled={busy !== null}
                className="inline-flex min-h-[44px] flex-1 items-center justify-center rounded-lg border border-muted/30 px-4 py-2.5 text-sm hover:bg-bg disabled:opacity-50 sm:flex-initial"
              >
                {busy === "disconnect" ? "…" : "Disconnect"}
              </button>
            </>
          ) : (
            <>
              <button
                onClick={startConnect}
                disabled={busy !== null || !c.has_client_id || !c.enabled}
                className="inline-flex min-h-[44px] flex-1 items-center justify-center rounded-lg bg-accent px-4 py-2.5 text-sm text-surface disabled:opacity-50 sm:flex-initial"
              >
                {busy === "connect" ? "Opening…" : "Connect"}
              </button>
              {isInstanceAdmin && (
                <button
                  onClick={remove}
                  disabled={busy !== null}
                  className="inline-flex min-h-[44px] items-center justify-center rounded-lg border border-muted/30 px-3 py-2.5 text-sm text-muted hover:border-warning/60 hover:text-warning disabled:opacity-50"
                  title="Remove this provider endpoint from the instance catalog"
                >
                  {busy === "remove" ? "…" : "Remove"}
                </button>
              )}
            </>
          )}
        </div>
      </div>

      {c.connection && status && (
        <p className="mt-3 text-xs text-muted">
          <span className={status === "connected" ? "text-accent" : "text-caution"}>
            {statusText[status] ?? status}
          </span>
          {c.connection.patient_display_name ? ` · ${c.connection.patient_display_name}` : ""}
          {tokenCount > 0 ? ` · ${tokenCount} resources cached` : ""} · last sync{" "}
          {fmtDate(c.connection.last_synced_at)}
          {hasTokens && !c.connection.has_refresh_token && c.connection.expires_at
            ? ` · access expires ${fmtDate(c.connection.expires_at)} (no refresh token)`
            : ""}
        </p>
      )}
      {c.connection?.last_error && status !== "connected" && (
        <p className="mt-1 text-xs text-caution">{c.connection.last_error}</p>
      )}

      {error && <p className="mt-2 text-sm text-caution">{error}</p>}
      {syncResult && <p className="mt-2 text-sm text-accent">{syncResult}</p>}
    </li>
  );
}
