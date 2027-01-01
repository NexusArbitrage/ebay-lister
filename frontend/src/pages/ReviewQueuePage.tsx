/**
 * The local review queue (Module 4, PLAN.md §4.4).
 *
 * One page, two panes: the FIFO worklist on the left, the editor for the selected draft on
 * the right. Everything is local — no eBay, R2 or Gemini call happens unless the operator
 * presses "Generate AI", and even then the backend decides whether a real provider is
 * configured.
 *
 * The page owns every request (the components are presentational) because two behaviours
 * need to span the whole screen:
 *
 * * **Approve saves first.** Clicking Approve with unsaved edits would otherwise validate
 *   the *stored* draft and report errors for fields the operator already fixed.
 * * **`j` / `k` / `a`.** Keyboard stepping only makes sense with the list, the selection and
 *   the approve action in one place, and it must not fire while a text field has focus.
 * * **Notes save on blur.** "Notes for AI" is persisted alone — only `notes` is merged back
 *   into the open detail, so flushing a note never discards an unsaved title or price.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { ApiError } from "../api/client";
import { productApi, publishApi } from "../api/endpoints";
import type {
  AiGeneration,
  AiJob,
  BatchActionResponse,
  BatchItemResult,
  CategoryCandidate,
  MissingAiIdsResponse,
  PhotoCropBox,
  PhotoRotateDegrees,
  ProductDetail,
  ProductListItem,
  ProductPhotosResponse,
  ProductStatus,
  PublishRunDetail,
  ReviewQueueCounts,
  StatusHistoryEntry,
} from "../api/types";
import { EmptyState } from "../components/EmptyState";
import { PageHeader } from "../components/PageHeader";
import { useStorageBins } from "../hooks/useStorageBins";
import { ListingEditor } from "../components/review/ListingEditor";
import { DeleteDraftDialog } from "../components/review/DeleteDraftDialog";
import { PhotoCarousel } from "../components/review/PhotoCarousel";
import {
  BatchActionBar,
  CLEAR_PRESET_CHOICE,
  type BatchAiProgress,
  type BatchBusy,
} from "../components/review/BatchActionBar";
import { BatchResultPanel } from "../components/review/BatchResultPanel";
import { QueueSidebar, type QuickFilter } from "../components/review/QueueSidebar";
import { usePostagePresets } from "../components/review/usePostagePresets";
import {
  dirtyPayloadFromForm,
  formFromProduct,
  isDirty,
  mergeCategoryIntoForm,
  type ListingForm,
} from "../components/review/listingForm";
import { emptyToNull } from "../components/review/reviewOptions";

const PAGE_SIZE = 25;
const SEARCH_DEBOUNCE_MS = 250;
const JOB_POLL_MS = 1_500;
/** `POST /ai/jobs` caps a job at 20 products (`ai_service.MAX_JOB_PRODUCTS`). */
const AI_JOB_LIMIT = 20;
/** The backlog-wide AI button asks for confirmation above this many drafts. */
const AI_CONFIRM_ABOVE = 20;
const PUBLISH_POLL_MS = 1_500;
const PUBLISH_POLL_MAX_ATTEMPTS = 200;
const TERMINAL_RUN_STATUSES = new Set<PublishRunDetail["status"]>([
  "COMPLETED",
  "COMPLETED_WITH_ERRORS",
  "FAILED",
  "CANCELLED",
]);

interface Filters {
  quick: QuickFilter;
  q: string;
  storageBin: string;
  unassignedOnly: boolean;
}

const INITIAL_FILTERS: Filters = {
  quick: "DRAFTS",
  q: "",
  storageBin: "",
  unassignedOnly: false,
};

/** The four quick-filter chips mapped onto the product-list query parameters. */
const QUICK_FILTER_QUERY: Record<QuickFilter, { status: ProductStatus | "ALL"; hasAi?: boolean }> =
  {
    NO_AI_DRAFT: { status: "DRAFT", hasAi: false },
    DRAFTS: { status: "DRAFT" },
    READY: { status: "APPROVED" },
    EVERYTHING: { status: "ALL" },
  };

/** Mirrors the backend's `LOCKED_PHOTO_STATUSES`: the photo set is frozen once published. */
const LOCKED_PHOTO_STATUSES = new Set<ProductStatus>([
  "PUBLISHING",
  "PUBLISHED",
  "SOLD",
  "ENDED",
  "ARCHIVED",
]);

/**
 * Mirrors the backend's `EDITABLE_NOTES_STATUSES`: "Notes for AI" stays editable while the
 * listing can still change, and freezes once it is live (the API answers 409 after that).
 */
const NOTES_EDITABLE_STATUSES = new Set<ProductStatus>([
  "DRAFT",
  "APPROVED",
  "PUBLISH_FAILED",
]);

/**
 * Mirrors the backend's `QUANTITY_EDITABLE_STATUSES`: the listing quantity is editable until
 * the item is live. From `PUBLISHING` on, eBay/Inventory hold the synced stock figure, so the
 * API answers `409 PRODUCT_QUANTITY_LOCKED` for a change and the editor points at Inventory.
 */
const QUANTITY_EDITABLE_STATUSES = NOTES_EDITABLE_STATUSES;

/** Field-level messages the approval endpoint returns under `details.fields`. */
function fieldErrorsFrom(error: unknown): Record<string, string> {
  if (!(error instanceof ApiError)) return {};
  const fields = error.details.fields;
  if (!fields || typeof fields !== "object" || Array.isArray(fields)) return {};
  const messages: Record<string, string> = {};
  for (const [field, message] of Object.entries(fields as Record<string, unknown>)) {
    messages[field] = String(message);
  }
  return messages;
}

function describeError(error: unknown): string {
  if (error instanceof ApiError) {
    const firstFieldError = Object.values(fieldErrorsFrom(error))[0];
    if (firstFieldError) return `${error.message} ${firstFieldError}`;
    const pydantic = error.details.fields;
    if (Array.isArray(pydantic) && pydantic.length > 0) {
      const first = pydantic[0] as { loc?: string; msg?: string };
      return `${error.message} ${first.loc ?? ""}: ${first.msg ?? ""}`.trim();
    }
    return error.message;
  }
  return error instanceof Error ? error.message : "Something went wrong.";
}

/** Turn a finished publish run's ledger into the shared batch result shape. */
function publishRunResult(run: PublishRunDetail): BatchActionResponse {
  const results: BatchItemResult[] = run.items.map((item) => {
    const first = item.ebay_errors?.[0];
    const code = first?.code === undefined ? null : String(first.code);
    const message = first?.message ?? first?.longMessage ?? null;
    const outcome =
      item.status === "SUCCESS"
        ? "SUCCEEDED"
        : item.status === "FAILED"
          ? "FAILED"
          : "SKIPPED";
    return {
      product_id: item.product_id,
      sku_code: item.sku_code,
      outcome,
      code: outcome === "SUCCEEDED" ? null : (code ?? item.status),
      message: outcome === "SUCCEEDED" ? null : message,
      fields: null,
    };
  });
  return {
    action: run.mode === "DRY_RUN" ? "PUBLISH_DRY_RUN" : "PUBLISH_LIVE",
    total: results.length,
    succeeded: results.filter((row) => row.outcome === "SUCCEEDED").length,
    skipped: results.filter((row) => row.outcome === "SKIPPED").length,
    failed: results.filter((row) => row.outcome === "FAILED").length,
    results,
  };
}


export function ReviewQueuePage() {
  const [filters, setFilters] = useState<Filters>(INITIAL_FILTERS);
  const [searchInput, setSearchInput] = useState("");
  const [pageNumber, setPageNumber] = useState(1);
  const [items, setItems] = useState<ProductListItem[]>([]);
  const [total, setTotal] = useState(0);
  const [counts, setCounts] = useState<ReviewQueueCounts | null>(null);
  const [listLoading, setListLoading] = useState(true);

  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [detail, setDetail] = useState<ProductDetail | null>(null);
  const [form, setForm] = useState<ListingForm | null>(null);
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});
  const [generations, setGenerations] = useState<AiGeneration[]>([]);
  const [history, setHistory] = useState<StatusHistoryEntry[]>([]);

  const [busy, setBusy] = useState(false);
  const [saving, setSaving] = useState(false);
  const [generating, setGenerating] = useState(false);
  /** `true` while the billed "re-read label & re-verify facts" pass is in flight. */
  const [refreshingFacts, setRefreshingFacts] = useState(false);
  /** Delete-draft confirmation: open state, in-flight flag and the server's refusal message. */
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [notesSaving, setNotesSaving] = useState(false);
  /** Product id whose notes-only save just succeeded (drives the subtle "Saved" hint). */
  const [notesSavedFor, setNotesSavedFor] = useState<number | null>(null);
  const [notice, setNoticeState] = useState<{
    tone: "success" | "warn";
    text: string;
  } | null>(null);
  /** Default every existing notice to success; batch publish opts into amber explicitly. */
  const setNotice = useCallback((text: string | null) => {
    setNoticeState(text === null ? null : { tone: "success", text });
  }, []);
  const [error, setError] = useState<string | null>(null);
  /** Non-fatal warnings from the last generation/category pass (eBay unreachable, …). */
  const [warnings, setWarnings] = useState<string[]>([]);
  //: Bumped after a mutation so the detail effect re-reads whatever is selected now.
  const [detailVersion, setDetailVersion] = useState(0);

  // --- Multi-select batch state -------------------------------------------
  const [selectedIds, setSelectedIds] = useState<Set<number>>(new Set());
  const [batchBusy, setBatchBusy] = useState<BatchBusy>(null);
  const [batchForce, setBatchForce] = useState(false);
  const [presetChoice, setPresetChoice] = useState("");
  //: Promoted Listings ad rate as typed; blank clears the override to the account default.
  const [adRateChoice, setAdRateChoice] = useState("");
  const [batchResult, setBatchResult] = useState<{
    title: string;
    result: BatchActionResponse;
  } | null>(null);
  const [aiProgress, setAiProgress] = useState<BatchAiProgress | null>(null);
  const [aiStopping, setAiStopping] = useState(false);
  /** Set by "Stop after current batch": the next ≤20-item AI slice is not started. */
  const aiStopRef = useRef(false);

  //: Known shelves for both bin inputs (one local read, 0 eBay calls), shared by the
  //: sidebar filter and the editor so a newly typed label becomes a suggestion everywhere.
  const { bins: storageBins, refresh: refreshBins } = useStorageBins();
  const { options: postagePresetOptions } = usePostagePresets();

  const reloadDetail = useCallback(() => setDetailVersion((version) => version + 1), []);

  const loadList = useCallback(async (nextPage: number, nextFilters: Filters) => {
    setListLoading(true);
    try {
      const scope = QUICK_FILTER_QUERY[nextFilters.quick];
      const [page, queue] = await Promise.all([
        productApi.list({
          page: nextPage,
          pageSize: PAGE_SIZE,
          status: scope.status,
          hasAi: scope.hasAi,
          q: nextFilters.q,
          storageBin: nextFilters.unassignedOnly ? undefined : nextFilters.storageBin,
          hasBin: nextFilters.unassignedOnly ? false : undefined,
        }),
        productApi.reviewQueue({ page: 1, pageSize: 1 }),
      ]);
      setItems(page.items);
      setTotal(page.total);
      setCounts(queue.counts);
    } catch (caught) {
      setError(describeError(caught));
    } finally {
      setListLoading(false);
    }
  }, []);

  const refreshList = useCallback(
    () => loadList(pageNumber, filters),
    [filters, loadList, pageNumber],
  );

  const refreshDetail = useCallback(async (productId: number) => {
    const [next, gen, hist] = await Promise.all([
      productApi.get(productId),
      productApi.generations(productId),
      productApi.history(productId),
    ]);
    setDetail(next);
    setForm(formFromProduct(next));
    setGenerations(gen);
    setHistory(hist);
    setFieldErrors({});
  }, []);

  // Filters/page → list.
  useEffect(() => {
    void loadList(pageNumber, filters);
  }, [filters, loadList, pageNumber]);

  // A different view is a different selection: clear ticks on any filter/page change.
  useEffect(() => {
    setSelectedIds(new Set());
  }, [filters, pageNumber]);

  // Drop ticked ids that left the page (approved items leave the Drafts view, etc.).
  useEffect(() => {
    setSelectedIds((current) => {
      if (current.size === 0) return current;
      const visible = new Set(items.map((item) => item.id));
      const next = new Set([...current].filter((id) => visible.has(id)));
      return next.size === current.size ? current : next;
    });
  }, [items]);

  // Leaving the page must not keep polling AI jobs in the background.
  useEffect(
    () => () => {
      aiStopRef.current = true;
    },
    [],
  );

  // Debounce the search box into the filter the API sees.
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setFilters((current) =>
        current.q === searchInput ? current : { ...current, q: searchInput },
      );
      setPageNumber(1);
    }, SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [searchInput]);

  // Keep a valid selection: first row when nothing (or something stale) is selected.
  useEffect(() => {
    if (items.length === 0) {
      setSelectedId(null);
      return;
    }
    if (selectedId !== null && items.some((item) => item.id === selectedId)) return;
    setSelectedId(items[0].id);
  }, [items, selectedId]);

  // Selection → detail (+ AI history + status history).
  useEffect(() => {
    if (selectedId === null) {
      setDetail(null);
      setForm(null);
      setGenerations([]);
      setHistory([]);
      setWarnings([]);
      return;
    }
    let active = true;
    void (async () => {
      try {
        const [next, gen, hist] = await Promise.all([
          productApi.get(selectedId),
          productApi.generations(selectedId),
          productApi.history(selectedId),
        ]);
        if (!active) return;
        setDetail(next);
        setForm(formFromProduct(next));
        setGenerations(gen);
        setHistory(hist);
        setFieldErrors({});
        setWarnings([]);
      } catch (caught) {
        if (active) setError(describeError(caught));
      }
    })();
    return () => {
      active = false;
    };
  }, [selectedId, detailVersion]);

  // The confirmation names one SKU, so stepping to another draft closes it: otherwise `j` with
  // the dialog open would leave the button pointing at a draft the operator is no longer reading.
  useEffect(() => {
    setDeleteOpen(false);
    setDeleteError(null);
  }, [selectedId]);

  const onFormChange = (patch: Partial<ListingForm>) => {
    if (patch.notes !== undefined) setNotesSavedFor(null);
    setForm((current) => (current ? { ...current, ...patch } : current));
  };

  const dirty = detail !== null && form !== null && isDirty(detail, form);

  /**
   * Persist the form; returns the refreshed draft, or `null` when the save failed.
   *
   * Every caller — *Save draft*, the pre-AI flush, approve and the state transitions — sends
   * **only the fields the operator actually changed** (`dirtyPayloadFromForm`). That is what
   * lets a draft whose description is still empty be binned, or given a quantity, notes and a
   * price, before the AI pass writes its copy: a whole-form save would send `description: null`
   * and trip the API's "a description is required" rule, which applies to any write that
   * touches the description. A save with nothing to send never leaves the browser — it just
   * re-normalises the form (a whitespace-only edit trims to the stored value).
   */
  const save = useCallback(async (): Promise<ProductDetail | null> => {
    if (!detail || !form) return null;
    if (!isDirty(detail, form)) return detail;
    const payload = dirtyPayloadFromForm(detail, form);
    if (Object.keys(payload).length === 0) {
      // Nothing differs once trimmed: no request to make, but the form still holds the
      // untrimmed text — re-normalise it and confirm the (already stored) draft.
      setForm(formFromProduct(detail));
      setFieldErrors({});
      setNotice("Draft saved.");
      return detail;
    }
    setSaving(true);
    setError(null);
    setNotice(null);
    try {
      const updated = await productApi.update(detail.id, payload);
      setDetail(updated);
      setForm(formFromProduct(updated));
      setFieldErrors({});
      setNotesSavedFor(null);
      setNotice("Draft saved.");
      await refreshList();
      refreshBins();
      return updated;
    } catch (caught) {
      setFieldErrors(fieldErrorsFrom(caught));
      setError(describeError(caught));
      return null;
    } finally {
      setSaving(false);
    }
  }, [detail, form, refreshBins, refreshList]);

  /**
   * Save "Notes for AI" alone, on blur.
   *
   * Only `notes` (and `updated_at`) is merged back into the open detail — never the whole
   * PATCH response through `formFromProduct`, which would throw away unsaved title/price
   * edits the operator is still typing. Returns `false` when the save failed (or is refused
   * because the listing is live), so the bulk-AI flush can stop before generating.
   */
  const saveNotes = useCallback(async (): Promise<boolean> => {
    if (!detail || !form) return true;
    if (!NOTES_EDITABLE_STATUSES.has(detail.status)) return true;
    const stored = formFromProduct(detail).notes;
    if (form.notes === stored) return true;
    const productId = detail.id;
    setNotesSaving(true);
    setError(null);
    try {
      const updated = await productApi.update(productId, { notes: emptyToNull(form.notes) });
      const saved = updated.notes ?? "";
      setDetail((current) =>
        current === null || current.id !== productId
          ? current
          : { ...current, notes: updated.notes, updated_at: updated.updated_at },
      );
      // Normalise the trimmed value in the form only when the operator has not typed on.
      setForm((current) =>
        current === null || current.notes.trim() !== saved ? current : { ...current, notes: saved },
      );
      setNotesSavedFor(productId);
      await refreshList();
      return true;
    } catch (caught) {
      setError(describeError(caught));
      return false;
    } finally {
      setNotesSaving(false);
    }
  }, [detail, form, refreshList]);

  /** Persist any unsaved notes before an action reads the stored row (bulk AI). */
  const flushNotes = useCallback(async (): Promise<boolean> => {
    if (!detail || !form) return true;
    if (!NOTES_EDITABLE_STATUSES.has(detail.status)) return true;
    if (form.notes === formFromProduct(detail).notes) return true;
    return saveNotes();
  }, [detail, form, saveNotes]);

  const approve = useCallback(async () => {
    if (!detail) return;
    setBusy(true);
    setError(null);
    setFieldErrors({});
    try {
      // Save first: validate the draft the operator is looking at, not the stored one.
      const saved = dirty ? await save() : detail;
      if (!saved) return;
      await productApi.approve(saved.id);
      setNotice(`${saved.sku_code} approved — it has left the review queue.`);
      await refreshList();
      reloadDetail();
    } catch (caught) {
      setFieldErrors(fieldErrorsFrom(caught));
      setError(describeError(caught));
    } finally {
      setBusy(false);
    }
  }, [detail, dirty, refreshList, reloadDetail, save]);

  const transition = useCallback(
    async (action: "unapprove" | "archive") => {
      if (!detail) return;
      setBusy(true);
      setError(null);
      setNotice(null);
      try {
        if (dirty) {
          const saved = await save();
          if (!saved) return;
        }
        await productApi[action](detail.id);
        setNotice(
          action === "unapprove"
            ? `${detail.sku_code} is back in the review queue.`
            : `${detail.sku_code} archived.`,
        );
        await refreshList();
        reloadDetail();
      } catch (caught) {
        setError(describeError(caught));
      } finally {
        setBusy(false);
      }
    },
    [detail, dirty, refreshList, reloadDetail, save],
  );

  /**
   * Delete the open draft for good.
   *
   * The rows, the local photo files and the SKU all go, so this is only ever reached from the
   * confirmation dialog and only offered while the draft is in DRAFT. The list reload is what
   * clears the selection: the deleted id is gone from `items`, so the selection effect moves to
   * the next draft (or to nothing), and no request is ever made for the deleted product.
   */
  const deleteDraft = useCallback(async () => {
    if (!detail) return;
    setDeleting(true);
    setDeleteError(null);
    setError(null);
    setNotice(null);
    try {
      const result = await productApi.deleteDraft(detail.id);
      setDeleteOpen(false);
      setNotice(
        result.sku_freed
          ? `${result.sku_code} deleted — ${result.deleted_photos} photo(s) removed and the SKU is free again.`
          : `${result.sku_code} deleted — ${result.deleted_photos} photo(s) removed.`,
      );
      await refreshList();
      refreshBins();
    } catch (caught) {
      setDeleteError(describeError(caught));
    } finally {
      setDeleting(false);
    }
  }, [detail, refreshBins, refreshList]);

  const generate = useCallback(
    async (force: boolean, refreshFacts = false) => {
      if (!detail) return;
      setGenerating(true);
      setRefreshingFacts(refreshFacts);
      setError(null);
      setNotice(null);
      setWarnings([]);
      try {
        if (dirty) {
          // Flush what the operator actually edited (notes, price, title, bin…) and nothing
          // else: the AI pass is what fills an empty description, so the save sends only the
          // changed fields — the same rule as the editor's *Save draft*.
          const saved = await save();
          if (!saved) return;
        }
        // `refreshFacts` is the billed escape hatch: the backend re-reads the label and re-runs
        // the grounded lookup (two extra AI calls) instead of reusing the cached facts. `force`
        // alone only re-rolls the prose from the facts already cached.
        const result = await productApi.generate(detail.id, force, refreshFacts);
        setWarnings(result.warnings ?? []);
        if (!result.succeeded) {
          setError(
            result.generation.error_message ??
              "The vision model did not return a usable draft; check the generation history.",
          );
        } else {
          setNotice(
            result.cached
              ? "Reused the cached AI draft for these exact photos."
              : refreshFacts
                ? `Label re-read and facts re-verified in ${result.generation.latency_ms ?? "?"} ms.`
                : `AI draft generated in ${result.generation.latency_ms ?? "?"} ms.`,
          );
        }
        await refreshDetail(detail.id);
        await refreshList();
      } catch (caught) {
        setError(describeError(caught));
      } finally {
        setGenerating(false);
        setRefreshingFacts(false);
      }
    },
    [detail, dirty, refreshDetail, refreshList, save],
  );

  /**
   * Swap to an eBay-suggested runner-up chip (`POST /products/{id}/category`).
   *
   * Only the taxonomy-coupled fields (category, condition, item specifics) are merged into
   * the open form, so unsaved title/description/notes edits survive the swap. The backend
   * marks the category manual and filters specifics to the new leaf's aspects.
   */
  const pickCategoryCandidate = useCallback(
    async (candidate: CategoryCandidate) => {
      if (!detail) return;
      setBusy(true);
      setError(null);
      setNotice(null);
      try {
        const result = await productApi.setCategory(
          detail.id,
          candidate.category_id,
          candidate.category_name,
          candidate.category_path,
        );
        setDetail((current) => (current ? { ...current, ...result.product } : current));
        setForm((current) =>
          current ? mergeCategoryIntoForm(current, result.product) : current,
        );
        setWarnings(result.warnings ?? []);
        setNotice(
          `Category set to ${result.product.category_name ?? candidate.category_name} (manual).`,
        );
        await refreshList();
      } catch (caught) {
        setError(describeError(caught));
      } finally {
        setBusy(false);
      }
    },
    [detail, refreshList],
  );

  const applyGeneration = useCallback(
    async (generationId: number) => {
      if (!detail) return;
      setBusy(true);
      setError(null);
      setNotice(null);
      try {
        await productApi.applyGeneration(detail.id, generationId);
        await refreshDetail(detail.id);
        setNotice(`Restored AI draft #${generationId}.`);
      } catch (caught) {
        setError(describeError(caught));
      } finally {
        setBusy(false);
      }
    },
    [detail, refreshDetail],
  );


  /** Apply a photo mutation response to the open draft without re-fetching everything. */
  const applyPhotoSet = useCallback((photos: ProductPhotosResponse) => {
    setDetail((current) =>
      current === null
        ? current
        : {
            ...current,
            photos: photos.photos,
            excluded_photos: photos.excluded_photos,
            photo_count: photos.photos.length + photos.excluded_photos.length,
            active_photo_count: photos.photos.length,
          },
    );
  }, []);

  const reorderPhotos = useCallback(
    async (photoIds: number[]) => {
      if (!detail) return;
      setBusy(true);
      setError(null);
      try {
        applyPhotoSet(await productApi.reorderPhotos(detail.id, photoIds));
        await refreshList();
      } catch (caught) {
        setError(describeError(caught));
      } finally {
        setBusy(false);
      }
    },
    [applyPhotoSet, detail, refreshList],
  );

  const excludePhoto = useCallback(
    async (photoId: number) => {
      if (!detail) return;
      setBusy(true);
      setError(null);
      setNotice(null);
      try {
        const result = await productApi.excludePhoto(detail.id, photoId);
        applyPhotoSet(result);
        if (result.unapproved) {
          setNotice("Photo excluded. With no listing photos left, the product is back in DRAFT.");
          await refreshDetail(detail.id);
        } else {
          setNotice(
            result.promoted_photo_id
              ? "Photo excluded; the next photo is now primary."
              : "Photo excluded from the listing.",
          );
        }
        await refreshList();
      } catch (caught) {
        setError(describeError(caught));
      } finally {
        setBusy(false);
      }
    },
    [applyPhotoSet, detail, refreshDetail, refreshList],
  );

  const restorePhoto = useCallback(
    async (photoId: number) => {
      if (!detail) return;
      setBusy(true);
      setError(null);
      setNotice(null);
      try {
        applyPhotoSet(await productApi.restorePhoto(detail.id, photoId));
        setNotice("Photo restored to the end of the listing.");
        await refreshList();
      } catch (caught) {
        setError(describeError(caught));
      } finally {
        setBusy(false);
      }
    },
    [applyPhotoSet, detail, refreshList],
  );

  const rotatePhoto = useCallback(
    async (photoId: number, degrees: PhotoRotateDegrees) => {
      if (!detail) return;
      setBusy(true);
      setError(null);
      setNotice(null);
      try {
        applyPhotoSet(await productApi.rotatePhoto(detail.id, photoId, degrees));
        setNotice("Photo rotated.");
        await refreshList();
      } catch (caught) {
        setError(describeError(caught));
      } finally {
        setBusy(false);
      }
    },
    [applyPhotoSet, detail, refreshList],
  );

  const cropPhoto = useCallback(
    async (photoId: number, box: PhotoCropBox) => {
      if (!detail) return;
      setBusy(true);
      setError(null);
      setNotice(null);
      try {
        applyPhotoSet(await productApi.cropPhoto(detail.id, photoId, box));
        setNotice("Photo cropped.");
        await refreshList();
      } catch (caught) {
        setError(describeError(caught));
      } finally {
        setBusy(false);
      }
    },
    [applyPhotoSet, detail, refreshList],
  );

  const deletePhoto = useCallback(
    async (photoId: number) => {
      if (!detail) return;
      setBusy(true);
      setError(null);
      setNotice(null);
      try {
        const result = await productApi.deletePhoto(detail.id, photoId);
        applyPhotoSet(result);
        if (result.unapproved) {
          setNotice(
            "Photo deleted. With no listing photos left, the product is back in DRAFT.",
          );
          await refreshDetail(detail.id);
        } else {
          setNotice("Photo deleted.");
        }
        await refreshList();
      } catch (caught) {
        setError(describeError(caught));
      } finally {
        setBusy(false);
      }
    },
    [applyPhotoSet, detail, refreshDetail, refreshList],
  );

  // --- Multi-select batch actions -----------------------------------------
  const selectedOrderedIds = useMemo(
    () => items.filter((item) => selectedIds.has(item.id)).map((item) => item.id),
    [items, selectedIds],
  );

  const toggleSelect = useCallback((productId: number, checked: boolean) => {
    setSelectedIds((current) => {
      const next = new Set(current);
      if (checked) next.add(productId);
      else next.delete(productId);
      return next;
    });
  }, []);

  const toggleSelectPage = useCallback(
    (checked: boolean) => {
      setSelectedIds(checked ? new Set(items.map((item) => item.id)) : new Set());
    },
    [items],
  );

  const clearSelection = useCallback(() => setSelectedIds(new Set()), []);

  const pollJob = async (
    jobId: string,
    onProgress: (completed: number) => void,
  ): Promise<AiJob> => {
    for (;;) {
      const next = await productApi.job(jobId);
      onProgress(next.completed);
      if (next.status === "DONE" || next.status === "FAILED") return next;
      await new Promise((resolve) => window.setTimeout(resolve, JOB_POLL_MS));
    }
  };

  const stopAfterCurrentBatch = useCallback(() => {
    aiStopRef.current = true;
    setAiStopping(true);
  }, []);

  /**
   * Batch AI: slice a list of product ids into sequential ≤20-item jobs (the backend's
   * per-job cap) and poll each one to completion before starting the next. "Stop after
   * current batch" flips `aiStopRef`; the remaining slices are reported as skipped, never
   * silently dropped.
   *
   * Shared by the ticked-selection action and the backlog-wide "Generate AI for all missing
   * drafts" button, so it takes its ids (and their SKU labels) as arguments. Deliberately a
   * plain function: both callers are click handlers, so there is nothing to memoise.
   */
  const runBatchAi = async (
    productIds: number[],
    skuById: Map<number, string>,
    title: string,
    force: boolean,
  ) => {
    if (productIds.length === 0) return;
    setBatchBusy("generate");
    setError(null);
    setNotice(null);
    setBatchResult(null);
    aiStopRef.current = false;
    setAiStopping(false);
    const slices: number[][] = [];
    for (let index = 0; index < productIds.length; index += AI_JOB_LIMIT) {
      slices.push(productIds.slice(index, index + AI_JOB_LIMIT));
    }
    const results: BatchItemResult[] = [];
    let doneBefore = 0;
    try {
      for (let index = 0; index < slices.length; index += 1) {
        const slice = slices[index];
        if (aiStopRef.current) {
          for (const productId of slice) {
            results.push({
              product_id: productId,
              sku_code: skuById.get(productId) ?? null,
              outcome: "SKIPPED",
              code: "CANCELLED",
              message: "Stopped before this batch started.",
              fields: null,
            });
          }
          continue;
        }
        const batch = index + 1;
        setAiProgress({
          batch,
          batches: slices.length,
          done: doneBefore,
          total: productIds.length,
        });
        const job = await productApi.createJob(slice, force);
        const finished = await pollJob(job.id, (completed) => {
          setAiProgress({
            batch,
            batches: slices.length,
            done: Math.min(productIds.length, doneBefore + completed),
            total: productIds.length,
          });
        });
        for (const item of finished.items) {
          const notAttempted = item.status === "PENDING" || item.status === "RUNNING";
          results.push({
            product_id: item.product_id,
            sku_code: skuById.get(item.product_id) ?? null,
            outcome: item.status === "ERROR" ? "FAILED" : notAttempted ? "SKIPPED" : "SUCCEEDED",
            code: notAttempted
              ? "NOT_ATTEMPTED"
              : item.status === "ERROR"
                ? item.error_code
                : null,
            message: notAttempted
              ? "Not attempted (the job stopped early)."
              : item.error_message,
            fields: null,
          });
        }
        doneBefore += slice.length;
        if (finished.error_code === "AI_BUDGET_EXCEEDED") {
          // The daily model budget is spent: stop queueing further slices.
          aiStopRef.current = true;
        }
      }
      const succeeded = results.filter((row) => row.outcome === "SUCCEEDED").length;
      const skipped = results.filter((row) => row.outcome === "SKIPPED").length;
      const failed = results.filter((row) => row.outcome === "FAILED").length;
      setBatchResult({
        title,
        result: {
          action: "GENERATE_AI",
          total: results.length,
          succeeded,
          skipped,
          failed,
          results,
        },
      });
      setNotice(
        `Batch AI finished: ${succeeded} generated, ${skipped} skipped, ${failed} failed.`,
      );
      await refreshList();
      reloadDetail();
    } catch (caught) {
      setError(describeError(caught));
    } finally {
      setBatchBusy(null);
      setAiProgress(null);
      setAiStopping(false);
    }
  };

  /** Batch AI for the ticked rows on this page. */
  const runBatchGenerate = () => {
    if (selectedOrderedIds.length === 0) return;
    const skuById = new Map(items.map((item) => [item.id, item.sku_code]));
    return runBatchAi(selectedOrderedIds, skuById, "Batch AI generation", batchForce);
  };

  /**
   * Backlog-wide: every DRAFT without AI copy, across all pages (the sidebar button).
   *
   * The set comes from `GET /products/missing-ai/ids`, so the current search/bin filter does
   * not narrow it — that is the point (it matches the "No AI" count). Above 20 drafts the
   * operator confirms first; unsaved notes on the open draft are flushed before the jobs run.
   */
  const generateAllMissing = async () => {
    if (batchBusy !== null) return;
    let selection: MissingAiIdsResponse;
    try {
      selection = await productApi.missingAiIds();
    } catch (caught) {
      setError(describeError(caught));
      return;
    }
    if (selection.total === 0) {
      setNotice("Every draft already has AI copy.");
      return;
    }
    if (
      selection.total > AI_CONFIRM_ABOVE &&
      !window.confirm(
        `Generate AI copy for ${selection.total} drafts? It runs in batches of ` +
          `${AI_JOB_LIMIT} and can take several minutes; use "Stop after current batch" ` +
          "to pause between batches.",
      )
    ) {
      return;
    }
    if (!(await flushNotes())) return;
    // `sku_by_id` arrives as a JSON object (string keys); the job rows key on the product id.
    const skuById = new Map<number, string>(
      Object.entries(selection.sku_by_id).map(([id, sku]): [number, string] => [Number(id), sku]),
    );
    // Never force here: every id is a draft without AI copy, so there is nothing to reroll —
    // and the batch bar's "force" checkbox belongs to the ticked-selection run, not this one.
    await runBatchAi(
      selection.product_ids,
      skuById,
      `Generate AI for all missing drafts (${selection.total})`,
      false,
    );
  };

  const assignPostage = useCallback(async () => {
    if (selectedOrderedIds.length === 0 || presetChoice === "") return;
    const preset = presetChoice === CLEAR_PRESET_CHOICE ? null : presetChoice;
    setBatchBusy("postage");
    setError(null);
    setNotice(null);
    try {
      const result = await productApi.assignPostagePreset({
        product_ids: selectedOrderedIds,
        postage_preset: preset,
      });
      setBatchResult({
        title: `Batch postage → ${preset === null ? "account default" : preset}`,
        result,
      });
      setNotice(
        `Postage updated: ${result.succeeded} succeeded, ${result.skipped} skipped, ` +
          `${result.failed} failed.`,
      );
      await refreshList();
      reloadDetail();
    } catch (caught) {
      setError(describeError(caught));
    } finally {
      setBatchBusy(null);
    }
  }, [presetChoice, refreshList, reloadDetail, selectedOrderedIds]);

  const assignAdRate = useCallback(async () => {
    if (selectedOrderedIds.length === 0) return;
    const trimmed = adRateChoice.trim();
    const parsed = trimmed === "" ? null : Number(trimmed);
    const rate = parsed !== null && Number.isFinite(parsed) ? parsed : null;
    setBatchBusy("ad-rate");
    setError(null);
    setNotice(null);
    try {
      const result = await productApi.assignAdRate({
        product_ids: selectedOrderedIds,
        ad_rate_pct: rate,
      });
      setBatchResult({
        title: `Batch ad rate → ${rate === null ? "account default" : `${rate}%`}`,
        result,
      });
      setNotice(
        `Ad rate updated: ${result.succeeded} succeeded, ${result.skipped} skipped, ` +
          `${result.failed} failed (0 eBay calls).`,
      );
      await refreshList();
      reloadDetail();
    } catch (caught) {
      setError(describeError(caught));
    } finally {
      setBatchBusy(null);
    }
  }, [adRateChoice, refreshList, reloadDetail, selectedOrderedIds]);

  const approveBatch = useCallback(async () => {
    if (selectedOrderedIds.length === 0) return;
    setBatchBusy("approve");
    setError(null);
    setNotice(null);
    try {
      const result = await productApi.approveBatch(selectedOrderedIds);
      setBatchResult({ title: "Batch approve", result });
      setNotice(
        `Approved ${result.succeeded} of ${result.total} — ` +
          `${result.skipped} skipped, ${result.failed} failed.`,
      );
      await refreshList();
      reloadDetail();
    } catch (caught) {
      setError(describeError(caught));
    } finally {
      setBatchBusy(null);
    }
  }, [refreshList, reloadDetail, selectedOrderedIds]);

  const pollRun = async (runId: number): Promise<PublishRunDetail> => {
    for (let attempt = 0; attempt < PUBLISH_POLL_MAX_ATTEMPTS; attempt += 1) {
      const detail = await publishApi.run(runId);
      if (TERMINAL_RUN_STATUSES.has(detail.status)) return detail;
      await new Promise((resolve) => window.setTimeout(resolve, PUBLISH_POLL_MS));
    }
    return publishApi.run(runId);
  };

  const publishBatch = useCallback(
    async (dryRun: boolean) => {
      if (selectedOrderedIds.length === 0) return;
      setBatchBusy(dryRun ? "dry-run" : "live");
      setError(null);
      setNotice(null);
      try {
        const started = await publishApi.start({
          product_ids: selectedOrderedIds,
          dry_run: dryRun,
          trigger: "REVIEW_BATCH",
        });
        const finished = await pollRun(started.id);
        const result = publishRunResult(finished);
        setBatchResult({
          title: `${dryRun ? "Dry run" : "Publish run"} #${finished.id} — ${finished.status}`,
          result,
        });
        const hasIssues =
          finished.status === "COMPLETED_WITH_ERRORS" ||
          result.failed > 0 ||
          result.skipped > 0;
        setNoticeState({
          tone: hasIssues ? "warn" : "success",
          text:
            `Run #${finished.id}: ${finished.actual_ebay_calls}/${finished.estimated_ebay_calls} ` +
            `eBay calls, ${result.succeeded} succeeded, ${result.skipped} skipped, ` +
            `${result.failed} failed.`,
        });
        await refreshList();
        reloadDetail();
      } catch (caught) {
        setError(describeError(caught));
      } finally {
        setBatchBusy(null);
      }
    },
    [refreshList, reloadDetail, selectedOrderedIds],
  );

  // j / k / a — ignored while typing, so the shortcuts never eat a keystroke.
  useEffect(() => {
    const handler = (event: KeyboardEvent) => {
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      // A modal owns the keyboard: approving behind the delete confirmation is never intended.
      if (deleteOpen) return;
      const target = event.target as HTMLElement | null;
      if (
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.isContentEditable)
      ) {
        return;
      }
      if (event.key === "j" || event.key === "k") {
        const index = items.findIndex((item) => item.id === selectedId);
        const nextIndex = event.key === "j" ? index + 1 : index - 1;
        if (nextIndex >= 0 && nextIndex < items.length) {
          event.preventDefault();
          setSelectedId(items[nextIndex].id);
        }
        return;
      }
      if (event.key === "a") {
        event.preventDefault();
        void approve();
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [approve, deleteOpen, items, selectedId]);


  const headerActions = (
    <span className="hidden items-center gap-1 text-xs text-slate-400 sm:flex">
      <Kbd>j</Kbd>
      <Kbd>k</Kbd>
      <span className="px-1">move</span>
      <Kbd>a</Kbd>
      <span className="pl-1">approve</span>
    </span>
  );

  return (
    <>
      <PageHeader
        title="Review Queue"
        subtitle="Approve or edit the AI-drafted title, description, item specifics and price for each labelled product."
        actions={headerActions}
      />

      {error ? <Callout tone="error">{error}</Callout> : null}
      {notice ? <Callout tone={notice.tone}>{notice.text}</Callout> : null}
      {warnings.length > 0 ? (
        <WarningsBanner warnings={warnings} onDismiss={() => setWarnings([])} />
      ) : null}

      <div className="flex flex-col gap-4 lg:flex-row lg:items-start">
        <QueueSidebar
          items={items}
          total={total}
          page={pageNumber}
          pageSize={PAGE_SIZE}
          counts={counts}
          quickFilter={filters.quick}
          search={searchInput}
          storageBin={filters.storageBin}
          unassignedOnly={filters.unassignedOnly}
          binOptions={storageBins}
          selectedId={selectedId}
          selectedIds={selectedIds}
          loading={listLoading}
          busy={busy || generating || batchBusy !== null}
          onQuickFilterChange={(quick) => {
            setPageNumber(1);
            setFilters((current) => ({ ...current, quick }));
          }}
          onSearchChange={setSearchInput}
          onStorageBinChange={(storageBin) => {
            setPageNumber(1);
            setFilters((current) => ({ ...current, storageBin }));
          }}
          onUnassignedOnlyChange={(unassignedOnly) => {
            setPageNumber(1);
            setFilters((current) => ({
              ...current,
              unassignedOnly,
              // The two filters are alternatives; ticking the box clears the text box.
              storageBin: unassignedOnly ? "" : current.storageBin,
            }));
          }}
          onSelect={setSelectedId}
          onToggleSelect={toggleSelect}
          onToggleSelectPage={toggleSelectPage}
          onPageChange={setPageNumber}
          onGenerateAllMissing={() => {
            void generateAllMissing();
          }}
        />

        <main className="min-w-0 flex-1 space-y-4">
          {batchResult ? (
            <BatchResultPanel
              title={batchResult.title}
              result={batchResult.result}
              onOpen={setSelectedId}
              onDismiss={() => setBatchResult(null)}
            />
          ) : null}
          {detail === null || form === null ? (
            listLoading ? (
              <div className="rounded-xl border border-slate-200 bg-white px-4 py-16 text-center text-sm text-slate-400">
                Loading the queue…
              </div>
            ) : (
              <EmptyState
                title={
                  filters.quick !== "EVERYTHING"
                    ? "Nothing waiting for review"
                    : "No products match these filters"
                }
                description="Drafts appear here as soon as the ingestion watcher groups your photos by SKU label. Clear the search or switch the quick filter to see other products."
                points={[
                  "Photo carousel with one-click primary, exclude and restore",
                  "Editable title, description, item specifics and price",
                  "Approve validates the draft and shows field errors inline",
                ]}
              />
            )
          ) : (
            <>
              <PhotoCarousel
                // A fresh mount per product: selection, crop state and the main image must
                // not survive a switch where the new product reuses a deleted photo's id.
                key={detail.id}
                photos={detail.photos}
                excludedPhotos={detail.excluded_photos}
                busy={busy}
                editable={!LOCKED_PHOTO_STATUSES.has(detail.status)}
                onReorder={(photoIds) => {
                  void reorderPhotos(photoIds);
                }}
                onExclude={(photoId) => {
                  void excludePhoto(photoId);
                }}
                onRestore={(photoId) => {
                  void restorePhoto(photoId);
                }}
                onRotate={(photoId, degrees) => {
                  void rotatePhoto(photoId, degrees);
                }}
                onCrop={(photoId, box) => {
                  void cropPhoto(photoId, box);
                }}
                onDelete={(photoId) => {
                  void deletePhoto(photoId);
                }}
              />
              {fieldErrors.photos ? (
                <p className="-mt-2 text-xs text-rose-600">{fieldErrors.photos}</p>
              ) : null}
              <ListingEditor
                product={detail}
                form={form}
                fieldErrors={fieldErrors}
                history={history}
                generations={generations}
                binOptions={storageBins}
                busy={busy || generating}
                saving={saving}
                generating={generating}
                dirty={dirty}
                notesEditable={NOTES_EDITABLE_STATUSES.has(detail.status)}
                quantityEditable={QUANTITY_EDITABLE_STATUSES.has(detail.status)}
                notesSaving={notesSaving}
                notesSaved={notesSavedFor === detail.id}
                onFormChange={onFormChange}
                onNotesBlur={() => {
                  void saveNotes();
                }}
                onSave={() => {
                  void save();
                }}
                onApprove={() => {
                  void approve();
                }}
                onUnapprove={() => {
                  void transition("unapprove");
                }}
                onArchive={() => {
                  void transition("archive");
                }}
                onDelete={() => {
                  setDeleteError(null);
                  setDeleteOpen(true);
                }}
                onGenerate={(force) => {
                  void generate(force);
                }}
                onRefreshFacts={() => {
                  // Force as well: the facts may come back identical, and the reviewer asked
                  // for a fresh draft from them, not the cached one.
                  void generate(true, true);
                }}
                refreshingFacts={refreshingFacts}
                onApplyGeneration={(generationId) => {
                  void applyGeneration(generationId);
                }}
                onSelectCandidate={(candidate) => {
                  void pickCategoryCandidate(candidate);
                }}
              />
            </>
          )}
        </main>
      </div>

      {selectedIds.size > 0 || batchBusy === "generate" ? (
        <BatchActionBar
          selectedCount={selectedIds.size}
          busy={batchBusy}
          force={batchForce}
          presetChoice={presetChoice}
          presetOptions={postagePresetOptions}
          adRateChoice={adRateChoice}
          aiProgress={aiProgress}
          stopping={aiStopping}
          onToggleForce={setBatchForce}
          onPresetChange={setPresetChoice}
          onAdRateChange={setAdRateChoice}
          onGenerate={() => {
            void runBatchGenerate();
          }}
          onAssignPostage={() => {
            void assignPostage();
          }}
          onAssignAdRate={() => {
            void assignAdRate();
          }}
          onApprove={() => {
            void approveBatch();
          }}
          onPublish={(dryRun) => {
            void publishBatch(dryRun);
          }}
          onStopAfterCurrent={stopAfterCurrentBatch}
          onClear={clearSelection}
        />
      ) : null}

      {deleteOpen && detail !== null ? (
        <DeleteDraftDialog
          skuCode={detail.sku_code}
          photoCount={detail.photo_count}
          listingPhotoCount={detail.active_photo_count}
          busy={deleting}
          error={deleteError}
          onCancel={() => {
            if (deleting) return;
            setDeleteOpen(false);
            setDeleteError(null);
          }}
          onConfirm={() => {
            void deleteDraft();
          }}
        />
      ) : null}
    </>
  );
}

function WarningsBanner({
  warnings,
  onDismiss,
}: {
  warnings: string[];
  onDismiss: () => void;
}) {
  return (
    <div
      role="status"
      className="mb-4 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-800"
    >
      <div className="flex items-start justify-between gap-3">
        <ul className="list-disc space-y-0.5 pl-4">
          {warnings.map((warning) => (
            <li key={warning}>{warning}</li>
          ))}
        </ul>
        <button
          type="button"
          onClick={onDismiss}
          className="shrink-0 rounded px-1.5 text-xs font-medium text-amber-700 hover:bg-amber-100"
        >
          Dismiss
        </button>
      </div>
    </div>
  );
}

function Callout({
  tone,
  children,
}: {
  tone: "error" | "success" | "warn";
  children: string;
}) {
  const styles =
    tone === "error"
      ? "border-rose-200 bg-rose-50 text-rose-700"
      : tone === "warn"
        ? "border-amber-200 bg-amber-50 text-amber-800"
        : "border-emerald-200 bg-emerald-50 text-emerald-700";
  return (
    <div role="status" className={`mb-4 rounded-lg border px-3 py-2 text-sm ${styles}`}>
      {children}
    </div>
  );
}

function Kbd({ children }: { children: string }) {
  return (
    <kbd className="rounded border border-slate-300 bg-white px-1.5 py-0.5 font-mono text-[10px] text-slate-500">
      {children}
    </kbd>
  );
}


