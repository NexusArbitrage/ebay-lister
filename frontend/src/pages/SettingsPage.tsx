import type { ReactNode } from "react";
import { useEffect, useState } from "react";

import { api } from "../api/client";
import type { AppConfigResponse, StatsResponse } from "../api/types";
import { PageHeader } from "../components/PageHeader";

type LoadState =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "ready"; config: AppConfigResponse; stats: StatsResponse };

function Card({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
      <h3 className="text-sm font-semibold text-slate-800">{title}</h3>
      <div className="mt-3 text-sm text-slate-600">{children}</div>
    </section>
  );
}

function Row({ label, value }: { label: string; value: string | number }) {
  return (
    <div className="flex items-baseline justify-between gap-4 border-b border-slate-100 py-1.5 last:border-b-0">
      <span className="text-slate-500">{label}</span>
      <span className="break-all text-right font-mono text-xs text-slate-800">{value}</span>
    </div>
  );
}

function Flag({ label, on }: { label: string; on: boolean }) {
  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-xs font-medium ${
        on ? "bg-emerald-50 text-emerald-700" : "bg-slate-100 text-slate-500"
      }`}
    >
      <span className={`h-1.5 w-1.5 rounded-full ${on ? "bg-emerald-500" : "bg-slate-400"}`} />
      {label}
    </span>
  );
}

export function SettingsPage() {
  const [state, setState] = useState<LoadState>({ status: "loading" });
  const [reloadToken, setReloadToken] = useState(0);

  useEffect(() => {
    let active = true;

    const load = async () => {
      try {
        const [config, stats] = await Promise.all([api.config(), api.stats()]);
        if (active) {
          setState({ status: "ready", config, stats });
        }
      } catch (error) {
        if (active) {
          setState({
            status: "error",
            message: error instanceof Error ? error.message : "Request failed",
          });
        }
      }
    };

    void load();

    return () => {
      active = false;
    };
  }, [reloadToken]);

  return (
    <>
      <PageHeader
        title="Settings"
        subtitle="Read-only snapshot of the backend configuration and counters. Editable settings, key tests and the SEO rules editor arrive in later steps."
        badge="Live"
        actions={
          <button
            type="button"
            onClick={() => {
              setState({ status: "loading" });
              setReloadToken((token) => token + 1);
            }}
            className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50"
          >
            Refresh
          </button>
        }
      />

      {state.status === "loading" ? (
        <p className="text-sm text-slate-500">Loading configuration…</p>
      ) : null}

      {state.status === "error" ? (
        <div className="rounded-xl border border-rose-200 bg-rose-50 p-5 text-sm text-rose-700">
          {state.message}
        </div>
      ) : null}

      {state.status === "ready" ? (
        <div className="grid gap-4 md:grid-cols-2">
          <Card title="Environment">
            <Row label="App env" value={state.config.app_env} />
            <Row label="Backend version" value={state.config.version} />
            <Row label="Marketplace" value={state.config.marketplace_id} />
            <Row label="Category tree" value={state.config.category_tree_id} />
            <Row label="Currency" value={state.config.currency} />
            <Row label="Listing format" value={state.config.listing_format} />
            <Row label="Default condition" value={state.config.default_condition} />
            <Row label="Bulk chunk size" value={state.config.bulk_chunk_size} />
          </Card>

          <Card title="Integrations">
            <div className="flex flex-wrap gap-2">
              <Flag label="Gemini" on={state.config.features.gemini_configured} />
              <Flag label="eBay" on={state.config.features.ebay_configured} />
              <Flag label="Cloudflare R2" on={state.config.features.r2_configured} />
              <Flag label="Inbox watcher" on={state.config.features.watcher_enabled} />
            </div>
            <p className="mt-3 text-xs text-slate-500">
              Vision: <span className="font-mono">{state.config.vision_model}</span> via{" "}
              <span className="font-mono">{state.config.vision_provider}</span>
            </p>
            <p className="mt-1 text-xs text-slate-500">
              Label layout <span className="font-mono">{state.config.label_layout}</span> · SKU
              format{" "}
              <span className="font-mono">
                {state.config.sku_defaults.prefix}
                {state.config.sku_defaults.separator}
                {"0".repeat(Math.max(state.config.sku_defaults.padding - 1, 0))}1
              </span>
            </p>
          </Card>

          <Card title="Database">
            <Row label="Products" value={state.stats.total_products} />
            <Row label="SKUs" value={state.stats.total_skus} />
            <Row label="Photos" value={state.stats.total_photos} />
            <Row label="Pending review" value={state.stats.pending_review} />
            <Row label="Approved, not published" value={state.stats.approved_not_published} />
            <div className="mt-3 grid grid-cols-2 gap-x-4">
              {Object.entries(state.stats.products_by_status).map(([status, count]) => (
                <Row key={status} label={status} value={count} />
              ))}
            </div>
          </Card>

          <Card title="Data directories">
            <Row label="Inbox" value={state.config.paths.inbox} />
            <Row label="Processed" value={state.config.paths.processed} />
            <Row label="AI cache" value={state.config.paths.derived_ai} />
            <Row label="Labels" value={state.config.paths.labels} />
          </Card>
        </div>
      ) : null}
    </>
  );
}
