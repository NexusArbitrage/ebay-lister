/**
 * Settings (PLAN.md §4.8).
 *
 * Three kinds of thing live here, and they are separated on purpose:
 *
 * * **Status** — configuration and cache freshness, so a stale policy cache or an expired
 *   refresh token is visible before it becomes a publish failure.
 * * **Buttons that spend eBay calls** — Refresh Token (1), Sync Policies (3), Sync Categories
 *   (1–2) and Test R2 Storage (a put/head/delete). Each one says how many calls it costs, and
 *   each one reports what came back instead of failing silently.
 * * **Editable rules** — the `listing.seo_rules` toggles/banned words the vision prompt
 *   renders, and `listing.defaults` (currency, quantity, condition) the review form copies.
 *   Both are stored JSON, so changing them needs no migration and no restart.
 */

import type { ReactNode } from "react";
import { useEffect, useState } from "react";

import { ApiError, api } from "../api/client";
import { aiApi, ebayApi, settingsApi } from "../api/endpoints";
import type {
  AppConfigResponse,
  EbayAuthStatus,
  EbayPolicyListResponse,
  SeoRulesResponse,
  StatsResponse,
  StorageTestResponse,
} from "../api/types";
import { PageHeader } from "../components/PageHeader";
import { CONDITION_OPTIONS } from "../components/review/reviewOptions";

type LoadState =
  | { status: "loading" }
  | { status: "error"; message: string }
  | {
      status: "ready";
      config: AppConfigResponse;
      stats: StatsResponse;
      auth: EbayAuthStatus;
      policies: EbayPolicyListResponse;
      rules: SeoRulesResponse;
      defaults: Record<string, unknown>;
    };

type Action = "r2" | "token" | "policies" | "categories" | "location" | "rules" | "defaults" | null;

function message(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Request failed";
}

function formatTime(value: string | null): string {
  if (!value) return "never";
  return new Date(value).toLocaleString();
}

function Card({
  title,
  description,
  children,
  actions,
}: {
  title: string;
  description?: string;
  children: ReactNode;
  actions?: ReactNode;
}) {
  return (
    <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <h3 className="text-sm font-semibold text-slate-800">{title}</h3>
          {description ? <p className="mt-1 text-xs text-slate-500">{description}</p> : null}
        </div>
        {actions ? <div className="flex flex-wrap gap-2">{actions}</div> : null}
      </div>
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

function Button({
  label,
  busy,
  disabled,
  onClick,
  tone = "plain",
}: {
  label: string;
  busy: boolean;
  disabled?: boolean;
  onClick: () => void;
  tone?: "plain" | "primary";
}) {
  const styles =
    tone === "primary"
      ? "bg-brand-600 text-white hover:bg-brand-700"
      : "border border-slate-300 bg-white text-slate-700 hover:bg-slate-50";
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={busy || disabled}
      className={`rounded-lg px-3 py-1.5 text-xs font-semibold disabled:opacity-50 ${styles}`}
    >
      {label}
    </button>
  );
}

/** A boolean rule from `listing.seo_rules`, rendered as an on/off switch. */
function RuleToggle({
  name,
  value,
  onChange,
}: {
  name: string;
  value: boolean;
  onChange: (value: boolean) => void;
}) {
  return (
    <label className="flex items-center justify-between gap-3 border-b border-slate-100 py-1.5 last:border-b-0">
      <span className="font-mono text-xs text-slate-600">{name}</span>
      <input
        type="checkbox"
        checked={value}
        onChange={(event) => onChange(event.target.checked)}
        className="h-4 w-4 rounded border-slate-300 text-brand-600 focus:ring-brand-200"
      />
    </label>
  );
}


export function SettingsPage() {
  const [state, setState] = useState<LoadState>({ status: "loading" });
  const [reloadToken, setReloadToken] = useState(0);
  const [action, setAction] = useState<Action>(null);
  const [notice, setNotice] = useState<{ tone: "ok" | "error"; text: string } | null>(null);
  const [storageResult, setStorageResult] = useState<StorageTestResponse | null>(null);

  // Local drafts for the two editable documents.
  const [ruleDraft, setRuleDraft] = useState<Record<string, unknown>>({});
  const [bannedWords, setBannedWords] = useState("");
  const [defaultDraft, setDefaultDraft] = useState<Record<string, unknown>>({});

  useEffect(() => {
    const controller = new AbortController();
    let active = true;

    const load = async () => {
      try {
        const [config, stats, auth, policies, rules, settings] = await Promise.all([
          api.config(),
          api.stats(),
          ebayApi.authStatus(controller.signal),
          ebayApi.policies(),
          aiApi.rules(controller.signal),
          settingsApi.list(),
        ]);
        if (!active) return;
        const defaultsEntry = settings.items.find((item) => item.key === "listing.defaults");
        const defaults =
          defaultsEntry && typeof defaultsEntry.value === "object" && defaultsEntry.value
            ? (defaultsEntry.value as Record<string, unknown>)
            : {};
        setState({ status: "ready", config, stats, auth, policies, rules, defaults });
        setRuleDraft({ ...rules.rules });
        setBannedWords(
          Array.isArray(rules.rules.banned_words) ? rules.rules.banned_words.join(", ") : "",
        );
        setDefaultDraft({ ...defaults });
      } catch (error) {
        if (error instanceof DOMException && error.name === "AbortError") return;
        if (active) setState({ status: "error", message: message(error) });
      }
    };

    void load();

    return () => {
      active = false;
      controller.abort();
    };
  }, [reloadToken]);

  const reload = () => {
    setState({ status: "loading" });
    setReloadToken((token) => token + 1);
  };

  const runAction = async (kind: Exclude<Action, null>, task: () => Promise<string>) => {
    setAction(kind);
    setNotice(null);
    try {
      const text = await task();
      setNotice({ tone: "ok", text });
      reload();
    } catch (error) {
      setNotice({ tone: "error", text: message(error) });
    } finally {
      setAction(null);
    }
  };

  const saveRules = () =>
    runAction("rules", async () => {
      const words = bannedWords
        .split(",")
        .map((word) => word.trim().toLowerCase())
        .filter(Boolean);
      await aiApi.updateRules({ ...ruleDraft, banned_words: words });
      return "SEO rules saved — the next AI generation uses them immediately.";
    });

  const saveDefaults = () =>
    runAction("defaults", async () => {
      await settingsApi.update("listing.defaults", defaultDraft);
      return "Listing defaults saved.";
    });

  return (
    <>
      <PageHeader
        title="Settings"
        subtitle="Integration status, the eBay and R2 health checks, and the rules the AI drafts and the review form follow."
        badge="Live"
        actions={<Button label="Refresh" busy={false} onClick={reload} />}
      />

      {state.status === "loading" ? (
        <p className="text-sm text-slate-500">Loading configuration…</p>
      ) : null}

      {state.status === "error" ? (
        <div className="rounded-xl border border-rose-200 bg-rose-50 p-5 text-sm text-rose-700">
          {state.message}
        </div>
      ) : null}

      {notice ? (
        <div
          className={`mb-4 rounded-xl px-4 py-3 text-sm ${
            notice.tone === "ok"
              ? "border border-emerald-200 bg-emerald-50 text-emerald-800"
              : "border border-rose-200 bg-rose-50 text-rose-700"
          }`}
        >
          {notice.text}
        </div>
      ) : null}


      {state.status === "ready" ? (
        <div className="grid gap-4">
          <div className="grid gap-4 md:grid-cols-2">
            <Card
              title="eBay"
              description="OAuth state and the two caches that keep publishing free of account and taxonomy calls."
              actions={
                <>
                  <Button
                    label={action === "token" ? "Refreshing…" : "Refresh Token"}
                    busy={action === "token"}
                    disabled={!state.auth.configured}
                    onClick={() =>
                      void runAction("token", async () => {
                        const token = await ebayApi.refreshToken();
                        return `Access token refreshed (${token.seconds_remaining ?? 0}s remaining).`;
                      })
                    }
                  />
                  <Button
                    label={action === "policies" ? "Syncing…" : "Sync Policies"}
                    busy={action === "policies"}
                    disabled={!state.auth.configured}
                    onClick={() =>
                      void runAction("policies", async () => {
                        const result = await ebayApi.syncPolicies();
                        const counts = Object.entries(result.counts)
                          .map(([type, count]) => `${type.toLowerCase()} ${count}`)
                          .join(", ");
                        return `Policies cached: ${result.total} (${counts}) — 3 calls.`;
                      })
                    }
                  />
                  <Button
                    label={action === "categories" ? "Syncing…" : "Sync Categories"}
                    busy={action === "categories"}
                    disabled={!state.auth.configured}
                    onClick={() =>
                      void runAction("categories", async () => {
                        const result = await ebayApi.syncCategories();
                        return `Category tree ${result.tree_id} cached: ${result.categories} categories — 1–2 calls.`;
                      })
                    }
                  />
                  <Button
                    label={action === "location" ? "Checking…" : "Sync Location"}
                    busy={action === "location"}
                    disabled={!state.auth.configured}
                    onClick={() =>
                      void runAction("location", async () => {
                        const result = await ebayApi.syncLocation();
                        return result.created
                          ? `Inventory location "${result.key}" created and stored — 2 calls.`
                          : `Inventory location "${result.key}" already exists — 1 call.`;
                      })
                    }
                  />
                </>
              }
            >
              <div className="mb-3 flex flex-wrap gap-2">
                <Flag label={`env: ${state.auth.environment}`} on={state.auth.configured} />
                <Flag label="token cached" on={state.auth.token_present} />
                <Flag label={`marketplace: ${state.auth.marketplace_id}`} on />
              </div>
              <Row label="API base" value={state.auth.api_base_url} />
              <Row label="Content-Language" value={state.auth.content_language} />
              <Row
                label="Token expires"
                value={
                  state.auth.token_expires_at
                    ? `${formatTime(state.auth.token_expires_at)} (${state.auth.token_seconds_remaining ?? 0}s)`
                    : "not fetched yet"
                }
              />
              <Row
                label="Policies cached"
                value={`${state.auth.policy_cache.items} · ${formatTime(state.auth.policy_cache.fetched_at)}`}
              />
              <Row
                label="Categories cached"
                value={`${state.auth.category_cache.items} · ${formatTime(state.auth.category_cache.fetched_at)}`}
              />
              <div className="mt-3 grid gap-1">
                {state.policies.items.length === 0 ? (
                  <p className="text-xs text-slate-500">
                    No business policies cached yet — publishing needs three policy ids plus a
                    merchant location key.
                  </p>
                ) : (
                  state.policies.items.slice(0, 6).map((policy) => (
                    <Row
                      key={policy.id}
                      label={`${policy.policy_type.toLowerCase()}${policy.is_default ? " (default)" : ""}`}
                      value={`${policy.name ?? "—"} · ${policy.ebay_policy_id}`}
                    />
                  ))
                )}
              </div>
            </Card>

            <Card
              title="Cloudflare R2"
              description="eBay images are public CDN URLs, so no eBay image-upload call is ever made (plan decision D8)."
              actions={
                <Button
                  label={action === "r2" ? "Testing…" : "Test R2 Storage"}
                  busy={action === "r2"}
                  tone="primary"
                  onClick={() =>
                    void runAction("r2", async () => {
                      const result = await settingsApi.testStorage();
                      setStorageResult(result);
                      if (!result.ok) {
                        throw new Error(result.error ?? "Storage test failed");
                      }
                      return `Storage test passed on ${result.backend} in ${result.latency_ms}ms — put, head and delete all worked.`;
                    })
                  }
                />
              }
            >
              <div className="mb-3 flex flex-wrap gap-2">
                <Flag label="R2 configured" on={state.config.features.r2_configured} />
                <Flag
                  label={storageResult ? `backend: ${storageResult.backend}` : "backend: untested"}
                  on={Boolean(storageResult?.ok)}
                />
              </div>
              {storageResult ? (
                <>
                  <Row label="Object key" value={storageResult.key} />
                  <Row label="Public URL" value={storageResult.url ?? "—"} />
                  <Row label="Latency" value={`${storageResult.latency_ms}ms`} />
                  {storageResult.error ? (
                    <Row
                      label="Error"
                      value={`${storageResult.error_code ?? "STORAGE_ERROR"}: ${storageResult.error}`}
                    />
                  ) : null}
                </>
              ) : (
                <p className="text-xs text-slate-500">
                  Run the test to prove the credentials can write, read back and delete{" "}
                  <span className="font-mono">_healthcheck/ping.txt</span>.
                </p>
              )}
            </Card>
          </div>


          <div className="grid gap-4 md:grid-cols-2">
            <Card
              title="Listing rules (SEO)"
              description="Rendered into the vision prompt and enforced after every generation."
              actions={
                <Button
                  label={action === "rules" ? "Saving…" : "Save rules"}
                  busy={action === "rules"}
                  tone="primary"
                  onClick={() => void saveRules()}
                />
              }
            >
              <div className="grid gap-2">
                {Object.entries(state.rules.defaults)
                  .filter(([, value]) => typeof value === "boolean")
                  .map(([name]) => (
                    <RuleToggle
                      key={name}
                      name={name}
                      value={Boolean(ruleDraft[name])}
                      onChange={(value) =>
                        setRuleDraft((current) => ({ ...current, [name]: value }))
                      }
                    />
                  ))}

                <label className="flex items-center justify-between gap-3 border-b border-slate-100 py-1.5">
                  <span className="font-mono text-xs text-slate-600">title_max_chars</span>
                  <input
                    type="number"
                    min={20}
                    max={80}
                    value={Number(ruleDraft.title_max_chars ?? 80)}
                    onChange={(event) =>
                      setRuleDraft((current) => ({
                        ...current,
                        title_max_chars: Number(event.target.value),
                      }))
                    }
                    className="w-20 rounded border border-slate-300 px-2 py-1 text-right text-xs"
                  />
                </label>

                <label className="grid gap-1 py-1.5">
                  <span className="font-mono text-xs text-slate-600">banned_words</span>
                  <input
                    type="text"
                    value={bannedWords}
                    placeholder="rep, replica"
                    onChange={(event) => setBannedWords(event.target.value)}
                    className="rounded border border-slate-300 px-2 py-1 text-xs text-slate-800"
                  />
                  <span className="text-[11px] text-slate-400">Comma separated.</span>
                </label>
              </div>
            </Card>


            <Card
              title="Listing defaults"
              description="What a fresh draft starts from in the review queue."
              actions={
                <Button
                  label={action === "defaults" ? "Saving…" : "Save defaults"}
                  busy={action === "defaults"}
                  onClick={() => void saveDefaults()}
                />
              }
            >
              <div className="grid gap-2">
                <label className="flex items-center justify-between gap-3 border-b border-slate-100 py-1.5">
                  <span className="text-xs text-slate-600">Currency</span>
                  <input
                    type="text"
                    value={String(defaultDraft.currency ?? "USD")}
                    maxLength={3}
                    onChange={(event) =>
                      setDefaultDraft((current) => ({
                        ...current,
                        currency: event.target.value.toUpperCase(),
                      }))
                    }
                    className="w-20 rounded border border-slate-300 px-2 py-1 text-right font-mono text-xs"
                  />
                </label>

                <label className="flex items-center justify-between gap-3 border-b border-slate-100 py-1.5">
                  <span className="text-xs text-slate-600">Quantity</span>
                  <input
                    type="number"
                    min={1}
                    value={Number(defaultDraft.quantity ?? 1)}
                    onChange={(event) =>
                      setDefaultDraft((current) => ({
                        ...current,
                        quantity: Number(event.target.value),
                      }))
                    }
                    className="w-20 rounded border border-slate-300 px-2 py-1 text-right text-xs"
                  />
                </label>

                <label className="flex items-center justify-between gap-3 border-b border-slate-100 py-1.5">
                  <span className="text-xs text-slate-600">Condition</span>
                  <select
                    value={String(defaultDraft.condition_code ?? "USED_GOOD")}
                    onChange={(event) =>
                      setDefaultDraft((current) => ({
                        ...current,
                        condition_code: event.target.value,
                      }))
                    }
                    className="rounded border border-slate-300 px-2 py-1 text-xs"
                  >
                    {CONDITION_OPTIONS.map((option) => (
                      <option key={option.value} value={option.value}>
                        {option.label}
                      </option>
                    ))}
                  </select>
                </label>

                <label className="flex items-center justify-between gap-3 py-1.5">
                  <span className="text-xs text-slate-600">Listing format</span>
                  <input
                    type="text"
                    value={String(defaultDraft.listing_format ?? "fixed_price")}
                    onChange={(event) =>
                      setDefaultDraft((current) => ({
                        ...current,
                        listing_format: event.target.value,
                      }))
                    }
                    className="w-32 rounded border border-slate-300 px-2 py-1 text-right font-mono text-xs"
                  />
                </label>
              </div>
            </Card>
          </div>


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

            <Card title="Database & integrations">
              <div className="mb-3 flex flex-wrap gap-2">
                <Flag label="Gemini" on={state.config.features.gemini_configured} />
                <Flag label="eBay" on={state.config.features.ebay_configured} />
                <Flag label="Cloudflare R2" on={state.config.features.r2_configured} />
                <Flag label="Inbox watcher" on={state.config.features.watcher_enabled} />
              </div>
              <Row label="Products" value={state.stats.total_products} />
              <Row label="SKUs" value={state.stats.total_skus} />
              <Row label="Photos" value={state.stats.total_photos} />
              <Row label="Pending review" value={state.stats.pending_review} />
              <Row label="Approved, not published" value={state.stats.approved_not_published} />
              <Row label="Published" value={state.stats.products_by_status.PUBLISHED ?? 0} />
              <p className="mt-2 text-xs text-slate-500">
                Vision: <span className="font-mono">{state.config.vision_model}</span> via{" "}
                <span className="font-mono">{state.config.vision_provider}</span>
              </p>
            </Card>

            <Card title="Data directories">
              <Row label="Inbox" value={state.config.paths.inbox} />
              <Row label="Processed" value={state.config.paths.processed} />
              <Row label="AI cache" value={state.config.paths.derived_ai} />
              <Row label="Labels" value={state.config.paths.labels} />
            </Card>
          </div>
        </div>
      ) : null}
    </>
  );
}

