"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";
import type { SettingShape } from "@/lib/api";
import { errorDetail } from "@/lib/errors";

type Props = {
  registry: SettingShape[];
  initialValues: Record<string, unknown>;
  email: string | null;
  phiConsent: boolean;
  demoMode: boolean;
};

// Recorded with each consent change (ownchart#127) so the audit row
// says which wording the person saw. Bump when the copy in
// ConsentControl changes.
const CONSENT_COPY_VERSION = "settings-2026-12-24";

const SECTIONS: { key: string; label: string; blurb: string }[] = [
  {
    key: "profile",
    label: "Profile",
    blurb: "Your account. Read-only in V1.",
  },
  {
    key: "privacy_ai",
    label: "Privacy and AI",
    blurb:
      "Controls how much of your record OwnChart may send to an LLM, and when. Off means no external AI calls.",
  },
  {
    key: "review_discovery",
    label: "Review and Discovery",
    blurb:
      "What lands in your review inbox and how often Discover surfaces new items.",
  },
  {
    key: "display",
    label: "Display",
    blurb: "Theme, units, and timeline density.",
  },
];

export function SettingsClient({
  registry,
  initialValues,
  email,
  phiConsent,
  demoMode,
}: Props) {
  const [values, setValues] = useState<Record<string, unknown>>(initialValues);
  const [saving, setSaving] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function save(key: string, value: unknown) {
    setSaving(key);
    setError(null);
    try {
      const r = await fetch(`/api/settings/user`, {
        method: "PATCH",
        headers: { "content-type": "application/json" },
        credentials: "include",
        body: JSON.stringify({ key, value }),
      });
      if (!r.ok) {
        const detail = await r.text();
        throw new Error(detail || `HTTP ${r.status}`);
      }
      const next = (await r.json()) as { key: string; value: unknown };
      setValues((prev) => ({ ...prev, [next.key]: next.value }));
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setSaving(null);
    }
  }

  return (
    <div className="mt-7 space-y-9">
      {/* Profile section — flat read-only summary. */}
      <section>
        <h2 className="text-xs uppercase tracking-widest text-muted">Profile</h2>
        <p className="mt-1 text-sm text-muted">
          Your account. Read-only in V1.
        </p>
        <dl className="mt-3 grid grid-cols-1 gap-2 rounded-xl border border-muted/15 bg-surface p-4 text-sm sm:grid-cols-[8rem_1fr]">
          <dt className="text-muted">Email</dt>
          <dd className="font-mono text-xs">{email ?? "—"}</dd>
        </dl>
      </section>

      <ConsentControl initialGranted={phiConsent} demoMode={demoMode} />

      {/* AI providers — link out to the BYOK page. Inline editor
          would dwarf the rest of Settings; keep it on its own. */}
      <section>
        <h2 className="text-xs uppercase tracking-widest text-muted">
          Export &amp; Portability
        </h2>
        <p className="mt-1 max-w-2xl text-sm text-muted">
          Download a copy of this record&rsquo;s data &mdash;
          machine-readable JSON, human-readable TXT, or both. PHI;
          links expire after 72 hours.
        </p>
        <a
          href="/settings/export"
          className="mt-3 inline-block rounded-md border border-accent/40 px-3 py-1.5 text-sm text-accent hover:bg-accent/10"
        >
          Manage exports &rarr;
        </a>
      </section>

      <section>
        <h2 className="text-xs uppercase tracking-widest text-muted">
          Records
        </h2>
        <p className="mt-1 max-w-2xl text-sm text-muted">
          The person records you have access to and your role on each.
          Switch between them or review what each role permits.
        </p>
        <a
          href="/settings/records"
          className="mt-3 inline-block rounded-md border border-accent/40 px-3 py-1.5 text-sm text-accent hover:bg-accent/10"
        >
          Manage records →
        </a>
      </section>

      <section>
        <h2 className="text-xs uppercase tracking-widest text-muted">
          AI providers
        </h2>
        <p className="mt-1 max-w-2xl text-sm text-muted">
          Bring your own Anthropic / OpenAI key, or use the
          deployment&apos;s shared key. Sign in with Claude when
          Anthropic exposes it.
        </p>
        <a
          href="/settings/providers"
          className="mt-3 inline-block rounded-md border border-accent/40 px-3 py-1.5 text-sm text-accent hover:bg-accent/10"
        >
          Manage AI providers →
        </a>
      </section>

      <section>
        <h2 className="text-xs uppercase tracking-widest text-muted">
          Calendar sources
        </h2>
        <p className="mt-1 max-w-2xl text-sm text-muted">
          Connected calendars for this record. Privacy mode controls
          what gets stored at ingest; AI exposure is a separate decision.
        </p>
        <a
          href="/settings/calendar"
          className="mt-3 inline-block rounded-md border border-accent/40 px-3 py-1.5 text-sm text-accent hover:bg-accent/10"
        >
          Manage calendar sources →
        </a>
      </section>

      {SECTIONS.filter((s) => s.key !== "profile").map((section) => {
        const items = registry.filter((r) => r.section === section.key);
        if (items.length === 0) return null;
        return (
          <section key={section.key}>
            <h2 className="text-xs uppercase tracking-widest text-muted">
              {section.label}
            </h2>
            <p className="mt-1 max-w-2xl text-sm text-muted">{section.blurb}</p>
            <ul className="mt-3 space-y-3">
              {items.map((s) => (
                <SettingRow
                  key={s.key}
                  setting={s}
                  value={values[s.key]}
                  saving={saving === s.key}
                  onChange={(v) => save(s.key, v)}
                />
              ))}
            </ul>
          </section>
        );
      })}

      {error && (
        <p className="text-sm text-caution">Couldn&apos;t save: {error}</p>
      )}

      <DeleteAccountSection email={email} />
    </div>
  );
}

function ConsentControl({
  initialGranted,
  demoMode,
}: {
  initialGranted: boolean;
  demoMode: boolean;
}) {
  const router = useRouter();
  const [granted, setGranted] = useState(initialGranted);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  async function change(next: boolean) {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const r = await fetch("/api/consent", {
        method: "PUT",
        headers: { "content-type": "application/json" },
        credentials: "include",
        body: JSON.stringify({ granted: next, copy_version: CONSENT_COPY_VERSION }),
      });
      if (!r.ok) {
        const body: unknown = await r.json().catch(() => null);
        setError(
          errorDetail(body) ||
            `Couldn't change this setting (HTTP ${r.status}). Nothing changed.`,
        );
        return;
      }
      const out = (await r.json()) as { granted: boolean };
      setGranted(out.granted);
      setConfirming(false);
      setNotice(
        out.granted
          ? "AI is on. OwnChart can send data to your AI provider, within the LLM privacy mode below."
          : "AI is off. OwnChart will not send anything to an AI provider.",
      );
      // Server components (the app shell, other pages) read consent too.
      router.refresh();
    } catch {
      setError("Something went wrong. Check your connection and try again.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <section id="ai-consent">
      <h2 className="text-xs uppercase tracking-widest text-muted">
        AI and your health information
      </h2>
      <div className="mt-3 rounded-xl border border-muted/15 bg-surface p-4 text-sm">
        <div className="flex flex-wrap items-baseline justify-between gap-3">
          <div className="max-w-2xl">
            <p className="font-medium">
              Send health information to an AI provider:{" "}
              {granted ? (
                <span className="text-evidence">On</span>
              ) : (
                <span className="text-caution">Off</span>
              )}
            </p>
            <p className="mt-1 text-muted">
              {granted
                ? "Extraction, summaries and Ask can send parts of your record to the AI provider configured for this instance. LLM privacy mode below limits how much."
                : "Nothing is sent to an AI provider. You can still view, correct and export your records. Extraction, summaries and Ask stay off."}
            </p>
          </div>
          {!confirming && (
            <button
              type="button"
              disabled={busy || demoMode}
              onClick={() => {
                setConfirming(true);
                setNotice(null);
                setError(null);
              }}
              className={
                "rounded-md border px-3 py-1.5 text-sm disabled:opacity-50 " +
                (granted
                  ? "border-caution/40 text-caution hover:bg-caution/10"
                  : "border-accent/40 text-accent hover:bg-accent/10")
              }
            >
              {granted ? "Turn off AI…" : "Turn on AI…"}
            </button>
          )}
        </div>

        {demoMode && (
          <p className="mt-3 text-muted">
            The public demo keeps AI on so you can try Ask. You can change
            this on your own OwnChart instance.
          </p>
        )}

        {confirming && !demoMode && (
          <div className="mt-4 rounded-lg border border-muted/20 bg-bg/40 p-3">
            {granted ? (
              <p>
                Turn off AI? OwnChart stops sending anything to AI providers.
                A job already running stops at its next AI request. Your
                records stay as they are.
              </p>
            ) : (
              <>
                <p>Turn on AI? OwnChart may send your AI provider:</p>
                <ul className="mt-2 list-disc space-y-1 pl-6 text-muted">
                  <li>page images and OCR text from your documents,</li>
                  <li>extracted clinical context and your annotations,</li>
                  <li>your questions and the evidence excerpts found for them.</li>
                </ul>
                <p className="mt-2 text-muted">
                  The provider&apos;s retention and security terms apply to
                  what is sent. LLM privacy mode below limits how much.
                </p>
              </>
            )}
            <div className="mt-3 flex gap-2">
              <button
                type="button"
                disabled={busy}
                onClick={() => change(!granted)}
                className={
                  "rounded-md border px-4 py-2 text-sm font-medium disabled:opacity-50 " +
                  (granted
                    ? "border-caution/50 bg-caution/10 text-caution hover:bg-caution/20"
                    : "border-accent/50 bg-accent/10 text-accent hover:bg-accent/20")
                }
              >
                {busy ? "Saving…" : granted ? "Turn off AI" : "Turn on AI"}
              </button>
              <button
                type="button"
                disabled={busy}
                onClick={() => {
                  setConfirming(false);
                  setError(null);
                }}
                className="rounded-md border border-muted/30 px-4 py-2 text-sm text-muted hover:bg-muted/10"
              >
                Cancel
              </button>
            </div>
          </div>
        )}

        <div aria-live="polite">
          {notice && <p className="mt-3 text-evidence">{notice}</p>}
          {error && <p className="mt-3 text-caution">{error}</p>}
        </div>
      </div>
    </section>
  );
}

function DeleteAccountSection({ email }: { email: string | null }) {
  const [open, setOpen] = useState(false);
  const [confirmEmail, setConfirmEmail] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const emailMatches =
    !!email && confirmEmail.trim().toLowerCase() === email.toLowerCase();
  const canDelete = emailMatches && password.length > 0 && !busy;

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setError(null);
    if (!emailMatches) {
      setError("Type your account email exactly to confirm.");
      return;
    }
    setBusy(true);
    try {
      const r = await fetch("/api/account", {
        method: "DELETE",
        headers: { "content-type": "application/json" },
        credentials: "include",
        body: JSON.stringify({ current_password: password }),
      });
      if (r.status === 204) {
        // Session cookie was cleared server-side. Hard-navigate so no stale
        // client state survives into the confirmation page.
        window.location.assign("/account-deleted");
        return;
      }
      if (r.status === 403 || r.status === 409) {
        // 403 is a wrong password or the read-only demo; 409 is the last
        // admin with other users still on the instance. Show the API's
        // own message so the person knows which.
        const body: unknown = await r.json().catch(() => null);
        const message = errorDetail(body);
        if (message) {
          setError(message);
        } else if (r.status === 403) {
          setError("That password is incorrect.");
        } else {
          setError(`Couldn't delete your account (HTTP ${r.status}).`);
        }
      } else {
        setError(`Couldn't delete your account (HTTP ${r.status}).`);
      }
    } catch {
      setError("Something went wrong. Check your connection and try again.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <section>
      <h2 className="text-xs uppercase tracking-widest text-caution">
        Danger zone
      </h2>
      <p className="mt-1 max-w-2xl text-sm text-muted">
        Delete your account and the data you solely own. Records shared with
        another owner survive; everything only you own is permanently erased.
        This can&rsquo;t be undone.
      </p>

      {!open ? (
        <button
          type="button"
          onClick={() => setOpen(true)}
          className="mt-3 inline-block rounded-md border border-caution/40 px-3 py-1.5 text-sm text-caution hover:bg-caution/10"
        >
          Delete account…
        </button>
      ) : (
        <form
          onSubmit={submit}
          className="mt-3 max-w-md space-y-3 rounded-xl border border-caution/30 bg-surface p-4"
        >
          <label className="block text-sm">
            Type your email (<span className="font-mono text-xs">{email ?? "—"}</span>) to confirm
            <input
              type="email"
              autoComplete="off"
              autoCapitalize="none"
              spellCheck={false}
              value={confirmEmail}
              onChange={(e) => setConfirmEmail(e.target.value)}
              className="mt-1 w-full rounded-md border border-muted/30 bg-bg/40 px-3 py-2 text-sm"
            />
          </label>
          <label className="block text-sm">
            Current password
            <input
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              className="mt-1 w-full rounded-md border border-muted/30 bg-bg/40 px-3 py-2 text-sm"
            />
          </label>

          {error && <p className="text-sm text-caution">{error}</p>}

          <div className="flex gap-2">
            <button
              type="submit"
              disabled={!canDelete}
              className="rounded-md border border-caution/50 bg-caution/10 px-4 py-2 text-sm font-medium text-caution transition-colors hover:bg-caution/20 disabled:opacity-50"
            >
              {busy ? "Deleting…" : "Permanently delete my account"}
            </button>
            <button
              type="button"
              onClick={() => {
                setOpen(false);
                setError(null);
                setConfirmEmail("");
                setPassword("");
              }}
              className="rounded-md border border-muted/30 px-4 py-2 text-sm text-muted hover:bg-muted/10"
            >
              Cancel
            </button>
          </div>
        </form>
      )}
    </section>
  );
}

function SettingRow({
  setting,
  value,
  saving,
  onChange,
}: {
  setting: SettingShape;
  value: unknown;
  saving: boolean;
  onChange: (v: unknown) => void;
}) {
  return (
    <li className="rounded-xl border border-muted/15 bg-surface p-4">
      <div className="flex flex-wrap items-baseline justify-between gap-3">
        <div>
          <p className="font-medium">{setting.label}</p>
          <p className="mt-1 max-w-2xl text-sm text-muted">
            {setting.description}
          </p>
        </div>
        <div className="text-right">
          <Control
            setting={setting}
            value={value}
            disabled={!setting.ui_writable || saving}
            onChange={onChange}
          />
        </div>
      </div>
      <div className="mt-3 flex flex-wrap gap-2 text-[10px] uppercase tracking-widest text-muted">
        <SourceLabel storage={setting.storage} />
        {setting.phi_sensitive && (
          <span className="rounded-md bg-caution/15 px-1.5 py-0.5 text-caution">
            PHI-sensitive
          </span>
        )}
        {setting.requires_restart && (
          <span className="rounded-md bg-muted/10 px-1.5 py-0.5">
            Restart required
          </span>
        )}
        {setting.admin_lockable && (
          <span className="rounded-md bg-muted/10 px-1.5 py-0.5">
            Admin-lockable
          </span>
        )}
        {saving && <span className="text-muted">Saving…</span>}
      </div>
    </li>
  );
}

function SourceLabel({ storage }: { storage: string }) {
  if (storage === "database") {
    return (
      <span className="rounded-md bg-muted/10 px-1.5 py-0.5">
        Stored in your profile
      </span>
    );
  }
  if (storage === "config_file") {
    return (
      <span className="rounded-md bg-muted/10 px-1.5 py-0.5">
        Stored in config/ownchart.yaml
      </span>
    );
  }
  return (
    <span className="rounded-md bg-muted/10 px-1.5 py-0.5">
      Stored: {storage}
    </span>
  );
}

function Control({
  setting,
  value,
  disabled,
  onChange,
}: {
  setting: SettingShape;
  value: unknown;
  disabled: boolean;
  onChange: (v: unknown) => void;
}) {
  if (setting.type === "boolean") {
    const checked = Boolean(value);
    return (
      <button
        type="button"
        disabled={disabled}
        onClick={() => onChange(!checked)}
        className={
          "inline-flex h-7 w-12 items-center rounded-full transition-colors disabled:opacity-50 " +
          (checked ? "bg-accent" : "bg-muted/30")
        }
        aria-pressed={checked}
        aria-label={setting.label}
      >
        <span
          className={
            "inline-block h-5 w-5 transform rounded-full bg-surface shadow transition-transform " +
            (checked ? "translate-x-6" : "translate-x-1")
          }
        />
      </button>
    );
  }
  if (setting.type === "enum") {
    return (
      <select
        disabled={disabled}
        aria-label={setting.label}
        value={String(value ?? "")}
        onChange={(e) => onChange(e.target.value)}
        className="rounded-md border border-muted/30 bg-surface px-2 py-1 text-sm disabled:opacity-50"
      >
        {setting.choices.map((c) => (
          <option key={String(c)} value={String(c)}>
            {String(c).replace(/_/g, " ")}
          </option>
        ))}
      </select>
    );
  }
  if (setting.type === "integer") {
    return (
      <input
        type="number"
        disabled={disabled}
        aria-label={setting.label}
        defaultValue={Number(value ?? 0)}
        onBlur={(e) => {
          const v = Number(e.target.value);
          if (Number.isFinite(v)) onChange(v);
        }}
        className="w-24 rounded-md border border-muted/30 bg-surface px-2 py-1 text-right text-sm disabled:opacity-50"
      />
    );
  }
  return (
    <input
      type="text"
      disabled={disabled}
      aria-label={setting.label}
      defaultValue={String(value ?? "")}
      onBlur={(e) => onChange(e.target.value)}
      className="w-48 rounded-md border border-muted/30 bg-surface px-2 py-1 text-sm disabled:opacity-50"
    />
  );
}
