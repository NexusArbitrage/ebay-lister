/**
 * Photo carousel + curating controls for one draft.
 *
 * Every operation is owned by the backend: reorder (which also picks the primary image),
 * destructive pixel edits (rotate / crop), delete, exclude and restore. "Set as primary" is
 * just a reorder with the chosen photo first, so there is exactly one code path that decides
 * `sort_index` / `is_primary` — the invariant that matters when Step 6 builds the
 * `imageUrls` array for eBay.
 *
 * Once the product is published/archived/sold the backend locks the photo set
 * (`409 PRODUCT_PHOTOS_LOCKED`); `editable={false}` mirrors that by disabling every mutation
 * control. The QR label shot has no restore, edit or delete button: the backend refuses it,
 * and the UI should not pretend otherwise.
 */

import { useEffect, useMemo, useState } from "react";

import { productApi } from "../../api/endpoints";
import type { Photo, PhotoCropBox, PhotoRotateDegrees } from "../../api/types";
import { CropDialog } from "./CropDialog";

interface PhotoCarouselProps {
  photos: Photo[];
  excludedPhotos: Photo[];
  busy?: boolean;
  /** False while the product status locks the photo set (publishing/published/sold/…). */
  editable?: boolean;
  onReorder: (photoIds: number[]) => void;
  onExclude: (photoId: number) => void;
  onRestore: (photoId: number) => void;
  onRotate: (photoId: number, degrees: PhotoRotateDegrees) => void;
  onCrop: (photoId: number, box: PhotoCropBox) => void;
  onDelete: (photoId: number) => void;
}

export function PhotoCarousel({
  photos,
  excludedPhotos,
  busy = false,
  editable = true,
  onReorder,
  onExclude,
  onRestore,
  onRotate,
  onCrop,
  onDelete,
}: PhotoCarouselProps) {
  const [selectedId, setSelectedId] = useState<number | null>(photos[0]?.id ?? null);
  const [showExcluded, setShowExcluded] = useState(false);
  const [cropOpen, setCropOpen] = useState(false);

  const all = useMemo(() => [...photos, ...excludedPhotos], [photos, excludedPhotos]);

  // Keep the selection valid when the photo set changes (exclude, restore, product switch).
  useEffect(() => {
    if (selectedId !== null && all.some((photo) => photo.id === selectedId)) return;
    setSelectedId(photos[0]?.id ?? excludedPhotos[0]?.id ?? null);
  }, [all, excludedPhotos, photos, selectedId]);

  const selected = all.find((photo) => photo.id === selectedId) ?? null;

  // Switching photos closes any open crop dialog (it edits one specific photo).
  useEffect(() => {
    setCropOpen(false);
  }, [selectedId]);

  const makePrimary = (photoId: number) => {
    const rest = photos.filter((photo) => photo.id !== photoId).map((photo) => photo.id);
    onReorder([photoId, ...rest]);
  };

  const moveSelected = (delta: -1 | 1) => {
    if (!selected) return;
    const index = photos.findIndex((photo) => photo.id === selected.id);
    const target = index + delta;
    if (index < 0 || target < 0 || target >= photos.length) return;
    const next = photos.map((photo) => photo.id);
    [next[index], next[target]] = [next[target], next[index]];
    onReorder(next);
  };

  const confirmDelete = (photo: Photo) => {
    const warning = "This removes the local image files and cannot be undone.";
    if (!window.confirm(`Delete ${photo.filename}? ${warning}`)) return;
    onDelete(photo.id);
  };

  const thumbnails = showExcluded ? all : photos;
  const activeIndex = selected
    ? photos.findIndex((photo) => photo.id === selected.id)
    : -1;
  const canEditSelected =
    editable &&
    selected !== null &&
    selected.status !== "EXCLUDED" &&
    !selected.is_qr_boundary;
  const canDeleteSelected =
    editable && selected !== null && !selected.is_qr_boundary;

  if (all.length === 0) {
    return (
      <div className="rounded-xl border border-dashed border-slate-300 bg-white px-4 py-10 text-center text-sm text-slate-500">
        This product has no photos yet. Run an ingestion scan, or assign an orphan photo from
        the Ingestion page.
      </div>
    );
  }

  return (
    <div className="rounded-xl border border-slate-200 bg-white p-3">
      <div className="relative grid min-h-[18rem] place-items-center overflow-hidden rounded-lg bg-slate-100">
        {selected ? (
          <img
            // Remount per photo: a recycled id can reuse the previous node for different
            // pixels, and the browser would keep showing the old frame while the new one loads.
            key={selected.id}
            src={productApi.photoUrl(selected, "full")}
            alt={selected.filename}
            className="max-h-[26rem] w-auto object-contain"
          />
        ) : null}
        {selected ? (
          <div className="absolute left-2 top-2 flex flex-wrap gap-1">
            {selected.is_primary ? <Tag tone="brand">Primary</Tag> : null}
            {selected.is_qr_boundary ? <Tag tone="amber">QR label</Tag> : null}
            {selected.status === "EXCLUDED" ? <Tag tone="slate">Excluded</Tag> : null}
          </div>
        ) : null}
        {selected && selected.status !== "EXCLUDED" ? (
          <div className="absolute inset-x-2 bottom-2 flex flex-wrap items-center justify-end gap-2">
            {selected.is_primary ? null : (
              <button
                type="button"
                disabled={busy || !editable}
                onClick={() => makePrimary(selected.id)}
                className="rounded-md bg-white/95 px-2.5 py-1 text-xs font-medium text-slate-700 shadow-sm ring-1 ring-slate-200 transition-colors hover:bg-white disabled:opacity-50"
              >
                Set as primary
              </button>
            )}
            <button
              type="button"
              disabled={busy || !editable || photos.length <= 1}
              title={photos.length <= 1 ? "A listing needs at least one photo" : undefined}
              onClick={() => onExclude(selected.id)}
              className="rounded-md bg-white/95 px-2.5 py-1 text-xs font-medium text-rose-600 shadow-sm ring-1 ring-rose-200 transition-colors hover:bg-rose-50 disabled:opacity-40"
            >
              Exclude
            </button>
          </div>
        ) : null}
        {selected && selected.status === "EXCLUDED" && !selected.is_qr_boundary ? (
          <div className="absolute inset-x-2 bottom-2 flex justify-end">
            <button
              type="button"
              disabled={busy || !editable}
              onClick={() => onRestore(selected.id)}
              className="rounded-md bg-white/95 px-2.5 py-1 text-xs font-medium text-emerald-700 shadow-sm ring-1 ring-emerald-200 transition-colors hover:bg-emerald-50 disabled:opacity-50"
            >
              Restore to listing
            </button>
          </div>
        ) : null}
      </div>

      {selected && (canEditSelected || canDeleteSelected) ? (
        <div className="mt-2 flex flex-wrap items-center gap-1.5">
          <EditButton
            disabled={busy || !canEditSelected}
            onClick={() => onRotate(selected.id, 270)}
            title="Rotate left 90°"
          >
            ↺ Rotate left
          </EditButton>
          <EditButton
            disabled={busy || !canEditSelected}
            onClick={() => onRotate(selected.id, 90)}
            title="Rotate right 90°"
          >
            ↻ Rotate right
          </EditButton>
          <EditButton
            disabled={busy || !canEditSelected}
            onClick={() => onRotate(selected.id, 180)}
            title="Rotate 180°"
          >
            180°
          </EditButton>
          <EditButton
            disabled={busy || !canEditSelected}
            onClick={() => setCropOpen(true)}
            title="Crop this photo"
          >
            Crop
          </EditButton>
          <EditButton
            disabled={busy || !canEditSelected || activeIndex <= 0}
            onClick={() => moveSelected(-1)}
            title="Move one place earlier"
          >
            ← Move
          </EditButton>
          <EditButton
            disabled={busy || !canEditSelected || activeIndex < 0 || activeIndex >= photos.length - 1}
            onClick={() => moveSelected(1)}
            title="Move one place later"
          >
            Move →
          </EditButton>
          {canDeleteSelected ? (
            <EditButton
              disabled={busy}
              onClick={() => confirmDelete(selected)}
              title="Delete this photo and its local files"
              tone="danger"
            >
              Delete
            </EditButton>
          ) : null}
        </div>
      ) : null}
      {!editable ? (
        <p className="mt-2 text-xs text-slate-500">
          Photos are locked once the listing is publishing, published, sold or archived.
        </p>
      ) : null}

      <div className="mt-3 flex items-center justify-between gap-2">
        <p className="truncate text-xs text-slate-500">
          {selected
            ? `${selected.filename} · ${selected.width ?? "?"}×${selected.height ?? "?"}`
            : "Select a photo"}
        </p>
        <label className="flex shrink-0 items-center gap-2 text-xs text-slate-500">
          <input
            type="checkbox"
            checked={showExcluded}
            onChange={(event) => setShowExcluded(event.target.checked)}
            className="h-3.5 w-3.5 rounded border-slate-300 text-brand-600 focus:ring-brand-500"
          />
          Show excluded ({excludedPhotos.length})
        </label>
      </div>

      <div className="mt-2 flex gap-2 overflow-x-auto pb-1">
        {thumbnails.length === 0 ? (
          <p className="px-1 py-4 text-xs text-slate-400">No photos to show.</p>
        ) : null}
        {thumbnails.map((photo) => {
          const isActive = photo.status !== "EXCLUDED";
          return (
            <button
              key={photo.id}
              type="button"
              onClick={() => setSelectedId(photo.id)}
              aria-label={photo.is_primary ? "Primary photo" : `Photo ${photo.id}`}
              aria-current={photo.id === selectedId}
              className={[
                "relative h-16 w-16 shrink-0 overflow-hidden rounded-md ring-2 transition-colors",
                photo.id === selectedId
                  ? "ring-brand-500"
                  : "ring-transparent hover:ring-slate-300",
                isActive ? "" : "opacity-50",
              ].join(" ")}
            >
              <img
                src={productApi.photoUrl(photo, "thumb")}
                alt=""
                className="h-full w-full object-cover"
              />
              {photo.is_primary ? (
                <span className="absolute left-0 top-0 bg-brand-600 px-1 text-[10px] font-semibold text-white">
                  1
                </span>
              ) : null}
              {isActive ? null : (
                <span className="absolute inset-0 grid place-items-center bg-slate-900/40 text-[10px] font-semibold uppercase text-white">
                  off
                </span>
              )}
            </button>
          );
        })}
      </div>
      {cropOpen && selected && canEditSelected ? (
        <CropDialog
          photo={selected}
          busy={busy}
          onCancel={() => setCropOpen(false)}
          onApply={(box) => {
            setCropOpen(false);
            onCrop(selected.id, box);
          }}
        />
      ) : null}
    </div>
  );
}

function EditButton({
  disabled,
  onClick,
  title,
  tone = "default",
  children,
}: {
  disabled: boolean;
  onClick: () => void;
  title: string;
  tone?: "default" | "danger";
  children: string;
}) {
  return (
    <button
      type="button"
      disabled={disabled}
      onClick={onClick}
      title={title}
      className={[
        "rounded-md bg-white px-2.5 py-1 text-xs font-medium shadow-sm ring-1 transition-colors disabled:opacity-40",
        tone === "danger"
          ? "text-rose-600 ring-rose-200 hover:bg-rose-50"
          : "text-slate-700 ring-slate-200 hover:bg-slate-50",
      ].join(" ")}
    >
      {children}
    </button>
  );
}

function Tag({ tone, children }: { tone: "brand" | "amber" | "slate"; children: string }) {
  const styles = {
    brand: "bg-brand-600 text-white",
    amber: "bg-amber-500 text-white",
    slate: "bg-slate-600 text-white",
  }[tone];
  return (
    <span className={`rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase ${styles}`}>
      {children}
    </span>
  );
}

