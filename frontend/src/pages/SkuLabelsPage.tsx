import { useCallback, useEffect, useRef, useState } from "react";

import { ApiError } from "../api/client";
import { skuApi } from "../api/endpoints";
import type {
  LayoutPresetInfo,
  Sku,
  SkuBatch,
  SkuBatchCreatePayload,
  SkuStatus,
} from "../api/types";
import { PageHeader } from "../components/PageHeader";
import { BatchTable } from "../components/labels/BatchTable";
import { GenerateBatchForm } from "../components/labels/GenerateBatchForm";
import { PrintLabelsPanel } from "../components/labels/PrintLabelsPanel";
import type { PrintListItem } from "../components/labels/PrintLabelsPanel";
import { SkuDirectory } from "../components/labels/SkuDirectory";

const SKU_PAGE_SIZE = 25;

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

export function SkuLabelsPage() {
  const [layouts, setLayouts] = useState<LayoutPresetInfo[]>([]);
  const [defaultLayout, setDefaultLayout] = useState("avery_5160");
  const [batches, setBatches] = useState<SkuBatch[]>([]);
  const [skus, setSkus] = useState<Sku[]>([]);
  const [skuTotal, setSkuTotal] = useState(0);
  const [status, setStatus] = useState<SkuStatus | "ALL">("ALL");
  const [query, setQuery] = useState("");
  const [skuPage, setSkuPage] = useState(1);
  /** The on-demand print list: owned here so the directory can append to it. */
  const [printItems, setPrintItems] = useState<PrintListItem[]>([]);
  /** Scroll target for the "Add to print list" buttons at the bottom of the page. */
  const printPanelRef = useRef<HTMLDivElement | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);

  const loadSkus = useCallback(async () => {
    const page = await skuApi.listSkus({
      page: skuPage,
      pageSize: SKU_PAGE_SIZE,
      status,
      q: query.trim() === "" ? undefined : query.trim(),
    });
    setSkus(page.items);
    setSkuTotal(page.total);
  }, [query, skuPage, status]);

  const loadBatches = useCallback(async () => {
    const page = await skuApi.listBatches({ page: 1, pageSize: 20 });
    setBatches(page.items);
  }, []);

  useEffect(() => {
    let active = true;
    void (async () => {
      try {
        const layoutsResponse = await skuApi.layouts();
        if (!active) return;
        setLayouts(layoutsResponse.items);
        setDefaultLayout(layoutsResponse.default);
      } catch (caught) {
        if (active) setError(describeError(caught));
      }
    })();
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    let active = true;
    const timer = window.setTimeout(() => {
      void (async () => {
        try {
          await Promise.all([loadBatches(), loadSkus()]);
          if (active) setLoaded(true);
        } catch (caught) {
          if (active) {
            setLoaded(true);
            setError(describeError(caught));
          }
        }
      })();
    }, 150);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [loadBatches, loadSkus]);

  const createBatch = async (payload: SkuBatchCreatePayload): Promise<boolean> => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const batch = await skuApi.createBatch(payload);
      setNotice(
        `Created ${batch.count} codes: ${batch.first_code} – ${batch.last_code} ` +
          `(${batch.page_count} page${batch.page_count === 1 ? "" : "s"}).`,
      );
      setSkuPage(1);
      await Promise.all([loadBatches(), loadSkus()]);
      return true;
    } catch (caught) {
      setError(describeError(caught));
      return false;
    } finally {
      setBusy(false);
    }
  };

  const regenerate = async (batchId: number) => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await skuApi.regenerateBatch(batchId);
      setNotice(`Rebuilt the PDF for batch #${batchId}.`);
      await loadBatches();
    } catch (caught) {
      setError(describeError(caught));
    } finally {
      setBusy(false);
    }
  };

  const voidUnassigned = async (batch: SkuBatch) => {
    const confirmed = window.confirm(
      `Void the ${batch.generated} unused code(s) in ${batch.first_code} – ${batch.last_code}? ` +
        "Voided codes are burnt and never reissued.",
    );
    if (!confirmed) return;

    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const result = await skuApi.voidUnassigned(batch.id);
      setNotice(`Voided ${result.count} unused code(s) in batch #${batch.id}.`);
      await Promise.all([loadBatches(), loadSkus()]);
    } catch (caught) {
      setError(describeError(caught));
    } finally {
      setBusy(false);
    }
  };

  const voidSku = async (code: string) => {
    if (!window.confirm(`Void ${code}? The number will never be reissued.`)) return;

    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await skuApi.voidSku(code);
      setNotice(`Voided ${code}.`);
      await Promise.all([loadBatches(), loadSkus()]);
    } catch (caught) {
      setError(describeError(caught));
    } finally {
      setBusy(false);
    }
  };

  const changeStatus = (next: SkuStatus | "ALL") => {
    setStatus(next);
    setSkuPage(1);
  };

  const changeQuery = (next: string) => {
    setQuery(next);
    setSkuPage(1);
  };

  /**
   * Hand a directory row to the print list. A code already in the list is left alone (copies
   * are edited there), so a double click cannot silently double the print run.
   *
   * The row's button sits at the foot of the page while the panel is at the top, so the click
   * answers twice over: a notice line, and the panel scrolled back into view.
   */
  const addToPrint = (code: string) => {
    const alreadyListed = printItems.some((item) => item.code === code);
    if (!alreadyListed) {
      setPrintItems((current) =>
        current.some((item) => item.code === code) ? current : [...current, { code, copies: 1 }],
      );
    }
    setNotice(
      alreadyListed
        ? `${code} is already in the print list — set its copies there.`
        : `Added ${code} to the print list.`,
    );
    printPanelRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
  };

  return (
    <>
      <PageHeader
        title="SKU Labels"
        subtitle="Generate codes, print the QR sheet, and shoot label-first: one label photo per item before its other photos."
        actions={
          <span className="rounded-full bg-emerald-50 px-3 py-1 text-xs font-medium text-emerald-700">
            Offline · no eBay calls
          </span>
        }
      />

      {error ? <Callout tone="error">{error}</Callout> : null}
      {notice ? <Callout tone="success">{notice}</Callout> : null}

      <div className="space-y-6">
        <GenerateBatchForm
          layouts={layouts}
          defaultLayout={defaultLayout}
          busy={busy}
          onCreate={createBatch}
        />

        {/* On-demand reprinting sits above the batch history and the directory: it is the
            everyday action, so it must be in view the moment the page opens. */}
        <div ref={printPanelRef} className="scroll-mt-4">
          <PrintLabelsPanel
            layouts={layouts}
            defaultLayout={defaultLayout}
            items={printItems}
            onItemsChange={setPrintItems}
          />
        </div>

        <section>
          <div className="mb-2 flex items-end justify-between gap-2">
            <h2 className="text-sm font-semibold text-slate-900">Generated batches</h2>
            <span className="text-xs text-slate-400">
              {loaded ? `${batches.length} shown` : "Loading…"}
            </span>
          </div>
          <BatchTable
            batches={batches}
            busy={busy}
            onRegenerate={(batchId) => {
              void regenerate(batchId);
            }}
            onVoidUnassigned={(batch) => {
              void voidUnassigned(batch);
            }}
          />
        </section>

        <SkuDirectory
          skus={skus}
          total={skuTotal}
          page={skuPage}
          pageSize={SKU_PAGE_SIZE}
          status={status}
          query={query}
          busy={busy}
          onStatusChange={changeStatus}
          onQueryChange={changeQuery}
          onPageChange={setSkuPage}
          onVoid={(code) => {
            void voidSku(code);
          }}
          onAddToPrint={addToPrint}
        />
      </div>
    </>
  );
}

