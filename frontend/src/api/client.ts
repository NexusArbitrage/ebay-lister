/**
 * Thin typed `fetch` wrapper around the FastAPI backend.
 *
 * Everything the UI needs to know about transport failures is normalised into
 * `ApiError`, so components never have to inspect `Response` objects.
 */

import type {
  ApiErrorEnvelope,
  AppConfigResponse,
  HealthResponse,
  StatsResponse,
} from "./types";

const DEFAULT_BASE_URL = "http://127.0.0.1:8000/api/v1";
const DEFAULT_TIMEOUT_MS = 15_000;

/** Backend base URL, without a trailing slash. */
export const API_BASE_URL = (
  import.meta.env.VITE_API_BASE_URL?.trim() || DEFAULT_BASE_URL
).replace(/\/+$/, "");

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: Record<string, unknown>;

  constructor(
    message: string,
    status: number,
    code = "UNKNOWN_ERROR",
    details: Record<string, unknown> = {},
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.details = details;
  }

  /** `true` when the API answered but reported a problem (4xx/5xx). */
  get isResponseError(): boolean {
    return this.status > 0;
  }
}

function parseJson(raw: string): unknown {
  if (!raw) {
    return null;
  }
  try {
    return JSON.parse(raw) as unknown;
  } catch {
    return raw;
  }
}

function readErrorEnvelope(
  payload: unknown,
): { code: string; message: string; details: Record<string, unknown> } | null {
  if (typeof payload !== "object" || payload === null || !("error" in payload)) {
    return null;
  }
  const envelope = payload as ApiErrorEnvelope;
  if (typeof envelope.error !== "object" || envelope.error === null) {
    return null;
  }
  return {
    code: envelope.error.code ?? "UNKNOWN_ERROR",
    message: envelope.error.message ?? "Request failed",
    details: envelope.error.details ?? {},
  };
}

interface RequestOptions {
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  body?: unknown;
  timeoutMs?: number;
  signal?: AbortSignal;
}

/** One timed `fetch` with the transport failures already turned into `ApiError`. */
async function send(path: string, options: RequestOptions, accept: string): Promise<Response> {
  const { method = "GET", body, timeoutMs = DEFAULT_TIMEOUT_MS, signal } = options;

  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  if (signal) {
    signal.addEventListener("abort", () => controller.abort(), { once: true });
  }

  try {
    return await fetch(`${API_BASE_URL}${path}`, {
      method,
      headers: {
        Accept: accept,
        ...(body === undefined ? {} : { "Content-Type": "application/json" }),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: controller.signal,
    });
  } catch (error) {
    const aborted = error instanceof DOMException && error.name === "AbortError";
    throw new ApiError(
      aborted
        ? `Backend did not respond within ${Math.round(timeoutMs / 1000)}s`
        : "Cannot reach the backend. Is `make api` running?",
      0,
      aborted ? "TIMEOUT" : "NETWORK_ERROR",
    );
  } finally {
    window.clearTimeout(timer);
  }
}

/** A refusal is still the JSON error envelope, whether the route answers JSON or bytes. */
function responseError(response: Response, raw: string): ApiError {
  const envelope = readErrorEnvelope(parseJson(raw));
  return new ApiError(
    envelope?.message ?? `Request failed with status ${response.status}`,
    response.status,
    envelope?.code ?? `HTTP_${response.status}`,
    envelope?.details ?? {},
  );
}

export async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const response = await send(path, options, "application/json");
  const raw = await response.text();
  if (!response.ok) {
    throw responseError(response, raw);
  }
  return parseJson(raw) as T;
}

/**
 * `request` for routes that answer with bytes (the label PDFs) instead of JSON.
 *
 * The failure path is identical: the backend still sends the error envelope, so a 404/409/422
 * surfaces as the same `ApiError` with the same `code` and `details`.
 */
export async function requestBinary(
  path: string,
  options: RequestOptions = {},
): Promise<Blob> {
  const response = await send(path, options, "application/pdf");
  if (!response.ok) {
    throw responseError(response, await response.text());
  }
  return response.blob();
}

/** An object URL that outlives the tab load before it is reclaimed. */
export function blobUrl(blob: Blob): string {
  const url = URL.createObjectURL(blob);
  window.setTimeout(() => URL.revokeObjectURL(url), 60_000);
  return url;
}

/** Fallback when a popup was blocked: hand the same PDF to the browser's download shelf. */
export function saveBlob(blob: Blob, filename: string): void {
  const anchor = document.createElement("a");
  anchor.href = blobUrl(blob);
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
}

/** Typed endpoint helpers for the system routes (business modules live in `endpoints.ts`). */
export const api = {
  health: (): Promise<HealthResponse> => request<HealthResponse>("/health", { timeoutMs: 5_000 }),
  config: (): Promise<AppConfigResponse> => request<AppConfigResponse>("/config"),
  stats: (): Promise<StatsResponse> => request<StatsResponse>("/stats"),
};
