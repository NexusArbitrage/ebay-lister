import type { IngestStatusResponse } from "../../api/types";

interface IngestStatusCardProps {
  status: IngestStatusResponse | null;
  busy: boolean;
  onScan: (dryRun: boolean) => void;
  onToggleWatcher: (start: boolean) => void;
}

const PRIMARY_BUTTON =
  "rounded-md bg-brand-600 px-3 py-1.5 text-xs font-medium text-white transition-colors " +
  "hover:bg-brand-700 disabled:cursor-not-allowed disabled:opacity-40";
const SECONDARY_BUTTON =
  "rounded-md border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 " +
  "transition-colors hover:border-slate-400 hover:bg-slate-50 disabled:cursor-not-allowed " +
  "disabled:opacity-40";

function formatTimestamp(value: string | null): string {
  if (!value) return "—";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString();
}

function Stat({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="rounded-lg border border-slate-200 bg-white px-3 py-2">
      <p className="text-xs uppercase tracking-wide text-slate-500">{label}</p>
      <p className="mt-0.5 text-lg font-semibold text-slate-900">{value}</p>
      {hint ? <p className="text-xs text-slate-400">{hint}</p> : null}
    </div>
  );
}

export function IngestStatusCard({
  status,
  busy,
  onScan,
  onToggleWatcher,
}: IngestStatusCardProps) {
  const watcherRunning = status?.watcher.running ?? false;
  const scanning = busy || (status?.scanning ?? false);

  return (
    <section className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 className="text-sm font-semibold text-slate-900">Inbox watcher</h3>
          <p className="mt-0.5 text-xs text-slate-500">
            Drop photos into the inbox folder (Syncthing does this for you) — the watcher
            ingests them a moment later.
          </p>
        </div>
        <span
          className={[
            "inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-medium",
            watcherRunning
              ? "border-emerald-200 bg-emerald-50 text-emerald-700"
              : "border-slate-200 bg-slate-50 text-slate-600",
          ].join(" ")}
        >
          <span
            className={[
              "h-2 w-2 rounded-full",
              watcherRunning ? "bg-emerald-500" : "bg-slate-400",
            ].join(" ")}
          />
          {watcherRunning ? "Watching" : "Stopped"}
        </span>
      </div>

      <div className="mt-4 grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
        <Stat label="Inbox files" value={status ? String(status.inbox_files) : "…"} hint="JPEGs waiting" />
        <Stat
          label="Orphans"
          value={status ? String(status.orphan_count) : "…"}
          hint="Photos without a product"
        />
        <Stat
          label="Scans completed"
          value={status ? String(status.watcher.scans_completed) : "…"}
          hint={status ? `Debounce ${status.watcher.debounce_seconds}s` : undefined}
        />
        <Stat
          label="Last scan"
          value={status ? formatTimestamp(status.watcher.last_scan_at) : "…"}
          hint={status?.scanning ? "Scan running now" : "Idle"}
        />
      </div>

      <p className="mt-3 truncate font-mono text-xs text-slate-500" title={status?.inbox_dir}>
        {status ? status.inbox_dir : "Loading the inbox path…"}
      </p>

      {status?.watcher.last_error ? (
        <p className="mt-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-700">
          Last watcher error: {status.watcher.last_error}
        </p>
      ) : null}

      <div className="mt-4 flex flex-wrap items-center gap-2">
        <button
          type="button"
          className={PRIMARY_BUTTON}
          disabled={scanning}
          onClick={() => onScan(false)}
        >
          {scanning ? "Scanning…" : "Scan inbox now"}
        </button>
        <button
          type="button"
          className={SECONDARY_BUTTON}
          disabled={scanning}
          onClick={() => onScan(true)}
        >
          Dry run
        </button>
        <button
          type="button"
          className={SECONDARY_BUTTON}
          disabled={busy}
          onClick={() => onToggleWatcher(!watcherRunning)}
        >
          {watcherRunning ? "Stop watcher" : "Start watcher"}
        </button>
      </div>
    </section>
  );
}
