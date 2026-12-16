/**
 * The sticky multi-select action bar on the review queue.
 *
 * Renders only when something is selected (or a batch is running). Every action targets the
 * page-scoped selection the operator ticked in the sidebar: AI generation (with a regenerate
 * toggle), one postage preset, bulk approve, and a dry-run or live publish. The AI button
 * slices big selections into sequential ≤20-item jobs on the backend's limit; the progress
 * line shows which slice is running and offers "Stop after current batch".
 */

import type { PostagePresetOption } from "./reviewOptions";

/** A selection of `__default__` means "clear the preset back to the account default". */
export const CLEAR_PRESET_CHOICE = "__default__";

/** A blank ad-rate input means "clear the override back to the account default". */
export const CLEAR_AD_RATE_CHOICE = "";

export type BatchBusy =
  | "generate"
  | "postage"
  | "ad-rate"
  | "approve"
  | "dry-run"
  | "live"
  | null;

export interface BatchAiProgress {
  /** 1-based slice currently running. */
  batch: number;
  batches: number;
  /** Products finished across every slice so far. */
  done: number;
  total: number;
}

interface BatchActionBarProps {
  selectedCount: number;
  busy: BatchBusy;
  force: boolean;
  presetChoice: string;
  presetOptions: PostagePresetOption[];
  /** Promoted Listings ad rate as typed: "" = clear to account default, "0" = opt out. */
  adRateChoice: string;
  aiProgress: BatchAiProgress | null;
  stopping: boolean;
  onToggleForce: (value: boolean) => void;
  onPresetChange: (value: string) => void;
  onAdRateChange: (value: string) => void;
  onGenerate: () => void;
  onAssignPostage: () => void;
  onAssignAdRate: () => void;
  onApprove: () => void;
  onPublish: (dryRun: boolean) => void;
  onStopAfterCurrent: () => void;
  onClear: () => void;
}

const SECONDARY =
  "rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 transition-colors hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-40";

export function BatchActionBar({
  selectedCount,
  busy,
  force,
  presetChoice,
  presetOptions,
  adRateChoice,
  aiProgress,
  stopping,
  onToggleForce,
  onPresetChange,
  onAdRateChange,
  onGenerate,
  onAssignPostage,
  onAssignAdRate,
  onApprove,
  onPublish,
  onStopAfterCurrent,
  onClear,
}: BatchActionBarProps) {
  const working = busy !== null;
  const generating = busy === "generate";

  return (
    <div className="sticky bottom-3 z-20 mt-4 rounded-xl border border-slate-200 bg-white/95 p-3 shadow-lg backdrop-blur">
      <div className="mb-2 flex items-center justify-between gap-2">
        <span className="text-sm font-semibold text-slate-900">
          {selectedCount} selected
        </span>
        <button
          type="button"
          onClick={onClear}
          disabled={working}
          className="rounded-md border border-slate-300 px-2 py-1 text-xs text-slate-500 hover:bg-slate-50 disabled:opacity-40"
        >
          Clear selection
        </button>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          onClick={onGenerate}
          disabled={working || selectedCount === 0}
          title="Generate AI copy for each selected draft (in batches of up to 20)"
          className="rounded-lg bg-brand-600 px-3 py-1.5 text-xs font-semibold text-white transition-colors hover:bg-brand-700 disabled:cursor-not-allowed disabled:bg-slate-300"
        >
          {generating && aiProgress
            ? `Generating ${aiProgress.batch}/${aiProgress.batches} (${aiProgress.done}/${aiProgress.total})`
            : force
              ? "Regenerate AI"
              : "Generate AI"}
        </button>
        <label className="flex items-center gap-1.5 text-xs text-slate-600">
          <input
            type="checkbox"
            checked={force}
            disabled={working}
            onChange={(event) => onToggleForce(event.target.checked)}
          />
          Regenerate existing copy
        </label>

        <span className="mx-1 hidden h-5 w-px bg-slate-200 sm:block" />

        <select
          value={presetChoice}
          disabled={working}
          aria-label="Postage preset for the selected products"
          onChange={(event) => onPresetChange(event.target.value)}
          className="rounded-lg border border-slate-300 px-2 py-1.5 text-xs text-slate-800 outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-100 disabled:bg-slate-50"
        >
          <option value="">Postage preset…</option>
          <option value={CLEAR_PRESET_CHOICE}>Account default (clear)</option>
          {presetOptions.map((option) => (
            <option key={option.name} value={option.name}>
              {option.label}
            </option>
          ))}
        </select>
        <button
          type="button"
          onClick={onAssignPostage}
          disabled={working || selectedCount === 0 || presetChoice === ""}
          className={SECONDARY}
        >
          {busy === "postage" ? "Applying postage…" : "Apply postage"}
        </button>

        <span className="mx-1 hidden h-5 w-px bg-slate-200 sm:block" />

        <label className="flex items-center gap-1.5 text-xs text-slate-600">
          <span className="sr-only">Promoted Listings ad rate for the selected products</span>
          <input
            type="number"
            min={0}
            max={100}
            step={0.1}
            value={adRateChoice}
            disabled={working}
            placeholder="Ad rate %"
            aria-label="Promoted Listings ad rate for the selected products"
            onChange={(event) => onAdRateChange(event.target.value)}
            className="w-24 rounded-lg border border-slate-300 px-2 py-1.5 text-xs text-slate-800 outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-100 disabled:bg-slate-50"
          />
        </label>
        <button
          type="button"
          onClick={onAssignAdRate}
          disabled={working || selectedCount === 0}
          title="Set (or clear, when blank) the Promoted Listings ad rate on each selected product — 0 eBay calls"
          className={SECONDARY}
        >
          {busy === "ad-rate" ? "Setting rate…" : "Apply ad rate"}
        </button>

        <span className="mx-1 hidden h-5 w-px bg-slate-200 sm:block" />

        <button
          type="button"
          onClick={onApprove}
          disabled={working || selectedCount === 0}
          className={SECONDARY}
        >
          {busy === "approve" ? "Approving…" : "Approve drafts"}
        </button>
        <button
          type="button"
          onClick={() => onPublish(true)}
          disabled={working || selectedCount === 0}
          title="Validate and simulate the publish without any eBay call"
          className={SECONDARY}
        >
          {busy === "dry-run" ? "Dry running…" : "Dry run"}
        </button>
        <button
          type="button"
          onClick={() => onPublish(false)}
          disabled={working || selectedCount === 0}
          className="rounded-lg bg-brand-600 px-3 py-1.5 text-xs font-semibold text-white transition-colors hover:bg-brand-700 disabled:cursor-not-allowed disabled:bg-slate-300"
        >
          {busy === "live" ? "Publishing…" : "Publish live"}
        </button>

        {generating ? (
          <button
            type="button"
            onClick={onStopAfterCurrent}
            disabled={stopping}
            className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-1.5 text-xs font-medium text-amber-800 hover:bg-amber-100 disabled:opacity-50"
          >
            {stopping ? "Stopping after this batch…" : "Stop after current batch"}
          </button>
        ) : null}
      </div>
    </div>
  );
}
