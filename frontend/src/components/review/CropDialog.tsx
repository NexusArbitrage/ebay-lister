/**
 * Crop a listing photo in the review queue.
 *
 * The rectangle is stored as fractions of the image so the same state drives the preview
 * overlay at any display size; on Apply it becomes a pixel box of the natural image (the
 * backend clamps it to the processed copy and rejects a box that misses entirely).
 */

import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
} from "react";

import { productApi } from "../../api/endpoints";
import type { Photo, PhotoCropBox } from "../../api/types";
import {
  clamp,
  resizedRect,
  squareRect,
  toPixelBox,
  type CropCorner,
  type CropDrag,
  type CropPreset,
  type CropRect,
  type NaturalSize,
} from "./cropGeometry";

interface CropDialogProps {
  photo: Photo;
  busy: boolean;
  onCancel: () => void;
  onApply: (box: PhotoCropBox) => void;
}

const CORNERS: { corner: CropCorner; className: string }[] = [
  { corner: "nw", className: "-left-1.5 -top-1.5 cursor-nwse-resize" },
  { corner: "ne", className: "-right-1.5 -top-1.5 cursor-nesw-resize" },
  { corner: "sw", className: "-bottom-1.5 -left-1.5 cursor-nesw-resize" },
  { corner: "se", className: "-bottom-1.5 -right-1.5 cursor-nwse-resize" },
];

export function CropDialog({ photo, busy, onCancel, onApply }: CropDialogProps) {
  const frameRef = useRef<HTMLDivElement | null>(null);
  const dragRef = useRef<CropDrag | null>(null);
  const [natural, setNatural] = useState<NaturalSize>({ w: 0, h: 0 });
  const [preset, setPreset] = useState<CropPreset>("free");
  const [rect, setRect] = useState<CropRect>({ x: 0, y: 0, w: 1, h: 1 });

  const ready = natural.w > 0 && natural.h > 0;
  const source = useMemo(() => productApi.photoUrl(photo, "full"), [photo]);

  useEffect(() => {
    const handler = (event: KeyboardEvent) => {
      if (event.key === "Escape") onCancel();
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [onCancel]);

  const pointerToFraction = (event: ReactPointerEvent) => {
    const bounds = frameRef.current?.getBoundingClientRect();
    if (!bounds || bounds.width === 0 || bounds.height === 0) return null;
    return {
      px: clamp((event.clientX - bounds.left) / bounds.width, 0, 1),
      py: clamp((event.clientY - bounds.top) / bounds.height, 0, 1),
    };
  };

  const capture = (event: ReactPointerEvent<HTMLDivElement>) => {
    event.preventDefault();
    event.stopPropagation();
    event.currentTarget.setPointerCapture(event.pointerId);
  };

  const startMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    const point = pointerToFraction(event);
    if (!point || busy) return;
    capture(event);
    dragRef.current = {
      mode: "move",
      startX: point.px,
      startY: point.py,
      startRect: rect,
      anchorX: rect.x,
      anchorY: rect.y,
    };
  };

  const startResize =
    (corner: CropCorner) => (event: ReactPointerEvent<HTMLDivElement>) => {
      const point = pointerToFraction(event);
      if (!point || busy) return;
      capture(event);
      const anchorX = corner === "nw" || corner === "sw" ? rect.x + rect.w : rect.x;
      const anchorY = corner === "nw" || corner === "ne" ? rect.y + rect.h : rect.y;
      dragRef.current = {
        mode: "resize",
        corner,
        startX: point.px,
        startY: point.py,
        startRect: rect,
        anchorX,
        anchorY,
      };
    };

  const onPointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    const point = drag ? pointerToFraction(event) : null;
    if (!drag || !point) return;
    if (drag.mode === "move") {
      const x = clamp(drag.startRect.x + point.px - drag.startX, 0, 1 - drag.startRect.w);
      const y = clamp(drag.startRect.y + point.py - drag.startY, 0, 1 - drag.startRect.h);
      setRect({ ...drag.startRect, x, y });
      return;
    }
    setRect(resizedRect(drag, point.px, point.py, preset, natural));
  };

  const endDrag = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!dragRef.current) return;
    dragRef.current = null;
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
  };

  const choosePreset = (next: CropPreset) => {
    setPreset(next);
    setRect(next === "square" ? squareRect(natural) : { x: 0, y: 0, w: 1, h: 1 });
  };

  const apply = () => {
    // Guard: never convert from a zero-size natural image (unloaded or broken preview).
    if (!ready || busy) return;
    onApply(toPixelBox(rect, natural));
  };

  const pixelBox = ready
    ? { width: Math.round(rect.w * natural.w), height: Math.round(rect.h * natural.h) }
    : null;

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="Crop photo"
      className="fixed inset-0 z-50 grid place-items-center bg-slate-900/60 p-4"
    >
      <div className="w-full max-w-3xl rounded-xl bg-white p-4 shadow-xl">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-sm font-semibold text-slate-800">Crop {photo.filename}</h2>
            <p className="text-xs text-slate-500">
              Drag the box to move it, or a corner to resize.{" "}
              {pixelBox && ready
                ? `${pixelBox.width}×${pixelBox.height} px of ${natural.w}×${natural.h}`
                : "Loading image…"}
            </p>
          </div>
          <div className="flex items-center gap-1 text-xs">
            <PresetButton active={preset === "free"} onClick={() => choosePreset("free")}>
              Free
            </PresetButton>
            <PresetButton active={preset === "square"} onClick={() => choosePreset("square")}>
              1:1
            </PresetButton>
            <button
              type="button"
              onClick={() =>
                setRect(preset === "square" ? squareRect(natural) : { x: 0, y: 0, w: 1, h: 1 })
              }
              className="rounded-md px-2 py-1 font-medium text-slate-600 hover:bg-slate-100"
            >
              Reset
            </button>
          </div>
        </div>

        <div className="grid max-h-[62vh] place-items-center overflow-auto rounded-lg bg-slate-900 p-2">
          <div ref={frameRef} className="relative inline-block select-none touch-none">
            <img
              src={source}
              alt={photo.filename}
              draggable={false}
              onLoad={(event) =>
                setNatural({
                  w: event.currentTarget.naturalWidth,
                  h: event.currentTarget.naturalHeight,
                })
              }
              className="block max-h-[58vh] max-w-full select-none"
            />
            <div
              onPointerDown={startMove}
              onPointerMove={onPointerMove}
              onPointerUp={endDrag}
              onPointerCancel={endDrag}
              className="absolute cursor-move border border-white shadow-[0_0_0_9999px_rgba(15,23,42,0.55)]"
              style={{
                left: `${rect.x * 100}%`,
                top: `${rect.y * 100}%`,
                width: `${rect.w * 100}%`,
                height: `${rect.h * 100}%`,
              }}
            >
              {CORNERS.map(({ corner, className }) => (
                <div
                  key={corner}
                  onPointerDown={startResize(corner)}
                  onPointerMove={onPointerMove}
                  onPointerUp={endDrag}
                  onPointerCancel={endDrag}
                  className={`absolute h-3.5 w-3.5 rounded-sm border border-slate-700 bg-white ${className}`}
                />
              ))}
            </div>
          </div>
        </div>

        <div className="mt-3 flex items-center justify-end gap-2">
          <button
            type="button"
            onClick={onCancel}
            disabled={busy}
            className="rounded-md px-3 py-1.5 text-sm font-medium text-slate-600 hover:bg-slate-100 disabled:opacity-50"
          >
            Cancel
          </button>
          <button
            type="button"
            onClick={apply}
            disabled={!ready || busy}
            title={ready ? undefined : "The image has not loaded yet"}
            className="rounded-md bg-brand-600 px-3 py-1.5 text-sm font-semibold text-white hover:bg-brand-700 disabled:opacity-50"
          >
            {busy ? "Applying…" : "Apply crop"}
          </button>
        </div>
      </div>
    </div>
  );
}

function PresetButton({
  active,
  onClick,
  children,
}: {
  active: boolean;
  onClick: () => void;
  children: string;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      aria-pressed={active}
      className={[
        "rounded-md px-2 py-1 font-medium transition-colors",
        active ? "bg-brand-600 text-white" : "text-slate-600 hover:bg-slate-100",
      ].join(" ")}
    >
      {children}
    </button>
  );
}
