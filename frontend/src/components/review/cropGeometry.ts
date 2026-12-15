/**
 * Geometry helpers for the crop dialog.
 *
 * Rectangles are fractions of the displayed image (0..1). Pixel boxes only appear at the
 * edges (display -> natural, natural -> API) so the overlay works at any preview size.
 */

export const MIN_FRACTION = 0.05;

export type CropPreset = "free" | "square";
export type CropCorner = "nw" | "ne" | "sw" | "se";

export interface CropRect {
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface NaturalSize {
  w: number;
  h: number;
}

export interface CropDrag {
  mode: "move" | "resize";
  corner?: CropCorner;
  startX: number;
  startY: number;
  startRect: CropRect;
  anchorX: number;
  anchorY: number;
}

export const clamp = (value: number, min: number, max: number) =>
  Math.min(Math.max(value, min), Math.max(min, max));

/** Largest centered square (in pixels) that fits the image, as fractions. */
export function squareRect(natural: NaturalSize): CropRect {
  if (natural.w <= 0 || natural.h <= 0) return { x: 0, y: 0, w: 1, h: 1 };
  const ratio = natural.w / natural.h;
  const w = ratio >= 1 ? 1 / ratio : 1;
  const h = ratio >= 1 ? 1 : ratio;
  return { x: (1 - w) / 2, y: (1 - h) / 2, w, h };
}

/**
 * New rectangle while dragging a corner. With the 1:1 preset active the result is square in
 * *pixels*, i.e. `w * natural.w === h * natural.h`, which is not a normalized 1:1 ratio
 * unless the image itself is square.
 */
export function resizedRect(
  drag: CropDrag,
  px: number,
  py: number,
  preset: CropPreset,
  natural: NaturalSize,
): CropRect {
  const corner = drag.corner ?? "se";
  const sx = corner === "ne" || corner === "se" ? 1 : -1;
  const sy = corner === "se" || corner === "sw" ? 1 : -1;
  const rawW = (px - drag.anchorX) * sx;
  const rawH = (py - drag.anchorY) * sy;
  const maxW = sx > 0 ? 1 - drag.anchorX : drag.anchorX;
  const maxH = sy > 0 ? 1 - drag.anchorY : drag.anchorY;

  let w: number;
  let h: number;
  if (preset === "square" && natural.w > 0 && natural.h > 0) {
    const wFromHeight = (rawH * natural.h) / natural.w;
    const maxWForSquare = Math.min(maxW, (maxH * natural.h) / natural.w);
    if (maxWForSquare < MIN_FRACTION) return drag.startRect;
    w = clamp(Math.max(rawW, wFromHeight), MIN_FRACTION, maxWForSquare);
    h = (w * natural.w) / natural.h;
  } else {
    w = clamp(rawW, MIN_FRACTION, maxW);
    h = clamp(rawH, MIN_FRACTION, maxH);
  }
  return {
    x: sx > 0 ? drag.anchorX : drag.anchorX - w,
    y: sy > 0 ? drag.anchorY : drag.anchorY - h,
    w,
    h,
  };
}

/** Convert a fractional rectangle to the integer pixel box the backend expects. */
export function toPixelBox(rect: CropRect, natural: NaturalSize) {
  const x = clamp(Math.round(rect.x * natural.w), 0, Math.max(natural.w - 1, 0));
  const y = clamp(Math.round(rect.y * natural.h), 0, Math.max(natural.h - 1, 0));
  const width = clamp(Math.round(rect.w * natural.w), 1, Math.max(natural.w - x, 1));
  const height = clamp(Math.round(rect.h * natural.h), 1, Math.max(natural.h - y, 1));
  return { x, y, width, height };
}
