/**
 * Live backend status indicator.
 *
 * Polls `GET /api/v1/health` every 10s: green when the API answers `200` and every
 * dependency is healthy, amber when the API reports `degraded` (503), red when the
 * request cannot be completed at all.
 */

import { useEffect, useState } from "react";

import { ApiError, api } from "../api/client";

type PillState = "checking" | "online" | "degraded" | "offline";

const POLL_INTERVAL_MS = 10_000;

const STATE_STYLES: Record<PillState, { dot: string; wrapper: string; label: string }> = {
  checking: {
    dot: "bg-slate-400",
    wrapper: "border-slate-200 bg-white text-slate-600",
    label: "Checking API…",
  },
  online: {
    dot: "bg-emerald-500",
    wrapper: "border-emerald-200 bg-emerald-50 text-emerald-700",
    label: "Backend connected",
  },
  degraded: {
    dot: "bg-amber-500",
    wrapper: "border-amber-200 bg-amber-50 text-amber-700",
    label: "Backend degraded",
  },
  offline: {
    dot: "bg-rose-500",
    wrapper: "border-rose-200 bg-rose-50 text-rose-700",
    label: "Backend offline",
  },
};

export function StatusPill() {
  const [state, setState] = useState<PillState>("checking");
  const [detail, setDetail] = useState("Contacting the API…");

  useEffect(() => {
    let active = true;

    const check = async () => {
      try {
        const health = await api.health();
        if (!active) return;
        setState(health.status === "ok" ? "online" : "degraded");
        setDetail(`${health.service} v${health.version} · ${health.database.dialect}`);
      } catch (error) {
        if (!active) return;
        if (error instanceof ApiError && error.status === 503) {
          setState("degraded");
          setDetail(error.message);
        } else {
          setState("offline");
          setDetail(error instanceof Error ? error.message : "API unreachable");
        }
      }
    };

    void check();
    const timer = window.setInterval(() => {
      void check();
    }, POLL_INTERVAL_MS);

    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, []);

  const styles = STATE_STYLES[state];

  return (
    <span
      className={`inline-flex items-center gap-2 rounded-full border px-3 py-1 text-xs font-medium ${styles.wrapper}`}
      title={detail}
      aria-live="polite"
      data-state={state}
    >
      <span className="relative flex h-2 w-2">
        {state === "online" ? (
          <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-emerald-400 opacity-75" />
        ) : null}
        <span className={`relative inline-flex h-2 w-2 rounded-full ${styles.dot}`} />
      </span>
      {styles.label}
    </span>
  );
}
