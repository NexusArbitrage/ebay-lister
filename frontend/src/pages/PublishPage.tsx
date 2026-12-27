/**
 * Publishing (Module 5, PLAN.md §4.6).
 *
 * Two jobs, in the order the owner does them:
 *
 * 1. **Know the price first.** The banner shows exactly what a run will cost — approved
 *    items, R2 uploads still pending, and `3 × ⌈N/25⌉` eBay calls — because the whole point
 *    of the bulk pipeline is that the call count is knowable *before* it is spent.
 * 2. **Then spend it, or don't.** Dry Run walks the entire pipeline (validation, policy
 *    resolution, payload building, chunking) with zero network calls; Publish All Approved
 *    does the real thing.
 *
 * The run table is the ledger: per-item stage, eBay's own error bodies and the
 * `estimated == actual` comparison live there, which is why a run row expands in place
 * instead of navigating away.
 */

import { useCallback, useEffect, useState } from "react";

import { ApiError } from "../api/client";
import { publishApi } from "../api/endpoints";
import type {
  PublishEstimate,
  PublishItem,
  PublishItemError,
  PublishRun,
  PublishRunDetail,
  PublishRunStatus,
} from "../api/types";
import { EmptyState } from "../components/EmptyState";
import { PageHeader } from "../components/PageHeader";

const POLL_INTERVAL_MS = 1_200;
const POLL_MAX_ATTEMPTS = 60;

const TERMINAL: PublishRunStatus[] = [
  "COMPLETED",
  "COMPLETED_WITH_ERRORS",
  "FAILED",
  "CANCELLED",
];

const RUN_TONES: Record<PublishRunStatus, string> = {
  PENDING: "bg-slate-100 text-slate-600",
  RUNNING: "bg-sky-50 text-sky-700",
  COMPLETED: "bg-emerald-50 text-emerald-700",
  COMPLETED_WITH_ERRORS: "bg-amber-50 text-amber-700",
  FAILED: "bg-rose-50 text-rose-700",
  CANCELLED: "bg-slate-100 text-slate-500",
};

const ITEM_TONES: Record<string, string> = {
  PENDING: "text-slate-400",
  RUNNING: "text-sky-600",
  SUCCESS: "text-emerald-600",
  FAILED: "text-rose-600",
  SKIPPED: "text-slate-500",
};

type Busy = "estimate" | "dry" | "live" | "retry" | "refresh" | null;
type MessageTone = "ok" | "warn" | "error";

/** A run banner is green only when everything asked for succeeded with no skips. */
function runMessageTone(run: PublishRun): MessageTone {
  if (run.status === "COMPLETED" && run.counts.failed === 0 && run.counts.skipped === 0) {
    return "ok";
  }
  if (run.status === "COMPLETED" || run.status === "COMPLETED_WITH_ERRORS") {
    return "warn";
  }
  return "error";
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Request failed";
}

/** eBay's own words for one rejected item (falls back to the local error code). */
function describeError(error: PublishItemError): string {
  const text = error.longMessage ?? error.message ?? String(error.code ?? "Failed");
  const id = error.errorId ?? error.code;
  return id ? `${text} (${id})` : text;
}

function formatTime(value: string | null): string {
  if (!value) return "—";
  return new Date(value).toLocaleString();
}

/** One line describing the non-fatal Promoted Listings stage recorded on a run. */
function describeAdSummary(summary: Record<string, unknown>): string {
  const status = typeof summary.status === "string" ? summary.status : "UNKNOWN";
  const promoted = typeof summary.promoted === "number" ? summary.promoted : 0;
  const failed = typeof summary.failed === "number" ? summary.failed : 0;
  const reason = typeof summary.reason === "string" ? summary.reason : null;
  if (reason) return `Promoted Listings: ${status} (${reason}).`;
  if (status === "DRY_RUN") {
    return `Promoted Listings: would promote ${String(summary.planned ?? 0)} item(s) — 0 calls.`;
  }
  if (status === "ERROR") {
    return `Promoted Listings: error — ${String(summary.message ?? "see server logs")}.`;
  }
  return `Promoted Listings: ${status} — ${promoted} promoted, ${failed} failed.`;
}


function Stat({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="rounded-lg bg-slate-50 px-3 py-2">
      <p className="text-[11px] font-medium uppercase tracking-wide text-slate-500">{label}</p>
      <p className="text-lg font-semibold text-slate-900">{value}</p>
      {hint ? <p className="text-[11px] text-slate-400">{hint}</p> : null}
    </div>
  );
}

function ItemRow({ item }: { item: PublishItem }) {
  return (
    <li className="grid gap-1 border-t border-slate-100 px-3 py-2 text-xs first:border-t-0">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <span className="font-medium text-slate-800">
          {item.sku_code ?? `product ${item.product_id}`}
          {item.product_title ? (
            <span className="ml-2 font-normal text-slate-500">{item.product_title}</span>
          ) : null}
        </span>
        <span className="flex items-center gap-2">
          <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-600">
            {item.stage}
          </span>
          <span className={`font-semibold ${ITEM_TONES[item.status] ?? "text-slate-600"}`}>
            {item.status}
          </span>
        </span>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        {item.offer_id ? (
          <span className="rounded bg-brand-50 px-1.5 py-0.5 font-mono text-[10px] text-brand-700">
            offer {item.offer_id}
          </span>
        ) : null}
        {item.listing_id ? (
          <span className="rounded bg-emerald-50 px-1.5 py-0.5 font-mono text-[10px] text-emerald-700">
            listing {item.listing_id}
          </span>
        ) : null}
        {item.ebay_http_status ? (
          <span className="font-mono text-[10px] text-slate-400">HTTP {item.ebay_http_status}</span>
        ) : null}
      </div>

      {item.ebay_errors && item.ebay_errors.length > 0 ? (
        <ul className="grid gap-1 rounded border border-rose-100 bg-rose-50 px-2 py-1 text-[11px] text-rose-700">
          {item.ebay_errors.map((error, index) => (
            <li key={`${item.id}-${index}`}>{describeError(error)}</li>
          ))}
        </ul>
      ) : null}
    </li>
  );
}

function RunRow({
  run,
  detail,
  expanded,
  busy,
  onToggle,
  onRetry,
}: {
  run: PublishRun;
  detail: PublishRunDetail | null;
  expanded: boolean;
  busy: Busy;
  onToggle: () => void;
  onRetry: () => void;
}) {
  const balanced = run.actual_ebay_calls === run.estimated_ebay_calls;
  return (
    <li className="rounded-xl border border-slate-200 bg-white shadow-sm">
      <button
        type="button"
        onClick={onToggle}
        className="flex w-full flex-wrap items-center justify-between gap-3 px-4 py-3 text-left"
      >
        <span className="flex items-center gap-2 text-sm font-medium text-slate-800">
          <span className="font-mono text-xs text-slate-400">#{run.id}</span>
          <span
            className={`rounded-full px-2 py-0.5 text-[11px] font-semibold ${RUN_TONES[run.status]}`}
          >
            {run.status}
          </span>
          <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-mono text-slate-600">
            {run.mode}
          </span>
        </span>
        <span className="flex flex-wrap items-center gap-3 text-xs text-slate-500">
          <span>{run.requested_product_count} item(s)</span>
          <span className={balanced ? "text-slate-500" : "font-semibold text-amber-600"}>
            {run.actual_ebay_calls}/{run.estimated_ebay_calls} calls
          </span>
          <span>{formatTime(run.created_at)}</span>
          <span className="text-slate-400">{expanded ? "▲" : "▼"}</span>
        </span>
      </button>

      {run.error_summary ? (
        <p className="px-4 pb-2 text-xs text-amber-700">{run.error_summary}</p>
      ) : null}
      {run.ad_summary ? (
        <p className="px-4 pb-2 text-xs text-slate-500">{describeAdSummary(run.ad_summary)}</p>
      ) : null}

      {expanded ? (
        <div className="border-t border-slate-100">
          <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-2">
            <p className="text-xs text-slate-500">
              {detail
                ? `succeeded ${detail.counts.succeeded} · failed ${detail.counts.failed} · skipped ${detail.counts.skipped}`
                : "Loading item ledger…"}
            </p>
            {run.counts.failed > 0 ? (
              <button
                type="button"
                onClick={onRetry}
                disabled={busy !== null}
                className="rounded-lg bg-rose-600 px-3 py-1 text-xs font-semibold text-white hover:bg-rose-700 disabled:opacity-50"
              >
                Retry {run.counts.failed} failed
              </button>
            ) : null}
          </div>
          {detail && detail.items.length > 0 ? (
            <ul>
              {detail.items.map((item) => (
                <ItemRow key={item.id} item={item} />
              ))}
            </ul>
          ) : null}
        </div>
      ) : null}
    </li>
  );
}

export function PublishPage() {
  const [estimate, setEstimate] = useState<PublishEstimate | null>(null);
  const [runs, setRuns] = useState<PublishRun[]>([]);
  const [details, setDetails] = useState<Record<number, PublishRunDetail>>({});
  const [expandedId, setExpandedId] = useState<number | null>(null);
  const [busy, setBusy] = useState<Busy>(null);
  const [message, setMessage] = useState<{ tone: MessageTone; text: string } | null>(null);
  const [reloadToken, setReloadToken] = useState(0);

  const reload = useCallback(() => setReloadToken((token) => token + 1), []);

  useEffect(() => {
    const controller = new AbortController();
    let active = true;

    const load = async () => {
      try {
        const [nextEstimate, page] = await Promise.all([
          publishApi.estimate({ all_approved: true }, controller.signal),
          publishApi.runs({ page: 1, pageSize: 10 }),
        ]);
        if (!active) return;
        setEstimate(nextEstimate);
        setRuns(page.items);
      } catch (error) {
        if (error instanceof DOMException && error.name === "AbortError") return;
        if (active) setMessage({ tone: "error", text: errorMessage(error) });
      }
    };

    void load();

    return () => {
      active = false;
      controller.abort();
    };
  }, [reloadToken]);

  const loadDetail = useCallback(async (runId: number) => {
    const detail = await publishApi.run(runId);
    setDetails((current) => ({ ...current, [runId]: detail }));
    return detail;
  }, []);

  /** Poll until the run reaches a terminal status (a run may finish between polls). */
  const poll = useCallback(
    async (runId: number) => {
      for (let attempt = 0; attempt < POLL_MAX_ATTEMPTS; attempt += 1) {
        const detail = await loadDetail(runId);
        if (TERMINAL.includes(detail.status)) return detail;
        await new Promise((resolve) => window.setTimeout(resolve, POLL_INTERVAL_MS));
      }
      return loadDetail(runId);
    },
    [loadDetail],
  );

  const start = async (dryRun: boolean) => {
    setBusy(dryRun ? "dry" : "live");
    setMessage(null);
    try {
      const started = await publishApi.start({ all_approved: true, dry_run: dryRun });
      setExpandedId(started.id);
      const finished = await poll(started.id);
      setMessage({
        tone: runMessageTone(finished),
        text:
          `${dryRun ? "Dry run" : "Publish run"} #${finished.id}: ${finished.status} — ` +
          `${finished.actual_ebay_calls}/${finished.estimated_ebay_calls} eBay calls, ` +
          `${finished.counts.succeeded} succeeded, ${finished.counts.failed} failed.`,
      });
      reload();
    } catch (error) {
      setMessage({ tone: "error", text: errorMessage(error) });
    } finally {
      setBusy(null);
    }
  };

  const retry = async (runId: number) => {
    setBusy("retry");
    setMessage(null);
    try {
      const started = await publishApi.retryFailed(runId);
      setExpandedId(started.id);
      const finished = await poll(started.id);
      setMessage({
        tone: runMessageTone(finished),
        text:
          `Retry run #${finished.id}: ${finished.status} — ` +
          `${finished.counts.succeeded} succeeded, ${finished.counts.failed} still failing.`,
      });
      reload();
    } catch (error) {
      setMessage({ tone: "error", text: errorMessage(error) });
    } finally {
      setBusy(null);
    }
  };

  const toggle = async (runId: number) => {
    if (expandedId === runId) {
      setExpandedId(null);
      return;
    }
    setExpandedId(runId);
    if (!details[runId]) {
      try {
        await loadDetail(runId);
      } catch (error) {
        setMessage({ tone: "error", text: errorMessage(error) });
      }
    }
  };

  const items = estimate?.items ?? 0;
  const canPublish = items > 0;


  return (
    <>
      <PageHeader
        title="Publish"
        subtitle="Approved drafts go to eBay in three chunked bulk calls per 25 items — after their photos are hosted on R2. Dry-run first: it costs nothing."
        badge="Module 5"
        actions={
          <button
            type="button"
            onClick={() => {
              setBusy("refresh");
              reload();
              window.setTimeout(() => setBusy(null), 400);
            }}
            className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50"
          >
            Refresh
          </button>
        }
      />

      <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div>
            <h2 className="text-sm font-semibold text-slate-800">Call-efficiency estimate</h2>
            <p className="mt-1 max-w-xl text-xs text-slate-500">
              Every listing costs three eBay calls per chunk of {estimate?.chunk_size ?? 25}:{" "}
              <span className="font-mono">
                bulkCreateOrReplaceInventoryItem → bulkCreateOffer → bulkPublishOffer
              </span>
              . When a Promoted Listings campaign is linked and auto-advertise is on, one extra
              chunk per 25 promoted items creates their ads after publishing (non-fatal). Images are
              uploaded once to R2 and reused on every later run.
            </p>
          </div>
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              onClick={() => void start(true)}
              disabled={!canPublish || busy !== null}
              className="rounded-lg border border-slate-300 bg-white px-4 py-2 text-sm font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-50"
            >
              {busy === "dry" ? "Dry running…" : "Dry Run"}
            </button>
            <button
              type="button"
              onClick={() => void start(false)}
              disabled={!canPublish || busy !== null}
              className="rounded-lg bg-brand-600 px-4 py-2 text-sm font-semibold text-white hover:bg-brand-700 disabled:opacity-50"
            >
              {busy === "live" ? "Publishing…" : "Publish All Approved"}
            </button>
          </div>
        </div>

        <div className="mt-4 grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <Stat label="Approved items" value={String(items)} hint="ready to publish" />
          <Stat
            label="Pending R2 uploads"
            value={String(estimate?.image_uploads ?? 0)}
            hint="already-hosted photos are free"
          />
          <Stat
            label="eBay API calls"
            value={String(estimate?.total_ebay_calls ?? 0)}
            hint={
              estimate
                ? `3 × ⌈${estimate.items}/${estimate.chunk_size}⌉${
                    estimate.ad_calls > 0 ? ` + ${estimate.ad_calls} ad` : ""
                  } = ${estimate.total_ebay_calls}`
                : undefined
            }
          />
          <Stat
            label="Chunk size"
            value={String(estimate?.chunk_size ?? 25)}
            hint="eBay's hard maximum"
          />
        </div>

        {estimate && estimate.skipped.length > 0 ? (
          <ul className="mt-3 grid gap-1 rounded-lg bg-amber-50 px-3 py-2 text-xs text-amber-800">
            {estimate.skipped.map((skipped) => (
              <li key={skipped.product_id}>
                <span className="font-mono">{skipped.sku_code}</span> — {skipped.reason}
              </li>
            ))}
          </ul>
        ) : null}

        {message ? (
          <p
            className={`mt-3 rounded-lg px-3 py-2 text-xs ${
              message.tone === "ok"
                ? "bg-emerald-50 text-emerald-700"
                : message.tone === "warn"
                  ? "bg-amber-50 text-amber-800"
                  : "bg-rose-50 text-rose-700"
            }`}
          >
            {message.text}
          </p>
        ) : null}
      </section>

      <section className="mt-6">
        <h2 className="mb-3 text-sm font-semibold text-slate-800">Run history</h2>
        {runs.length === 0 ? (
          <EmptyState
            title="No publish runs yet"
            description="Approve drafts in the review queue, then dry-run to see exactly what a live run would cost."
            points={[
              "Dry Run validates, maps payloads and simulates the chunks without a single call",
              "A live run uploads photos to R2, then publishes in three bulk stages",
              "Failures stay isolated per item, and Retry re-attempts only those",
            ]}
          />
        ) : (
          <ul className="grid gap-2">
            {runs.map((run) => (
              <RunRow
                key={run.id}
                run={run}
                detail={details[run.id] ?? null}
                expanded={expandedId === run.id}
                busy={busy}
                onToggle={() => void toggle(run.id)}
                onRetry={() => void retry(run.id)}
              />
            ))}
          </ul>
        )}
      </section>
    </>
  );
}

