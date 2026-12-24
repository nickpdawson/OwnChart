import Link from "next/link";
import { DemoTour } from "./DemoTour";
import { InsightCard } from "./InsightCard";
import { LifeOverview } from "./LifeOverview";
import { AiConsentNotice } from "../AiConsentNotice";
import { AskQuestionButton } from "@/components/AskQuestionButton";
import { formatSourceLabels } from "@/lib/formatSources";
import {
  getDashboardStats,
  getHomeAiPartner,
  getHomeEvents,
  getInstanceInfo,
  getMe,
  type HomeAiPartner,
  type HomeDateStatus,
  type HomeEvent,
  type HomeEventsResponse,
  type HomeNoticing,
  type SignalStrength,
  type StreamFreshness,
} from "@/lib/api";

export const dynamic = "force-dynamic";

// Per docs/06 §50: home should not lead with raw-source telemetry.
// Sections: headline, insight, Continue exploring, saved events,
// Recently added / Scheduled (one card per real event, ownchart#25),
// Where your data comes from (per-stream freshness), Life overview
// (loaded in the browser), What's worth noticing, Questions to ask.

const STRENGTH_BADGE: Record<SignalStrength, string> = {
  strong: "bg-accent/15 text-accent",
  moderate: "bg-evidence/15 text-evidence",
  needs_review: "bg-caution/15 text-caution",
};

const STRENGTH_LABEL: Record<SignalStrength, string> = {
  strong: "Many records",
  moderate: "More than usual",
  needs_review: "Needs a look",
};

// Shown next to an event's date. "occurred" carries no qualifier: the
// source gave an occurrence date and the date is shown as-is.
const DATE_STATUS_LABEL: Record<HomeDateStatus, string | null> = {
  scheduled: "Scheduled",
  occurred: null,
  patient_set: "Date you set",
  approximate: "Approximate date",
  uncertain: "Date uncertain",
};

function fmtDate(iso: string, month: "long" | "short" = "short"): string {
  return new Date(iso).toLocaleDateString(undefined, {
    year: "numeric",
    month,
    day: "numeric",
  });
}

function typeWord(e: HomeEvent): string {
  return (e.fact_types[0] ?? "event").replace(/_/g, " ");
}

function sourceNames(e: HomeEvent): string[] {
  return formatSourceLabels(e.sources.map((s) => s.source_label));
}

function recordCount(e: HomeEvent): number {
  return e.sources.reduce((n, s) => n + s.record_count, 0);
}

export default async function DashboardPage() {
  // Fetch home modules in parallel. A failure on any one shouldn't
  // blank the whole home — render what we can, surface the error
  // inline. The year strip loads in the browser (LifeOverview).
  const [statsR, eventsR, meR, partnerR, instanceR] = await Promise.allSettled([
    getDashboardStats(),
    getHomeEvents(6),
    getMe(),
    // Cached insight only: a cold model call must never hold up this
    // render or the redirect after sign-in (ownchart#135). InsightCard
    // builds today's insight from the browser when it is pending.
    getHomeAiPartner({ cachedOnly: true }),
    getInstanceInfo(),
  ]);

  const stats = statsR.status === "fulfilled" ? statsR.value : null;
  const events: HomeEventsResponse | null =
    eventsR.status === "fulfilled" ? eventsR.value : null;
  const me = meR.status === "fulfilled" ? meR.value : null;
  const partner: HomeAiPartner | null =
    partnerR.status === "fulfilled" ? partnerR.value : null;
  const recentEpisodes = partner?.recent_episodes ?? [];
  const isDemo =
    instanceR.status === "fulfilled" && !!instanceR.value?.demo_mode;
  const headline = events?.headline ?? null;
  const recent = events?.recent ?? [];
  const upcoming = events?.upcoming ?? [];

  const isEmpty =
    stats !== null &&
    stats.source_count === 0 &&
    stats.facts.total === 0;

  if (isEmpty) {
    return (
      <div className="max-w-4xl">
        <p className="text-sm uppercase tracking-widest text-muted">Home</p>
        <h1 className="mt-2 font-serif text-3xl">Your living record — empty</h1>
        <p className="mt-4 max-w-2xl text-muted">
          Once you ingest your first source — a fax PDF, a CCDA, an Apple
          Health export, or a connected EHR — a global timeline will appear
          here, alongside Discover items as the system finds patterns.
        </p>
        <div className="mt-6 flex flex-wrap gap-3 text-sm">
          <Link
            href="/sources"
            className="rounded-md border border-muted/30 px-3 py-1.5 hover:bg-muted/5"
          >
            Open evidence vault →
          </Link>
          <Link
            href="/connectors"
            className="rounded-md border border-muted/30 px-3 py-1.5 hover:bg-muted/5"
          >
            Connect an EHR →
          </Link>
        </div>
      </div>
    );
  }

  // Suggested questions are deterministic and shaped by what data
  // exists — we never invent a topic the user doesn't have.
  const suggestedQuestions = buildSuggestedQuestions({
    headline,
    topicNames: (stats?.topics ?? []).map((t) => t.name),
  });

  return (
    <div className="max-w-4xl">
      <p className="text-sm uppercase tracking-widest text-muted">Home</p>
      <h1 className="mt-2 font-serif text-3xl">Your living record</h1>
      <Headline events={events} isDemo={isDemo} />

      <DemoTour demoMode={isDemo} />

      {me && !me.phi_consent_granted ? (
        <AiConsentNotice feature="The daily insight on Home" />
      ) : (
        <InsightCard
          initial={partner?.insight ?? null}
          pending={partner?.insight_pending === true}
        />
      )}

      {/* --- Continue exploring ----------------------------------------- */}
      {stats && stats.topics.length > 0 && (
        <section className="mt-10">
          <div className="flex items-baseline justify-between gap-3">
            <h2 className="font-serif text-xl">Continue exploring</h2>
            <Link
              href="/topics"
              className="text-sm text-muted underline-offset-4 hover:underline"
            >
              All dossiers →
            </Link>
          </div>
          <p className="mt-1 text-sm text-muted">
            Topics with evidence in your record. Each dossier collects facts,
            sources, and timeline context for one part of your health.
          </p>
          <ul className="mt-3 grid gap-3 sm:grid-cols-2">
            {stats.topics.slice(0, 6).map((t) => (
              <li key={t.id}>
                <Link
                  href={`/dossier/${t.slug}` as const}
                  className="block rounded-xl border border-muted/15 bg-surface p-4 hover:border-accent/40"
                >
                  <h3 className="font-serif text-base">{t.name}</h3>
                  {t.description && (
                    <p className="mt-1 line-clamp-2 text-sm text-muted">
                      {t.description}
                    </p>
                  )}
                </Link>
              </li>
            ))}
          </ul>
        </section>
      )}

      {/* --- Saved events ------------------------------------------------ */}
      {recentEpisodes.length > 0 && (
        <section className="mt-10">
          <div className="flex items-baseline justify-between gap-3">
            <h2 className="font-serif text-xl">Your episodes</h2>
            <Link
              href="/chat"
              className="text-sm text-muted underline-offset-4 hover:underline"
            >
              Start a new thread →
            </Link>
          </div>
          <p className="mt-1 text-sm text-muted">
            Life moments you&apos;ve saved from chat threads. Each one
            keeps its members, narrative, and follow-up questions.
          </p>
          <ul className="mt-3 grid gap-2 sm:grid-cols-2">
            {recentEpisodes.map((e) => {
              const kinds = (e.kinds?.length ? e.kinds : [e.kind]).map((k) =>
                k.replace(/_/g, " "),
              );
              return (
                <li key={e.id}>
                  <a
                    href={`/episode/${e.id}`}
                    className="block rounded-xl border border-accent/30 bg-accent/5 p-4 hover:border-accent/60"
                  >
                    <div className="flex flex-wrap items-baseline gap-x-2">
                      <span className="text-[10px] uppercase tracking-widest text-accent">
                        {kinds.join(" · ")}
                      </span>
                      {e.date_start && (
                        <span className="font-mono text-xs tabular-nums text-muted">
                          {fmtDate(e.date_start)}
                        </span>
                      )}
                    </div>
                    <p className="mt-1 font-serif text-base text-ink">
                      {e.title}
                    </p>
                    {e.summary && (
                      <p className="mt-1 line-clamp-2 text-sm text-muted">
                        {e.summary}
                      </p>
                    )}
                    {e.duplicate_ids?.length > 0 && (
                      <p className="mt-1 text-xs text-muted">
                        Saved {e.duplicate_ids.length + 1} times; shown once.
                      </p>
                    )}
                  </a>
                </li>
              );
            })}
          </ul>
        </section>
      )}

      {/* --- Scheduled ---------------------------------------------------- */}
      {upcoming.length > 0 && (
        <section className="mt-10" aria-labelledby="home-scheduled">
          <h2 id="home-scheduled" className="font-serif text-xl">
            Scheduled
          </h2>
          <p className="mt-1 text-sm text-muted">
            Dated in the future in your records. A scheduled date is a plan,
            not a record that it happened.
          </p>
          <EventCards events={upcoming} />
        </section>
      )}

      {/* --- Recently added ---------------------------------------------- */}
      {recent.length > 0 && (
        <section className="mt-10" aria-labelledby="home-recent">
          <div className="flex items-baseline justify-between gap-3">
            <h2 id="home-recent" className="font-serif text-xl">
              Recently added
            </h2>
            <Link
              href="/timeline"
              className="text-sm text-muted underline-offset-4 hover:underline"
            >
              Open timeline →
            </Link>
          </div>
          <p className="mt-1 text-sm text-muted">
            The newest dated clinical events in your record. When several
            sources describe the same event, it appears once with each
            source listed.
          </p>
          <EventCards events={recent} />
        </section>
      )}

      {/* --- Where your data comes from ---------------------------------- */}
      {events && events.freshness.length > 0 && (
        <section className="mt-10" aria-labelledby="home-freshness">
          <h2 id="home-freshness" className="font-serif text-xl">
            Where your data comes from
          </h2>
          <p className="mt-1 text-sm text-muted">
            Each source of data on its own. A pause in one does not mean
            the others stopped.
          </p>
          <FreshnessList streams={events.freshness} />
        </section>
      )}

      {/* --- Life Overview ------------------------------------------------ */}
      <section className="mt-10">
        <div className="flex items-baseline justify-between gap-3">
          <h2 className="font-serif text-xl">Life overview</h2>
          <Link
            href="/timeline"
            className="text-sm text-muted underline-offset-4 hover:underline"
          >
            Open timeline →
          </Link>
        </div>
        <LifeOverview />
      </section>

      {/* --- What's worth noticing --------------------------------------- */}
      <section className="mt-10">
        <div className="flex items-baseline justify-between gap-3">
          <h2 className="font-serif text-xl">What&apos;s worth noticing</h2>
          <Link
            href="/discover"
            className="text-sm text-muted underline-offset-4 hover:underline"
          >
            Open Discover →
          </Link>
        </div>
        <WorthNoticing items={events?.worth_noticing ?? null} />
      </section>

      {/* --- Questions to ask -------------------------------------------- */}
      {suggestedQuestions.length > 0 && (
        <section className="mt-10">
          <div className="flex items-baseline justify-between gap-3">
            <h2 className="font-serif text-xl">Questions to ask</h2>
            <Link
              href="/chat"
              className="text-sm text-muted underline-offset-4 hover:underline"
            >
              Open Ask →
            </Link>
          </div>
          <p className="mt-1 text-sm text-muted">
            Things your record can already answer with citations.
          </p>
          <ul className="mt-3 flex flex-wrap gap-2">
            {suggestedQuestions.map((q) => (
              <li key={q}>
                {/* POSTs the question; it never goes in a URL
                    (ownchart#126). */}
                <AskQuestionButton
                  question={q}
                  className="inline-block rounded-md border border-muted/30 bg-surface px-3 py-1.5 text-left text-sm hover:border-accent/40 disabled:opacity-60"
                />
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}

// The headline names the newest past event whose date the source gave
// (or the patient set). Never a routine vaccination unless the patient
// marked it, never a scheduled date, never a significance-ranked older
// encounter (ownchart#25). Neutral wording: "latest dated", not "most
// recent major".
function Headline({
  events,
  isDemo,
}: {
  events: HomeEventsResponse | null;
  isDemo: boolean;
}) {
  if (!events) {
    return (
      <p className="mt-3 max-w-2xl text-sm text-caution" role="alert">
        Couldn&apos;t load your recent events.{" "}
        <a href="/dashboard" className="underline underline-offset-4">
          Reload Home
        </a>{" "}
        or{" "}
        <Link href="/timeline" className="underline underline-offset-4">
          open the timeline
        </Link>
        .
      </p>
    );
  }
  const h = events.headline;
  if (h) {
    return (
      <div className="mt-3 max-w-2xl">
        <p className="font-serif text-lg leading-relaxed text-muted">
          Latest dated event on your record:{" "}
          <a
            href={`?fact=${encodeURIComponent(h.fact_id)}`}
            className="text-ink underline-offset-4 hover:underline"
          >
            {h.label}
          </a>
          , {fmtDate(h.date_start, "long")}.
        </p>
        <p className="mt-1 text-sm text-muted">
          {typeWord(h)} · from {sourceNames(h).join(", ") || "an unlinked source"}
          {h.added_at ? ` · added ${fmtDate(h.added_at)}` : ""}
        </p>
      </div>
    );
  }
  if (events.recent.length > 0 || events.upcoming.length > 0) {
    // The shared demo is read-only, so it cannot offer the marking step.
    if (isDemo) {
      return (
        <p className="mt-3 max-w-2xl font-serif text-lg italic leading-relaxed text-muted">
          Nothing leads Home in this sample record. On your own instance you
          choose which event Home leads with.
        </p>
      );
    }
    return (
      <p className="mt-3 max-w-2xl font-serif text-lg italic leading-relaxed text-muted">
        Nothing leads Home yet. Mark a fact as a major event from its Fact
        Context sheet and Home will lead with what you choose.
      </p>
    );
  }
  return (
    <p className="mt-3 max-w-2xl font-serif text-lg italic leading-relaxed text-muted">
      No dated clinical events yet. Once a source with dated events
      arrives, the newest one will appear here.
    </p>
  );
}

function EventCards({ events }: { events: HomeEvent[] }) {
  return (
    <ul className="mt-3 grid gap-2 sm:grid-cols-2">
      {events.map((e) => {
        const status = DATE_STATUS_LABEL[e.date_status];
        const names = sourceNames(e);
        const records = recordCount(e);
        return (
          <li key={e.key}>
            {/* docs/07 R3: opens the fact-context sidesheet via ?fact=. */}
            <a
              href={`?fact=${encodeURIComponent(e.fact_id)}`}
              className="block rounded-xl border border-muted/15 bg-surface p-4 hover:border-accent/40"
            >
              <div className="flex flex-wrap items-baseline gap-x-2">
                <span className="text-[10px] uppercase tracking-widest text-muted">
                  {e.fact_types.map((t) => t.replace(/_/g, " ")).join(" · ")}
                </span>
                <span className="font-mono text-xs tabular-nums text-muted">
                  {fmtDate(e.date_start)}
                </span>
                {status && (
                  <span className="rounded-md bg-muted/10 px-1.5 py-0.5 text-[10px] text-muted">
                    {status}
                  </span>
                )}
              </div>
              <p className="mt-1 font-serif text-base text-ink">{e.label}</p>
              {e.other_labels.length > 0 && (
                <p className="mt-1 text-xs text-muted">
                  Also recorded as: {e.other_labels.join("; ")}
                </p>
              )}
              <p className="mt-1 text-xs text-muted">
                {`From ${names.length > 0 ? names.join(", ") : "an unlinked source"}`}
                {e.sources.length > 1
                  ? ` · ${records} record${records === 1 ? "" : "s"}`
                  : ""}
                {e.added_at ? ` · added ${fmtDate(e.added_at)}` : ""}
              </p>
            </a>
          </li>
        );
      })}
    </ul>
  );
}

function FreshnessList({ streams }: { streams: StreamFreshness[] }) {
  return (
    <ul className="mt-3 space-y-2 text-sm">
      {streams.map((s) => {
        const range =
          s.first_date && s.last_date
            ? `items dated ${fmtDate(s.first_date)} to ${fmtDate(s.last_date)}`
            : null;
        let sync: string;
        if (s.kind === "connector") {
          sync = s.last_successful_sync_at
            ? `last successful sync ${fmtDate(s.last_successful_sync_at)}`
            : "no successful sync yet";
          if (s.status && s.status !== "connected") {
            sync += ` · connection ${s.status}`;
          }
        } else {
          sync = s.last_received_at
            ? `last received ${fmtDate(s.last_received_at)}`
            : "nothing received yet";
        }
        return (
          <li
            key={`${s.kind}:${s.name}`}
            className="rounded-lg border border-muted/15 bg-surface px-3 py-2"
          >
            <span className="font-medium text-ink">{s.name}</span>
            <span className="text-muted">
              {" — "}
              {[range, `${s.item_count.toLocaleString()} items`, sync]
                .filter(Boolean)
                .join(" · ")}
            </span>
          </li>
        );
      })}
    </ul>
  );
}

// Suggested questions are deterministic — we only suggest things the
// user's record can actually answer with citations. Per docs/04
// research-partner voice + product/design team 2026-05-10: never
// invent a topic the user doesn't have.
function buildSuggestedQuestions({
  headline,
  topicNames,
}: {
  headline: HomeEvent | null;
  topicNames: string[];
}): string[] {
  const out: string[] = [];
  if (headline) {
    const mo = new Date(headline.date_start).toLocaleDateString(undefined, {
      month: "long",
      year: "numeric",
    });
    out.push(`What happened around my ${mo} ${typeWord(headline)}?`);
  }
  const topic = topicNames[0];
  if (topic) {
    out.push(`Tell me the story of my ${topic.toLowerCase()}.`);
  }
  out.push("What medications am I currently taking?");
  out.push("What needs my review right now?");
  return out.slice(0, 4);
}

function WorthNoticing({ items }: { items: HomeNoticing[] | null }) {
  if (items === null) {
    return (
      <p className="mt-3 text-sm text-caution" role="alert">
        Couldn&apos;t load these observations.{" "}
        <Link href="/discover" className="underline underline-offset-4">
          Open Discover
        </Link>{" "}
        to see them.
      </p>
    );
  }
  if (items.length === 0) {
    return (
      <p className="mt-3 text-sm text-muted">
        No dense periods, gaps or review backlogs stand out right now.
      </p>
    );
  }
  return (
    <ul className="mt-3 space-y-3">
      {items.map((item) => (
        <li
          key={item.id}
          className="rounded-xl border border-muted/15 bg-surface p-4"
        >
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <h3 className="font-serif text-base">{item.title}</h3>
            <span
              className={
                "rounded-md px-2 py-0.5 text-[10px] font-medium " +
                STRENGTH_BADGE[item.signal_strength]
              }
            >
              {STRENGTH_LABEL[item.signal_strength]}
            </span>
          </div>
          <p className="mt-1 text-sm text-muted">{item.why_surfaced}</p>
          {item.action_href && (
            <a
              href={item.action_href}
              className="mt-2 inline-block text-sm text-accent underline-offset-4 hover:underline"
            >
              {item.suggested_action}
            </a>
          )}
        </li>
      ))}
    </ul>
  );
}
