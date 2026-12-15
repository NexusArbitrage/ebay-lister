import { useCallback, useEffect, useRef, useState } from "react";

import { ApiError } from "../api/client";
import { ingestApi } from "../api/endpoints";
import type { IngestStatusResponse, IngestionRun, Photo, ScanResponse } from "../api/types";
import { PageHeader } from "../components/PageHeader";
import { IngestStatusCard } from "../components/ingest/IngestStatusCard";
import { OrphanDeleteDialog } from "../components/ingest/OrphanDeleteDialog";
import { OrphanTray } from "../components/ingest/OrphanTray";
import { RunTable } from "../components/ingest/RunTable";
import { ShootingOrderCard } from "../components/ingest/ShootingOrderCard";

const RUN_PAGE_SIZE = 10;
const ORPHAN_LIMIT = 60;
const STATUS_POLL_MS = 5_000;

/** A delete waiting for confirmation: `clearAll` wipes the whole tray, otherwise only `photoIds`. */
interface PendingOrphanDelete {
  photoIds: number[];
  clearAll: boolean;
}

function describeError(error: unknown): string {
  if (error instanceof ApiError) {
    const fieldErrors = error.details.fields;
    if (Array.isArray(fieldErrors) && fieldErrors.length > 0) {
      const first = fieldErrors[0] as { msg?: string; loc?: string };
      return `${error.message} ${first.loc ?? ""}: ${first.msg ?? ""}`.trim();
    }
    return error.message;
  }
  return error instanceof Error ? error.message : "Something went wrong.";
}

function Callout({ tone, children }: { tone: "error" | "success"; children: string }) {
  const styles =
    tone === "error"
      ? "border-rose-200 bg-rose-50 text-rose-700"
      : "border-emerald-200 bg-emerald-50 text-emerald-700";
  return (
    <div role="status" className={`mb-4 rounded-lg border px-3 py-2 text-sm ${styles}`}>
      {children}
    </div>
  );
}

function summariseScan(result: ScanResponse): string {
  const counts = result.counts;
  const parts = [
    `${counts.files_seen} file(s) seen`,
    `${counts.photos_linked} photo(s) linked`,
    `${counts.products_created} product(s) created`,
    `${counts.photos_orphaned} orphaned`,
    `${counts.duplicates_skipped} duplicate(s) skipped`,
    `${counts.error_count} error(s)`,
  ];
  const prefix = result.dry_run ? "Dry run (nothing written): " : "Scan complete: ";
  return `${prefix}${parts.join(" · ")}.`;
}

export function IngestionPage() {
  const [status, setStatus] = useState<IngestStatusResponse | null>(null);
  const [runs, setRuns] = useState<IngestionRun[]>([]);
  const [runTotal, setRunTotal] = useState(0);
  const [runPage, setRunPage] = useState(1);
  const [orphans, setOrphans] = useState<Photo[]>([]);
  const [orphanTotal, setOrphanTotal] = useState(0);
  const [expandedRunId, setExpandedRunId] = useState<number | null>(null);
  const [runDetail, setRunDetail] = useState<IngestionRun | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [orphanDelete, setOrphanDelete] = useState<PendingOrphanDelete | null>(null);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);
  const latestRunRef = useRef<number | null>(null);

  const refreshOverview = useCallback(async () => {
    const [snapshot, list] = await Promise.all([
      ingestApi.status(),
      ingestApi.listOrphans(ORPHAN_LIMIT),
    ]);
    setStatus(snapshot);
    latestRunRef.current = snapshot.latest_run?.id ?? null;
    setOrphans(list.items);
    setOrphanTotal(list.total);
  }, []);

  const loadRuns = useCallback(async (page: number) => {
    const result = await ingestApi.listRuns({ page, pageSize: RUN_PAGE_SIZE });
    setRuns(result.items);
    setRunTotal(result.total);
  }, []);

  // First paint: watcher snapshot + orphan tray (the runs effect below covers history).
  useEffect(() => {
    let active = true;
    const timer = window.setTimeout(() => {
      void (async () => {
        try {
          await refreshOverview();
        } catch (caught) {
          if (active) setError(describeError(caught));
        } finally {
          if (active) setLoaded(true);
        }
      })();
    }, 150);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [refreshOverview]);

  // Run history follows the page number.
  useEffect(() => {
    void loadRuns(runPage).catch((caught: unknown) => {
      setError(describeError(caught));
    });
  }, [loadRuns, runPage]);

  // Poll the watcher: when it ingests on its own, pull the new run and the tray in.
  useEffect(() => {
    const timer = window.setInterval(() => {
      void (async () => {
        try {
          const snapshot = await ingestApi.status();
          setStatus(snapshot);
          const latest = snapshot.latest_run?.id ?? null;
          if (latest === latestRunRef.current) return;
          latestRunRef.current = latest;
          await Promise.all([loadRuns(runPage), refreshOverview()]);
        } catch {
          // The header status pill already reports an unreachable backend; stay quiet.
        }
      })();
    }, STATUS_POLL_MS);
    return () => {
      window.clearInterval(timer);
    };
  }, [loadRuns, refreshOverview, runPage]);

  const runScan = async (dryRun: boolean) => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const result = await ingestApi.scan(dryRun);
      setNotice(summariseScan(result));
      if (!dryRun) {
        setRunPage(1);
        await Promise.all([refreshOverview(), loadRuns(1)]);
      } else {
        await refreshOverview();
      }
    } catch (caught) {
      setError(describeError(caught));
    } finally {
      setBusy(false);
    }
  };

  const toggleWatcher = async (start: boolean) => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const watcher = start ? await ingestApi.startWatcher() : await ingestApi.stopWatcher();
      setNotice(
        start
          ? `Watcher started, watching ${watcher.inbox_dir}.`
          : "Watcher stopped. Manual scans still work.",
      );
      await refreshOverview();
    } catch (caught) {
      setError(describeError(caught));
    } finally {
      setBusy(false);
    }
  };

  const assignOrphan = async (photoId: number, skuCode: string) => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const result = await ingestApi.assignOrphan(photoId, { sku_code: skuCode });
      if (result.product_created) {
        setNotice(
          `Photo ${photoId} created product #${result.product_id} for ${result.sku_code}.`,
        );
      } else {
        setNotice(
          `Photo ${photoId} attached to ${result.sku_code} (product #${result.product_id})` +
            (result.is_primary ? " as its primary image." : "."),
        );
      }
      await refreshOverview();
      await loadRuns(runPage);
    } catch (caught) {
      setError(describeError(caught));
    } finally {
      setBusy(false);
    }
  };

  const requestOrphanDelete = (photoIds: number[], clearAll: boolean) => {
    setDeleteError(null);
    setOrphanDelete({ photoIds, clearAll });
  };

  const confirmOrphanDelete = async () => {
    if (!orphanDelete) return;
    const { photoIds, clearAll } = orphanDelete;
    setDeleteBusy(true);
    setDeleteError(null);
    setError(null);
    setNotice(null);
    try {
      const result = clearAll
        ? await ingestApi.clearOrphans()
        : photoIds.length === 1
          ? await ingestApi.deleteOrphan(photoIds[0])
          : await ingestApi.bulkDeleteOrphans(photoIds);
      const removed = new Set(result.deleted_ids);
      setOrphanDelete(null);
      // Optimistic local trim so the tray and both counters settle before refreshOverview lands.
      setStatus((previous) =>
        previous ? { ...previous, orphan_count: result.remaining_count } : previous,
      );
      setOrphanTotal(result.remaining_count);
      setOrphans((previous) => previous.filter((photo) => !removed.has(photo.id)));
      setNotice(
        result.deleted_count === 0
          ? "No orphan photos were waiting."
          : `Deleted ${result.deleted_count} orphan photo(s); ${result.remaining_count} still waiting.`,
      );
      await refreshOverview();
    } catch (caught) {
      setDeleteError(describeError(caught));
    } finally {
      setDeleteBusy(false);
    }
  };

  const toggleRunDetail = async (runId: number) => {
    if (expandedRunId === runId) {
      setExpandedRunId(null);
      setRunDetail(null);
      return;
    }
    setExpandedRunId(runId);
    setRunDetail(null);
    setDetailLoading(true);
    try {
      setRunDetail(await ingestApi.getRun(runId));
    } catch (caught) {
      setError(describeError(caught));
    } finally {
      setDetailLoading(false);
    }
  };

  const orphanCount = status?.orphan_count ?? orphanTotal;

  return (
    <>
      <PageHeader
        title="Ingestion"
        subtitle="Watch data/inbox, scan on demand, and assign photos that arrived before their SKU label."
        actions={
          <span
            className={[
              "rounded-full px-3 py-1 text-xs font-medium",
              status?.watcher.running
                ? "bg-emerald-50 text-emerald-700"
                : "bg-slate-100 text-slate-600",
            ].join(" ")}
          >
            {status?.watcher.running ? "Watcher running" : "Manual scans only"}
          </span>
        }
      />

      {error ? <Callout tone="error">{error}</Callout> : null}
      {notice ? <Callout tone="success">{notice}</Callout> : null}

      <div className="space-y-6">
        <IngestStatusCard
          status={status}
          busy={busy}
          onScan={(dryRun) => {
            void runScan(dryRun);
          }}
          onToggleWatcher={(start) => {
            void toggleWatcher(start);
          }}
        />

        <ShootingOrderCard />

        <section>
          <div className="mb-2 flex items-end justify-between gap-2">
            <h2 className="text-sm font-semibold text-slate-900">Ingestion runs</h2>
            <span className="text-xs text-slate-400">
              {loaded ? `${runTotal} recorded` : "Loading…"}
            </span>
          </div>
          <RunTable
            runs={runs}
            total={runTotal}
            page={runPage}
            pageSize={RUN_PAGE_SIZE}
            busy={busy}
            expandedRunId={expandedRunId}
            detail={runDetail}
            detailLoading={detailLoading}
            onToggle={(runId) => {
              void toggleRunDetail(runId);
            }}
            onPageChange={setRunPage}
          />
        </section>

        <OrphanTray
          photos={orphans}
          total={orphanCount}
          busy={busy || deleteBusy}
          onAssign={(photoId, skuCode) => {
            void assignOrphan(photoId, skuCode);
          }}
          onRequestDelete={requestOrphanDelete}
        />
      </div>

      {orphanDelete ? (
        <OrphanDeleteDialog
          count={orphanDelete.clearAll ? orphanCount : orphanDelete.photoIds.length}
          clearAll={orphanDelete.clearAll}
          busy={deleteBusy}
          error={deleteError}
          onCancel={() => {
            if (deleteBusy) return;
            setOrphanDelete(null);
            setDeleteError(null);
          }}
          onConfirm={() => {
            void confirmOrphanDelete();
          }}
        />
      ) : null}
    </>
  );
}

