import { useCallback, useEffect, useRef, useState } from "react";

import { ApiError } from "../api/client";
import { ingestApi } from "../api/endpoints";
import type {
  IngestStatusResponse,
  IngestionRun,
  IngestionRunFile,
  Photo,
  ScanResponse,
} from "../api/types";
import { PageHeader } from "../components/PageHeader";
import { AllowOrphanDialog } from "../components/ingest/AllowOrphanDialog";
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

/** A duplicate waiting for confirmation before its photo leaves the product it sits on. */
interface PendingAllowOrphan {
  runId: number;
  file: IngestionRunFile;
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
  const [runFiles, setRunFiles] = useState<IngestionRunFile[]>([]);
  const [detailLoading, setDetailLoading] = useState(false);
  const [allowOrphan, setAllowOrphan] = useState<PendingAllowOrphan | null>(null);
  const [allowBusy, setAllowBusy] = useState(false);
  const [allowError, setAllowError] = useState<string | null>(null);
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

  const loadRunDetail = useCallback(async (runId: number) => {
    const [run, files] = await Promise.all([ingestApi.getRun(runId), ingestApi.runFiles(runId)]);
    setRunDetail(run);
    setRunFiles(files.items);
  }, []);

  const toggleRunDetail = async (runId: number) => {
    if (expandedRunId === runId) {
      setExpandedRunId(null);
      setRunDetail(null);
      setRunFiles([]);
      return;
    }
    setExpandedRunId(runId);
    setRunDetail(null);
    setRunFiles([]);
    setDetailLoading(true);
    try {
      await loadRunDetail(runId);
    } catch (caught) {
      setError(describeError(caught));
    } finally {
      setDetailLoading(false);
    }
  };

  /** Move the already-ingested photo behind a duplicate into the orphan tray. */
  const runAllowOrphan = async (
    runId: number,
    file: IngestionRunFile,
    confirmArchived: boolean,
  ) => {
    setAllowBusy(true);
    setAllowError(null);
    setError(null);
    setNotice(null);
    try {
      const result = await ingestApi.allowOrphan(runId, file.index, confirmArchived);
      setAllowOrphan(null);
      const sku = result.previous_sku_code ?? `product #${result.previous_product_id}`;
      if (result.already_orphaned) {
        setNotice(`Photo #${result.photo.id} is already waiting in the Orphan Tray.`);
      } else if (result.product_unapproved) {
        setNotice(
          `Moved photo #${result.photo.id} out of ${sku} into the Orphan Tray; ${sku} had no ` +
            "listing photos left, so it is back in DRAFT.",
        );
      } else if (result.detached) {
        setNotice(
          `Moved photo #${result.photo.id} (${result.previous_photo_status}) out of ${sku} into ` +
            `the Orphan Tray; ${sku} keeps ${result.product_photo_count} listing photo(s).`,
        );
      } else {
        setNotice(
          `Moved photo #${result.photo.id} into the Orphan Tray; ${result.orphan_count} waiting.`,
        );
      }
      await Promise.all([refreshOverview(), loadRunDetail(runId)]);
    } catch (caught) {
      const message = describeError(caught);
      if (allowOrphan) {
        setAllowError(message);
      } else {
        setError(message);
      }
    } finally {
      setAllowBusy(false);
    }
  };

  /**
   * A photo attached to a product is detached from it, so ask first — the dialog names the SKU,
   * the photo's state and the slot it loses. A photo with no product has nothing to lose.
   */
  const requestAllowOrphan = (runId: number, file: IngestionRunFile) => {
    setAllowError(null);
    if (file.matched_product_id === null) {
      void runAllowOrphan(runId, file, false);
      return;
    }
    setAllowOrphan({ runId, file });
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
            busy={busy || allowBusy}
            expandedRunId={expandedRunId}
            detail={runDetail}
            files={runFiles}
            detailLoading={detailLoading}
            onToggle={(runId) => {
              void toggleRunDetail(runId);
            }}
            onPageChange={setRunPage}
            onAllowOrphan={(file) => {
              if (expandedRunId !== null) requestAllowOrphan(expandedRunId, file);
            }}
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

      {allowOrphan ? (
        <AllowOrphanDialog
          file={allowOrphan.file}
          busy={allowBusy}
          error={allowError}
          onCancel={() => {
            if (allowBusy) return;
            setAllowOrphan(null);
            setAllowError(null);
          }}
          onConfirm={() => {
            void runAllowOrphan(
              allowOrphan.runId,
              allowOrphan.file,
              allowOrphan.file.requires_archive_confirmation,
            );
          }}
        />
      ) : null}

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

