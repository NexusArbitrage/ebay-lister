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
 *   renders, `listing.defaults` (currency, quantity, condition) the review form copies, and
 *   `ebay.postage_presets` (the parcel classes both editors pick from, roadmap P3). All three
 *   are stored JSON, so changing them needs no migration and no restart.
 */

import type { ReactNode } from "react";
import { useEffect, useState } from "react";

import { ApiError, api } from "../api/client";
import {
  aiApi,
  backupApi,
  ebayApi,
  marketingApi,
  pricingApi,
  settingsApi,
  xeroApi,
} from "../api/endpoints";
import type {
  AppConfigResponse,
  BackupStatusResponse,
  EbayAuthStatus,
  EbayPolicyListResponse,
  MarginDefaults,
  PromotedListings,
  SeoRulesResponse,
  StatsResponse,
  StorageTestResponse,
  SyncPolicy,
  VatSettings,
  VintedInvoicingSettings,
  VintedSellerIdentity,
  XeroAccountsResponse,
  XeroMapping,
  XeroMappingAccount,
  XeroStatusResponse,
} from "../api/types";
import { PageHeader } from "../components/PageHeader";
import { MoneyInput } from "../components/review/MoneyInput";
import {
  CONDITION_OPTIONS,
  DEFAULT_POSTAGE_PRESET,
  POSTAGE_PRESET_OPTIONS,
  formatMoney,
} from "../components/review/reviewOptions";
import { SellingAccountLock } from "../components/vinted/SellingAccountLock";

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

type Action =
  | "r2"
  | "backup"
  | "token"
  | "policies"
  | "categories"
  | "location"
  | "return-rule"
  | "rules"
  | "defaults"
  | "presets"
  | "margin"
  | "promoted"
  | "sync-policy"
  | "vat"
  | "vinted-invoicing"
  | "ensure-campaign"
  | "verify-campaign"
  | "xero-connect"
  | "xero-unlink"
  | "xero-mapping"
  | "xero-accounts"
  | null;

function message(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Request failed";
}

function formatTime(value: string | null): string {
  if (!value) return "never";
  return new Date(value).toLocaleString();
}

/** `12345` → `12.1 KB` (the backup card shows both the archive and its raw snapshot size). */
function formatBytes(value: number | null): string {
  if (value === null || !Number.isFinite(value) || value < 0) return "—";
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
  return `${(value / (1024 * 1024)).toFixed(1)} MB`;
}

/** Normalise the stored `ebay.sync_policy` document the same way the backend does. */
function syncPolicyFrom(value: unknown): SyncPolicy {
  const stored =
    value && typeof value === "object" ? (value as Record<string, unknown>) : {};
  const grace = Number(stored.missing_grace_minutes);
  return {
    auto_pull_content: Boolean(stored.auto_pull_content ?? false),
    auto_end_missing: Boolean(stored.auto_end_missing ?? true),
    missing_grace_minutes: Number.isFinite(grace) && grace >= 0 ? Math.round(grace) : 60,
  };
}

/** Normalise the stored `accounting.uk_vat` document the same way the backend does. */
function vatSettingsFrom(value: unknown): VatSettings {
  const stored =
    value && typeof value === "object" ? (value as Record<string, unknown>) : {};
  const scheme = String(stored.vat_scheme ?? "NONE").toUpperCase();
  const rate = Number(stored.vat_rate_pct);
  const flat = Number(stored.flat_rate_pct);
  return {
    vat_scheme:
      scheme === "STANDARD" || scheme === "FLAT_RATE" || scheme === "MARGIN"
        ? scheme
        : "NONE",
    vat_rate_pct: Number.isFinite(rate) ? Math.min(Math.max(rate, 0), 100) : 20,
    flat_rate_pct: Number.isFinite(flat) ? Math.min(Math.max(flat, 0), 100) : 10,
    ebay_fees_include_vat: Boolean(stored.ebay_fees_include_vat ?? true),
  };
}

/** Normalise the stored `accounting.vinted_invoicing` document the way the backend does. */
function vintedInvoicingFrom(value: unknown): VintedInvoicingSettings {
  const stored =
    value && typeof value === "object" ? (value as Record<string, unknown>) : {};
  const rate = Number(stored.vat_rate_pct);
  const nextInvoice = Number(stored.next_invoice_number);
  const nextCredit = Number(stored.next_credit_note_number);
  const catalogs = Array.isArray(stored.zero_rated_catalog_ids)
    ? stored.zero_rated_catalog_ids
        .map((entry) => Number(entry))
        .filter((entry) => Number.isFinite(entry) && entry > 0)
    : [];
  const issueOn = String(stored.issue_on ?? "CLEARED_AVAILABLE").toUpperCase();
  return {
    enabled: Boolean(stored.enabled ?? false),
    invoice_prefix: String(stored.invoice_prefix ?? "VIN") || "VIN",
    next_invoice_number: Number.isFinite(nextInvoice) && nextInvoice >= 1 ? Math.round(nextInvoice) : 1,
    credit_note_prefix: String(stored.credit_note_prefix ?? "VCN") || "VCN",
    next_credit_note_number:
      Number.isFinite(nextCredit) && nextCredit >= 1 ? Math.round(nextCredit) : 1,
    vat_rate_pct: Number.isFinite(rate) ? Math.min(Math.max(rate, 0), 100) : 0,
    issue_on: issueOn === "DELIVERED_HOLD" ? "DELIVERED_HOLD" : "CLEARED_AVAILABLE",
    notes: String(stored.notes ?? ""),
    zero_rated_catalog_ids: Array.from(new Set(catalogs)),
    auto_issue_on_sync: Boolean(stored.auto_issue_on_sync ?? false),
    hold_unlinked_for_vat_review: Boolean(stored.hold_unlinked_for_vat_review ?? true),
  };
}

/** Normalise the stored `accounting.seller_identity` document the way the backend does. */
function vintedSellerFrom(value: unknown): VintedSellerIdentity {
  const stored =
    value && typeof value === "object" ? (value as Record<string, unknown>) : {};
  const text = (key: string) => String(stored[key] ?? "").trim();
  return {
    legal_name: text("legal_name"),
    trading_name: text("trading_name"),
    address_line1: text("address_line1"),
    address_line2: text("address_line2"),
    city: text("city"),
    postal_code: text("postal_code"),
    country_code: text("country_code"),
    email: text("email"),
    phone: text("phone"),
    vat_registered: Boolean(stored.vat_registered ?? false),
    vat_number: text("vat_number"),
    company_number: text("company_number"),
    place_of_registration: text("place_of_registration"),
  };
}

/** `"1234, 5678"` → `[1234, 5678]` (blanks and non-numbers dropped). */
function catalogIdsFromText(raw: string): number[] {
  const ids = raw
    .split(/[,\s]+/)
    .map((entry) => Number(entry.trim()))
    .filter((entry) => Number.isFinite(entry) && entry > 0);
  return Array.from(new Set(ids));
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

/** The Accounting & UK VAT card body: scheme, rates, fee-VAT flag and the scope pill. */
function VatCardBody({
  draft,
  auth,
  onChange,
}: {
  draft: VatSettings;
  auth: EbayAuthStatus;
  onChange: (patch: Partial<VatSettings>) => void;
}) {
  return (
    <div className="grid gap-2">
      <div className="mb-1 flex flex-wrap gap-2">
        <Flag
          label={`vat scheme ${draft.vat_scheme.toLowerCase()}`}
          on={draft.vat_scheme !== "NONE"}
        />
        <Flag
          label={`finances scope ${
            auth.finances_scope === null ? "unknown" : auth.finances_scope ? "granted" : "missing"
          }`}
          on={auth.finances_scope !== false}
        />
        <Flag
          label={`finances signing key ${
            auth.finances_signing_key_configured ? "configured" : "missing"
          }`}
          on={auth.finances_signing_key_configured}
        />
        <Flag
          label={`eBay fees ${draft.ebay_fees_include_vat ? "include" : "exclude"} VAT`}
          on={draft.ebay_fees_include_vat}
        />
      </div>

      <label className="flex items-center justify-between gap-3 border-b border-slate-100 py-1.5">
        <span className="text-xs text-slate-600">
          VAT scheme
          <span className="mt-0.5 block text-[11px] text-slate-400">
            NONE = not VAT-registered. STANDARD = 20% on VAT-inclusive gross sales. FLAT_RATE =
            a percentage of gross turnover. MARGIN = VAT on the margin of second-hand goods
            (sales − COGS).
          </span>
        </span>
        <select
          value={draft.vat_scheme}
          onChange={(event) => onChange({ vat_scheme: event.target.value as VatSettings["vat_scheme"] })}
          className="rounded border border-slate-300 px-2 py-1 text-xs text-slate-800"
        >
          <option value="NONE">NONE (not registered)</option>
          <option value="STANDARD">STANDARD</option>
          <option value="FLAT_RATE">FLAT_RATE</option>
          <option value="MARGIN">MARGIN</option>
        </select>
      </label>

      <label className="flex items-center justify-between gap-3 border-b border-slate-100 py-1.5">
        <span className="text-xs text-slate-600">Standard VAT rate %</span>
        <input
          type="number"
          min={0}
          max={100}
          step={0.1}
          value={draft.vat_rate_pct}
          onChange={(event) => onChange({ vat_rate_pct: Number(event.target.value) || 0 })}
          className="w-24 rounded border border-slate-300 px-2 py-1 text-right text-xs tabular-nums"
        />
      </label>

      <label className="flex items-center justify-between gap-3 border-b border-slate-100 py-1.5">
        <span className="text-xs text-slate-600">Flat-rate % (scheme FLAT_RATE only)</span>
        <input
          type="number"
          min={0}
          max={100}
          step={0.1}
          value={draft.flat_rate_pct}
          onChange={(event) => onChange({ flat_rate_pct: Number(event.target.value) || 0 })}
          className="w-24 rounded border border-slate-300 px-2 py-1 text-right text-xs tabular-nums"
        />
      </label>

      <label className="flex items-center justify-between gap-3 py-1.5">
        <span className="text-xs text-slate-600">
          eBay fees include VAT
          <span className="mt-0.5 block text-[11px] text-slate-400">
            On, the breakdown reports the VAT inside eBay&apos;s fees as an informational figure
            (reclaimable on the standard scheme).
          </span>
        </span>
        <input
          type="checkbox"
          checked={draft.ebay_fees_include_vat}
          onChange={(event) => onChange({ ebay_fees_include_vat: event.target.checked })}
          className="h-4 w-4 rounded border-slate-300 text-brand-600 focus:ring-brand-200"
        />
      </label>

      <p className="text-[11px] text-slate-400">
        Realized net profit = net payout after shipping − seller output VAT − matched COGS. With
        scheme NONE the VAT term is zero, so profit is simply net payout minus COGS. An order
        with no known cost keeps profit unset — never £0.00.
      </p>
    </div>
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

/** One text field of the Vinted seller-identity document printed on invoices. */
function SellerField({
  label,
  value,
  onChange,
}: {
  label: string;
  value: string;
  onChange: (value: string) => void;
}) {
  return (
    <label className="grid gap-1 text-[11px] font-medium text-slate-500">
      {label}
      <input
        type="text"
        value={value}
        onChange={(event) => onChange(event.target.value)}
        className="rounded border border-slate-300 px-2 py-1 text-xs text-slate-800"
      />
    </label>
  );
}

/** One boolean switch of the Vinted invoicing card. */
function VintedToggle({
  label,
  hint,
  checked,
  onChange,
}: {
  label: string;
  hint: string;
  checked: boolean;
  onChange: (value: boolean) => void;
}) {
  return (
    <label className="flex items-center justify-between gap-3 border-b border-slate-100 py-1.5">
      <span className="text-xs text-slate-600">
        {label}
        <span className="mt-0.5 block text-[11px] text-slate-400">{hint}</span>
      </span>
      <input
        type="checkbox"
        checked={checked}
        onChange={(event) => onChange(event.target.checked)}
        className="h-4 w-4 rounded border-slate-300 text-brand-600 focus:ring-brand-200"
      />
    </label>
  );
}

/** One editable parcel class in the postage card. */
interface PostagePresetDraftRow {
  name: string;
  label: string;
  fulfillmentPolicyId: string;
}

interface PostagePresetDraft {
  /** The class an item that names none ships under. */
  defaultName: string;
  rows: PostagePresetDraftRow[];
}

/**
 * `ebay.postage_presets` → the card's rows.
 *
 * The four built-ins are always shown, because the backend re-adds them whenever the document
 * is read: a card that hid them would look like they had been deleted while both pickers still
 * offered them. Classes the owner added follow, in document order.
 */
function postageDraftFrom(value: unknown): PostagePresetDraft {
  const stored =
    value !== null && typeof value === "object" ? (value as Record<string, unknown>) : {};
  const rawPresets =
    stored.presets !== null && typeof stored.presets === "object"
      ? (stored.presets as Record<string, unknown>)
      : {};
  // Names are the keys products store, so they are matched lower-cased (like the API does).
  const storedPresets: Record<string, unknown> = {};
  for (const [key, entry] of Object.entries(rawPresets)) {
    const name = key.trim().toLowerCase();
    if (name && !(name in storedPresets)) storedPresets[name] = entry;
  }

  const rows: PostagePresetDraftRow[] = [];
  for (const name of [
    ...POSTAGE_PRESET_OPTIONS.map((option) => option.name),
    ...Object.keys(storedPresets),
  ]) {
    if (rows.some((row) => row.name === name)) continue;
    const raw = storedPresets[name];
    const entry = raw !== null && typeof raw === "object" ? (raw as Record<string, unknown>) : {};
    const builtIn = POSTAGE_PRESET_OPTIONS.find((option) => option.name === name);
    rows.push({
      name,
      label:
        typeof entry.label === "string" && entry.label
          ? entry.label
          : (builtIn?.label ?? labelFromName(name)),
      fulfillmentPolicyId:
        typeof entry.fulfillment_policy_id === "string" ? entry.fulfillment_policy_id : "",
    });
  }

  const storedDefault =
    typeof stored.default === "string" ? stored.default.trim().toLowerCase() : "";
  // Same repair rule as the backend's `normalise_postage_presets`: a default naming no row falls
  // back to the seeded class, then to whatever the document happens to start with.
  const fallbackDefault = rows.some((row) => row.name === DEFAULT_POSTAGE_PRESET)
    ? DEFAULT_POSTAGE_PRESET
    : (rows[0]?.name ?? DEFAULT_POSTAGE_PRESET);
  return {
    defaultName: rows.some((row) => row.name === storedDefault) ? storedDefault : fallbackDefault,
    rows,
  };
}

/** The card's rows → the document `GET/PUT /settings/{key}` stores. */
function postageDocumentFrom(draft: PostagePresetDraft): Record<string, unknown> {
  const presets: Record<string, { label: string; fulfillment_policy_id: string }> = {};
  for (const row of draft.rows) {
    const name = row.name.trim().toLowerCase();
    if (!name) continue;
    presets[name] = {
      label: row.label.trim() || labelFromName(name),
      fulfillment_policy_id: row.fulfillmentPolicyId.trim(),
    };
  }
  const wanted = draft.defaultName.trim().toLowerCase();
  const fallbackDefault =
    DEFAULT_POSTAGE_PRESET in presets
      ? DEFAULT_POSTAGE_PRESET
      : (Object.keys(presets)[0] ?? DEFAULT_POSTAGE_PRESET);
  return {
    default: wanted in presets ? wanted : fallbackDefault,
    presets,
  };
}

/** eBay's root category id for Vehicle Parts & Accessories — the P&A `return_policy_rules` root. */
const PA_CATEGORY_ROOT_ID = "131090";

interface ReturnRuleDraft {
  /** The whole `ebay.default_policies` document, so the other keys survive the save. */
  document: Record<string, unknown>;
  /** The policy id mapped to `PA_CATEGORY_ROOT_ID` (`""` = no rule, use the account default). */
  policyId: string;
}

/** The root ids one `return_policy_rules` entry names (a string is accepted by the backend). */
function ruleRoots(rule: unknown): string[] {
  if (!rule || typeof rule !== "object") return [];
  const roots = (rule as { category_root_ids?: unknown }).category_root_ids;
  if (Array.isArray(roots)) return roots.map((root) => String(root).trim());
  return roots ? [String(roots).trim()] : [];
}

/** `ebay.default_policies` → the P&A rule draft the card edits. */
function returnRuleFrom(value: unknown): ReturnRuleDraft {
  const document =
    value !== null && typeof value === "object" ? { ...(value as Record<string, unknown>) } : {};
  const rules = Array.isArray(document.return_policy_rules) ? document.return_policy_rules : [];
  let policyId = "";
  for (const rule of rules) {
    if (!ruleRoots(rule).includes(PA_CATEGORY_ROOT_ID)) continue;
    policyId = String((rule as { return_policy_id?: unknown }).return_policy_id ?? "").trim();
    break;
  }
  return { document, policyId };
}

/**
 * The draft → `ebay.default_policies`. Only the P&A entry changes: every other rule is kept
 * verbatim and a blank selection drops the rule (back to the account default).
 */
function returnRuleDocumentFrom(draft: ReturnRuleDraft): Record<string, unknown> {
  const existing = Array.isArray(draft.document.return_policy_rules)
    ? draft.document.return_policy_rules
    : [];
  const others = existing.filter((rule) => !ruleRoots(rule).includes(PA_CATEGORY_ROOT_ID));
  const policyId = draft.policyId.trim();
  const rules = policyId
    ? [
        ...others,
        {
          name: "Vehicle Parts & Accessories",
          category_root_ids: [PA_CATEGORY_ROOT_ID],
          return_policy_id: policyId,
        },
      ]
    : others;
  return { ...draft.document, return_policy_rules: rules };
}

/** `true` for the four UK classes the backend always offers, which therefore cannot be removed. */
function isBuiltInPreset(name: string): boolean {
  return POSTAGE_PRESET_OPTIONS.some((option) => option.name === name);
}

/** `next_day_courier` → `Next Day Courier`: the label the backend invents for a nameless entry. */
function labelFromName(name: string): string {
  return name
    .replace(/_/g, " ")
    .split(" ")
    .filter(Boolean)
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
    .join(" ");
}

/** The LMB40-LMB49 mapping slots, in the order the card renders them. */
const XERO_SLOT_LABELS: { slot: string; label: string }[] = [
  { slot: "sales", label: "eBay Sales (Revenue) — LMB40" },
  { slot: "refunds", label: "eBay Refunds (Revenue) — LMB41" },
  { slot: "shipping", label: "eBay Shipping (Revenue) — LMB42" },
  { slot: "shipping_refunds", label: "eBay Shipping Refunds (Revenue) — LMB43" },
  { slot: "fees", label: "eBay Fees (Expense) — LMB44, fees AND shipping labels" },
  { slot: "clearing", label: "eBay Dispute Reserved Balances (Liability) — LMB45" },
  { slot: "rollover", label: "eBay Split Month Rollovers (Asset) — LMB46, rollover only" },
  { slot: "sales_tax", label: "eBay Sales Tax (Liability) — LMB47" },
  { slot: "loans", label: "eBay Loans (Liability) — LMB48, never COGS" },
  { slot: "purchases", label: "eBay Purchases (Liability) — LMB49, never COGS" },
];
const XERO_TAX_TYPES = ["OUTPUT2", "ZERORATEDOUTPUT", "INPUT2", "NONE"];

/** Normalise the stored `accounting.xero_mapping` document the same way the backend does. */
function xeroMappingFrom(value: unknown): XeroMapping {
  const stored =
    value && typeof value === "object" ? (value as Record<string, unknown>) : {};
  const rawAccounts =
    stored.accounts && typeof stored.accounts === "object"
      ? (stored.accounts as Record<string, unknown>)
      : {};
  const accounts: Record<string, XeroMappingAccount> = {};
  for (const { slot } of XERO_SLOT_LABELS) {
    const raw =
      rawAccounts[slot] && typeof rawAccounts[slot] === "object"
        ? (rawAccounts[slot] as Record<string, unknown>)
        : {};
    accounts[slot] = {
      code: String(raw.code ?? ""),
      name: String(raw.name ?? slot),
      tax_type: String(raw.tax_type ?? "NONE"),
    };
  }
  const orders = Array.isArray(stored.zero_rated_orders)
    ? stored.zero_rated_orders.map((order) => String(order).trim()).filter(Boolean)
    : [];
  return {
    accounts,
    export_tax_type: String(stored.export_tax_type ?? "ZERORATEDOUTPUT"),
    zero_rated_orders: orders,
    verified: Boolean(stored.verified ?? false),
    cogs_expense_account: String(stored.cogs_expense_account ?? ""),
    inventory_asset_account: String(stored.inventory_asset_account ?? ""),
  };
}

/** The JSON document `PUT /settings/accounting.xero_mapping` stores. */
function xeroMappingDocument(draft: XeroMapping): Record<string, unknown> {
  return {
    accounts: draft.accounts,
    export_tax_type: draft.export_tax_type,
    zero_rated_orders: draft.zero_rated_orders,
    verified: draft.verified,
    cogs_expense_account: draft.cogs_expense_account.trim(),
    inventory_asset_account: draft.inventory_asset_account.trim(),
  };
}

export function SettingsPage() {
  const [state, setState] = useState<LoadState>({ status: "loading" });
  const [reloadToken, setReloadToken] = useState(0);
  const [action, setAction] = useState<Action>(null);
  const [notice, setNotice] = useState<{ tone: "ok" | "error"; text: string } | null>(null);
  const [storageResult, setStorageResult] = useState<StorageTestResponse | null>(null);
  // Database backups card (`GET /backups/status`, 0 network calls).
  const [backupStatus, setBackupStatus] = useState<BackupStatusResponse | null>(null);

  // Local drafts for the editable documents.
  const [ruleDraft, setRuleDraft] = useState<Record<string, unknown>>({});
  const [bannedWords, setBannedWords] = useState("");
  const [defaultDraft, setDefaultDraft] = useState<Record<string, unknown>>({});
  const [postageDraft, setPostageDraft] = useState<PostagePresetDraft>({
    defaultName: DEFAULT_POSTAGE_PRESET,
    rows: [],
  });
  const [newPresetName, setNewPresetName] = useState("");
  // The P&A return policy rule (`ebay.default_policies['return_policy_rules']`, 0 eBay calls).
  const [returnRuleDraft, setReturnRuleDraft] = useState<ReturnRuleDraft>({
    document: {},
    policyId: "",
  });
  // The margin assumptions, edited on the card below and saved via `PUT /pricing/defaults`.
  const [marginDraft, setMarginDraft] = useState<MarginDefaults | null>(null);
  // The Promoted Listings campaign link (`ebay.promoted_listings`), read with 0 eBay calls.
  const [promotedDraft, setPromotedDraft] = useState<PromotedListings | null>(null);
  // The two-way Seller Hub sync policy (`ebay.sync_policy`), read with 0 eBay calls.
  const [syncPolicyDraft, setSyncPolicyDraft] = useState<SyncPolicy | null>(null);
  // The UK VAT assumptions (`accounting.uk_vat`), used by the Finances profit maths.
  const [vatDraft, setVatDraft] = useState<VatSettings | null>(null);
  // The Vinted invoicing documents (0018, backfilled by 0019) — local ledger only.
  const [vintedInvoicingDraft, setVintedInvoicingDraft] =
    useState<VintedInvoicingSettings | null>(null);
  const [vintedSellerDraft, setVintedSellerDraft] = useState<VintedSellerIdentity | null>(null);
  const [vintedCatalogText, setVintedCatalogText] = useState("");
  // The Xero link (`GET /xero/status`, 0 calls): connection flags, scopes and the mapping.
  const [xeroStatus, setXeroStatus] = useState<XeroStatusResponse | null>(null);
  const [xeroMappingDraft, setXeroMappingDraft] = useState<XeroMapping | null>(null);
  const [xeroZeroRatedText, setXeroZeroRatedText] = useState("");
  // The manual verify/load answer (`GET /xero/accounts`, 2 Xero calls) — only after a click.
  const [xeroAccounts, setXeroAccounts] = useState<XeroAccountsResponse | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    let active = true;

    const load = async () => {
      try {
        const [config, stats, auth, policies, rules, settings, margin, promoted, backups, xero] =
          await Promise.all([
            api.config(),
            api.stats(),
            ebayApi.authStatus(controller.signal),
            ebayApi.policies(),
            aiApi.rules(controller.signal),
            settingsApi.list(),
            pricingApi.defaults(controller.signal),
            marketingApi.campaign(controller.signal),
            backupApi.status(controller.signal),
            xeroApi.status(controller.signal).catch(() => null),
          ]);
        if (!active) return;
        const defaultsEntry = settings.items.find((item) => item.key === "listing.defaults");
        const defaults =
          defaultsEntry && typeof defaultsEntry.value === "object" && defaultsEntry.value
            ? (defaultsEntry.value as Record<string, unknown>)
            : {};
        const postageEntry = settings.items.find((item) => item.key === "ebay.postage_presets");
        const defaultPoliciesEntry = settings.items.find(
          (item) => item.key === "ebay.default_policies",
        );
        const syncPolicyEntry = settings.items.find((item) => item.key === "ebay.sync_policy");
        const vatEntry = settings.items.find((item) => item.key === "accounting.uk_vat");
        const vintedInvoicingEntry = settings.items.find(
          (item) => item.key === "accounting.vinted_invoicing",
        );
        const vintedSellerEntry = settings.items.find(
          (item) => item.key === "accounting.seller_identity",
        );
        setState({ status: "ready", config, stats, auth, policies, rules, defaults });
        setSyncPolicyDraft(syncPolicyFrom(syncPolicyEntry?.value));
        setVatDraft(vatSettingsFrom(vatEntry?.value));
        const invoicingDraft = vintedInvoicingFrom(vintedInvoicingEntry?.value);
        setVintedInvoicingDraft(invoicingDraft);
        setVintedCatalogText(invoicingDraft.zero_rated_catalog_ids.join(", "));
        setVintedSellerDraft(vintedSellerFrom(vintedSellerEntry?.value));
        setRuleDraft({ ...rules.rules });
        setBannedWords(
          Array.isArray(rules.rules.banned_words) ? rules.rules.banned_words.join(", ") : "",
        );
        setDefaultDraft({ ...defaults });
        setPostageDraft(postageDraftFrom(postageEntry?.value));
        setReturnRuleDraft(returnRuleFrom(defaultPoliciesEntry?.value));
        setMarginDraft(margin);
        setPromotedDraft(promoted);
        setBackupStatus(backups);
        setXeroStatus(xero);
        const mapping = xero ? xeroMappingFrom(xero.mapping) : null;
        setXeroMappingDraft(mapping);
        setXeroZeroRatedText(mapping ? mapping.zero_rated_orders.join("\n") : "");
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

  const savePostagePresets = () =>
    runAction("presets", async () => {
      const document = postageDocumentFrom(postageDraft);
      await settingsApi.update("ebay.postage_presets", document);
      const count = Object.keys(document.presets as Record<string, unknown>).length;
      return `Postage presets saved — ${count} classes, default "${String(document.default)}".`;
    });

  const saveReturnRule = () =>
    runAction("return-rule", async () => {
      const policyId = returnRuleDraft.policyId.trim();
      await settingsApi.update(
        "ebay.default_policies",
        returnRuleDocumentFrom(returnRuleDraft),
      );
      return policyId
        ? `P&A return policy set to ${policyId} — listings under Vehicle Parts & Accessories (root ${PA_CATEGORY_ROOT_ID}) now ship with it.`
        : "P&A return policy rule cleared — every category uses the account default again.";
    });

  const updateMargin = (patch: Partial<MarginDefaults>) =>
    setMarginDraft((current) => (current ? { ...current, ...patch } : current));

  const updateMarginPostage = (
    preset: string,
    patch: Partial<MarginDefaults["postage"][number]>,
  ) =>
    setMarginDraft((current) =>
      current
        ? {
            ...current,
            postage: current.postage.map((row) =>
              row.preset === preset ? { ...row, ...patch } : row,
            ),
          }
        : current,
    );

  const saveMarginDefaults = () =>
    runAction("margin", async () => {
      if (!marginDraft) return "The margin assumptions have not loaded yet.";
      const saved = await pricingApi.update({
        currency: marginDraft.currency,
        final_value_fee_percent: marginDraft.final_value_fee_percent,
        fixed_fee_cents: marginDraft.fixed_fee_cents,
        ad_rate_percent: marginDraft.ad_rate_percent,
        postage: marginDraft.postage.map((row) => ({
          preset: row.preset,
          cost_cents: row.cost_cents,
          charged_cents: row.charged_cents,
        })),
      });
      setMarginDraft(saved);
      return `Margin assumptions saved — ${saved.final_value_fee_percent}% final value fee plus ${formatMoney(saved.fixed_fee_cents, saved.currency)} per order.`;
    });

  const updatePromoted = (patch: Partial<PromotedListings>) =>
    setPromotedDraft((current) => (current ? { ...current, ...patch } : current));

  const savePromoted = () =>
    runAction("promoted", async () => {
      if (!promotedDraft) return "The Promoted Listings settings have not loaded yet.";
      const saved = await marketingApi.updateCampaign({
        campaign_id: promotedDraft.campaign_id.trim(),
        campaign_name: promotedDraft.campaign_name.trim(),
        auto_advertise: promotedDraft.auto_advertise,
      });
      setPromotedDraft(saved);
      return saved.campaign_id
        ? `Promoted Listings saved — campaign ${saved.campaign_id} (0 eBay calls).`
        : "Promoted Listings saved — no campaign linked yet (0 eBay calls; auto-advertise will skip).";
    });

  const updateSyncPolicy = (patch: Partial<SyncPolicy>) =>
    setSyncPolicyDraft((current) => (current ? { ...current, ...patch } : current));

  const updateVat = (patch: Partial<VatSettings>) =>
    setVatDraft((current) => (current ? { ...current, ...patch } : current));

  const saveVat = () =>
    runAction("vat", async () => {
      if (!vatDraft) return "The VAT settings have not loaded yet.";
      const saved = await settingsApi.update("accounting.uk_vat", {
        vat_scheme: vatDraft.vat_scheme,
        vat_rate_pct: vatDraft.vat_rate_pct,
        flat_rate_pct: vatDraft.flat_rate_pct,
        ebay_fees_include_vat: vatDraft.ebay_fees_include_vat,
      });
      const stored = vatSettingsFrom(saved.value);
      setVatDraft(stored);
      return `VAT settings saved — scheme ${stored.vat_scheme} (0 eBay calls). The Finances breakdown uses them immediately.`;
    });

  const updateVintedInvoicing = (patch: Partial<VintedInvoicingSettings>) =>
    setVintedInvoicingDraft((current) => (current ? { ...current, ...patch } : current));

  const updateVintedSeller = (patch: Partial<VintedSellerIdentity>) =>
    setVintedSellerDraft((current) => (current ? { ...current, ...patch } : current));

  const saveVintedInvoicing = () =>
    runAction("vinted-invoicing", async () => {
      if (!vintedInvoicingDraft || !vintedSellerDraft) {
        return "The Vinted invoicing settings have not loaded yet.";
      }
      // The two counters ride along untouched — the issuer owns them.
      const savedInvoicing = await settingsApi.update("accounting.vinted_invoicing", {
        ...vintedInvoicingDraft,
        zero_rated_catalog_ids: catalogIdsFromText(vintedCatalogText),
      });
      const stored = vintedInvoicingFrom(savedInvoicing.value);
      setVintedInvoicingDraft(stored);
      setVintedCatalogText(stored.zero_rated_catalog_ids.join(", "));
      const savedSeller = await settingsApi.update("accounting.seller_identity", {
        ...vintedSellerDraft,
      });
      setVintedSellerDraft(vintedSellerFrom(savedSeller.value));
      const rate = stored.vat_rate_pct > 0 ? `${stored.vat_rate_pct}%` : "UK 20% fallback";
      const next = `${stored.invoice_prefix}-${String(stored.next_invoice_number).padStart(4, "0")}`;
      return stored.enabled
        ? `Vinted invoicing saved — issuing ON (${rate}, next invoice ${next}). Local ledger only: 0 Dotb calls.`
        : "Vinted invoicing saved — issuing is OFF; nothing is issued until the switch is on.";
    });

  const updateXeroMapping = (patch: Partial<XeroMapping>) =>
    setXeroMappingDraft((current) => (current ? { ...current, ...patch } : current));

  const updateXeroAccount = (slot: string, patch: Partial<XeroMappingAccount>) =>
    setXeroMappingDraft((current) =>
      current
        ? {
            ...current,
            accounts: {
              ...current.accounts,
              [slot]: { ...current.accounts[slot], ...patch },
            },
          }
        : current,
    );

  const connectXero = () =>
    runAction("xero-connect", async () => {
      const { authorize_url } = await xeroApi.authorize();
      window.location.assign(authorize_url);
      return "Redirecting to Xero to choose the organisation…";
    });

  const unlinkXero = () =>
    runAction("xero-unlink", async () => {
      const result = await xeroApi.unlink();
      return result.removed > 0
        ? "Xero organisation unlinked (local only — no Xero call was made)."
        : "No Xero organisation was connected.";
    });

  const loadXeroAccounts = () =>
    runAction("xero-accounts", async () => {
      const result = await xeroApi.accounts();
      setXeroAccounts(result);
      const missing =
        result.missing.length > 0
          ? ` Missing or inactive codes: ${result.missing.join(", ")}.`
          : " Every mapped code exists and is active.";
      return `Loaded ${result.accounts.length} account(s) and ${result.tax_rates.length} tax rate(s) in ${result.xero_calls} Xero calls.${missing}`;
    });

  const saveXeroMapping = () =>
    runAction("xero-mapping", async () => {
      if (!xeroMappingDraft) return "The Xero mapping has not loaded yet.";
      const saved = await settingsApi.update(
        "accounting.xero_mapping",
        xeroMappingDocument(xeroMappingDraft),
      );
      const stored = xeroMappingFrom(saved.value);
      setXeroMappingDraft(stored);
      setXeroZeroRatedText(stored.zero_rated_orders.join("\n"));
      return stored.verified
        ? "Xero mapping saved and marked verified. Pushes still need XERO_PUSH_ENABLED=true and a connected organisation."
        : "Xero mapping saved — not verified yet, so pushes stay blocked.";
    });

  const saveSyncPolicy = () =>
    runAction("sync-policy", async () => {
      if (!syncPolicyDraft) return "The sync policy has not loaded yet.";
      const saved = await settingsApi.update("ebay.sync_policy", {
        auto_pull_content: syncPolicyDraft.auto_pull_content,
        auto_end_missing: syncPolicyDraft.auto_end_missing,
        missing_grace_minutes: Math.max(0, Math.round(syncPolicyDraft.missing_grace_minutes)),
      });
      const next = syncPolicyFrom(saved.value);
      setSyncPolicyDraft(next);
      const content = next.auto_pull_content ? "auto-pulls eBay copy" : "flags drift only";
      const missing = next.auto_end_missing
        ? `auto-ends missing listings after ${next.missing_grace_minutes} min`
        : "keeps missing listings flagged";
      return `Sync policy saved — ${content}, ${missing} (applies on the next sync).`;
    });

  const ensureCampaign = () =>
    runAction("ensure-campaign", async () => {
      const result = await marketingApi.ensureCampaign({
        create: true,
        campaign_name: promotedDraft?.campaign_name ?? null,
      });
      setPromotedDraft(result.campaign);
      const verb = result.created ? "created" : "verified";
      return `Campaign "${result.campaign.campaign_name}" ${verb} (${result.campaign.campaign_id}) — ${result.ebay_calls} eBay call(s).`;
    });

  const verifyCampaign = () =>
    runAction("verify-campaign", async () => {
      const result = await marketingApi.verifyCampaign();
      setPromotedDraft(result.campaign);
      return `Campaign ${result.campaign.campaign_id} verified (${result.campaign.campaign_status ?? "unknown status"}) — ${result.ebay_calls} eBay call(s).`;
    });


  const updatePresetRow = (name: string, patch: Partial<PostagePresetDraftRow>) =>
    setPostageDraft((current) => ({
      ...current,
      rows: current.rows.map((row) => (row.name === name ? { ...row, ...patch } : row)),
    }));

  const addPreset = () => {
    const name = newPresetName
      .trim()
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "_")
      .replace(/^_+|_+$/g, "");
    setNewPresetName("");
    if (!name) return;
    setPostageDraft((current) =>
      current.rows.some((row) => row.name === name)
        ? current
        : { ...current, rows: [...current.rows, { name, label: "", fulfillmentPolicyId: "" }] },
    );
  };

  const removePreset = (name: string) =>
    setPostageDraft((current) => {
      const rows = current.rows.filter((row) => row.name !== name);
      return {
        defaultName:
          current.defaultName === name
            ? (rows[0]?.name ?? DEFAULT_POSTAGE_PRESET)
            : current.defaultName,
        rows,
      };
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
              <div className="mt-3 grid gap-1 text-xs text-slate-600">
                <label className="grid gap-1 font-medium">
                  P&amp;A return policy
                  <select
                    value={returnRuleDraft.policyId}
                    disabled={action !== null}
                    onChange={(event) =>
                      setReturnRuleDraft((current) => ({
                        ...current,
                        policyId: event.target.value,
                      }))
                    }
                    className="rounded-lg border border-slate-300 px-2 py-2 text-sm text-slate-900 outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-100"
                  >
                    <option value="">Account default (no rule)</option>
                    {state.policies.items
                      .filter((policy) => policy.policy_type === "RETURN")
                      .map((policy) => (
                        <option key={policy.id} value={policy.ebay_policy_id}>
                          {policy.name ?? policy.ebay_policy_id} · {policy.ebay_policy_id}
                        </option>
                      ))}
                  </select>
                </label>
                <span className="font-normal text-slate-400">
                  eBay refuses a listing under Vehicle Parts &amp; Accessories (root{" "}
                  {PA_CATEGORY_ROOT_ID}) unless its return policy is 30-day and seller-paid (error
                  25123). Listed above are the cached RETURN policies — pick a compliant one.
                </span>
                <div className="mt-1">
                  <Button
                    label={action === "return-rule" ? "Saving…" : "Save Return Rule"}
                    busy={action === "return-rule"}
                    disabled={action !== null}
                    onClick={() => void saveReturnRule()}
                  />
                </div>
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

            <Card
              title="Database Backups"
              description="A gzipped SQLite snapshot is uploaded to a private R2 bucket once a day (0 eBay calls)."
              actions={
                <Button
                  label={action === "backup" ? "Backing up…" : "Back up now"}
                  busy={action === "backup"}
                  disabled={!backupStatus?.configured || backupStatus.running}
                  tone="primary"
                  onClick={() =>
                    void runAction("backup", async () => {
                      const result = await backupApi.runNow();
                      return `Backup uploaded to ${result.run.bucket}: ${result.run.object_key ?? "—"}`;
                    })
                  }
                />
              }
            >
              {backupStatus ? (
                <>
                  <div className="mb-3 flex flex-wrap gap-2">
                    <Flag label="Backup bucket configured" on={backupStatus.configured} />
                    <Flag
                      label={backupStatus.enabled ? "Daily schedule on" : "Daily schedule paused"}
                      on={backupStatus.enabled}
                    />
                    {backupStatus.running ? <Flag label="Backup running…" on /> : null}
                  </div>
                  {backupStatus.configured ? (
                    <>
                      <Row label="Bucket" value={backupStatus.bucket} />
                      <Row label="Prefix" value={backupStatus.prefix || "(root)"} />
                      <Row
                        label="Schedule"
                        value={`every ${backupStatus.interval_hours}h · keep ${backupStatus.retention_days} days`}
                      />
                      <Row
                        label="Next backup"
                        value={
                          backupStatus.due_now ? "due now" : formatTime(backupStatus.next_due_at)
                        }
                      />
                    </>
                  ) : (
                    <p className="text-xs text-slate-500">
                      Set <span className="font-mono">R2_BACKUP_BUCKET</span> (plus the R2
                      credentials) in <span className="font-mono">backend/.env</span> to enable
                      backups.
                    </p>
                  )}
                  {backupStatus.last_success ? (
                    <>
                      <Row
                        label="Last backup"
                        value={formatTime(backupStatus.last_success.finished_at)}
                      />
                      <Row
                        label="Latest archive"
                        value={backupStatus.last_success.object_key ?? "—"}
                      />
                      <Row
                        label="Size"
                        value={`${formatBytes(backupStatus.last_success.compressed_bytes)} gzip · ${formatBytes(backupStatus.last_success.size_bytes)} snapshot`}
                      />
                    </>
                  ) : null}
                  {backupStatus.latest && backupStatus.latest.status === "FAILED" ? (
                    <p className="mt-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800">
                      Last attempt failed: {backupStatus.latest.error ?? "unknown error"}
                    </p>
                  ) : null}
                  {backupStatus.recent.length > 0 ? (
                    <p className="mt-2 text-xs text-slate-500">
                      {backupStatus.recent.length} recent attempt
                      {backupStatus.recent.length === 1 ? "" : "s"} recorded. Restore with{" "}
                      <span className="font-mono">
                        scripts/restore_db_from_r2.py --download latest --out …
                      </span>
                      .
                    </p>
                  ) : (
                    <p className="mt-2 text-xs text-slate-500">
                      No backup has run yet{backupStatus.configured ? " — press Back up now." : "."}
                    </p>
                  )}
                </>
              ) : (
                <p className="text-xs text-slate-500">Loading the backup status…</p>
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
                    placeholder="replica, fake"
                    onChange={(event) => setBannedWords(event.target.value)}
                    className="rounded border border-slate-300 px-2 py-1 text-xs text-slate-800"
                  />
                  <span className="text-[11px] text-slate-400">
                    Comma separated. The hard floor — rep, reps, replica, replicas — always
                    applies and cannot be removed here.
                  </span>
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
                    value={String(defaultDraft.currency ?? "GBP")}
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

          <Card
            title="Postage presets"
            description="The parcel classes the review form and the inventory drawer offer. A blank policy id inherits the account's default postage; the radio picks the class an item that names none ships under."
            actions={
              <Button
                label={action === "presets" ? "Saving…" : "Save presets"}
                busy={action === "presets"}
                tone="primary"
                onClick={() => void savePostagePresets()}
              />
            }
          >
            <div className="grid gap-2">
              <div className="hidden gap-2 text-[11px] font-semibold uppercase tracking-wide text-slate-400 sm:grid sm:grid-cols-[9rem_1fr_1fr_6rem]">
                <span>Default</span>
                <span>Label</span>
                <span>Fulfillment policy id</span>
                <span />
              </div>
              {postageDraft.rows.map((row) => (
                <div
                  key={row.name}
                  className="grid items-center gap-2 sm:grid-cols-[9rem_1fr_1fr_6rem]"
                >
                  <label className="flex items-center gap-2" title="Used when an item names no class">
                    <input
                      type="radio"
                      name="postage-preset-default"
                      checked={postageDraft.defaultName === row.name}
                      onChange={() =>
                        setPostageDraft((current) => ({ ...current, defaultName: row.name }))
                      }
                      className="h-4 w-4 border-slate-300 text-brand-600 focus:ring-brand-200"
                    />
                    <span className="font-mono text-xs text-slate-600">{row.name}</span>
                  </label>
                  <input
                    type="text"
                    value={row.label}
                    placeholder={labelFromName(row.name)}
                    onChange={(event) => updatePresetRow(row.name, { label: event.target.value })}
                    className="rounded border border-slate-300 px-2 py-1 text-xs text-slate-800"
                  />
                  <input
                    type="text"
                    value={row.fulfillmentPolicyId}
                    placeholder="inherit account default"
                    onChange={(event) =>
                      updatePresetRow(row.name, { fulfillmentPolicyId: event.target.value })
                    }
                    className="rounded border border-slate-300 px-2 py-1 font-mono text-xs text-slate-800"
                  />
                  {isBuiltInPreset(row.name) ? (
                    <span className="text-[11px] text-slate-400">built-in</span>
                  ) : (
                    <button
                      type="button"
                      onClick={() => removePreset(row.name)}
                      className="rounded-lg border border-slate-300 px-2 py-1 text-xs font-semibold text-slate-600 hover:bg-slate-50"
                    >
                      Remove
                    </button>
                  )}
                </div>
              ))}

              <div className="mt-1 flex flex-wrap items-center gap-2 border-t border-slate-100 pt-2">
                <input
                  type="text"
                  value={newPresetName}
                  placeholder="next_day_courier"
                  onChange={(event) => setNewPresetName(event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") {
                      event.preventDefault();
                      addPreset();
                    }
                  }}
                  className="w-48 rounded border border-slate-300 px-2 py-1 font-mono text-xs text-slate-800"
                />
                <Button label="Add class" busy={action === "presets"} onClick={addPreset} />
                <span className="text-[11px] text-slate-400">
                  A class&apos;s name is the key each product stores, so it cannot be renamed —
                  add the new class and move its products across. The four built-ins cannot be
                  removed.
                </span>
              </div>
            </div>
          </Card>
          <Card
            title="Margin assumptions"
            description="Starting points for the UK margin calculator — eBay's final value fee varies by category, seller type and any promotion, so tune these to this account. Every amount here is used by the review page, the inventory drawer and the KPI totals; nothing is sent to eBay."
            actions={
              <Button
                label={action === "margin" ? "Saving…" : "Save assumptions"}
                busy={action === "margin"}
                tone="primary"
                disabled={!marginDraft}
                onClick={() => void saveMarginDefaults()}
              />
            }
          >
            {marginDraft ? (
              <div className="grid gap-3">
                <div className="grid gap-2 sm:grid-cols-3">
                  <label className="grid gap-1">
                    <span className="text-xs text-slate-600">Final value fee %</span>
                    <input
                      type="number"
                      min={0}
                      max={100}
                      step={0.1}
                      value={marginDraft.final_value_fee_percent}
                      onChange={(event) =>
                        updateMargin({
                          final_value_fee_percent: Number(event.target.value),
                        })
                      }
                      className="rounded border border-slate-300 px-2 py-1 text-right text-xs tabular-nums"
                    />
                  </label>
                  <label className="grid gap-1">
                    <span className="text-xs text-slate-600">Fixed fee per order</span>
                    <MoneyInput
                      value={marginDraft.fixed_fee_cents}
                      currency={marginDraft.currency}
                      onChange={(cents) => updateMargin({ fixed_fee_cents: cents ?? 0 })}
                    />
                  </label>
                  <label className="grid gap-1">
                    <span className="text-xs text-slate-600">Account default ad rate %</span>
                    <input
                      type="number"
                      min={0}
                      max={100}
                      step={0.1}
                      value={marginDraft.ad_rate_percent}
                      onChange={(event) =>
                        updateMargin({ ad_rate_percent: Number(event.target.value) })
                      }
                      className="rounded border border-slate-300 px-2 py-1 text-right text-xs tabular-nums"
                    />
                  </label>
                </div>

                <div className="hidden gap-2 text-[11px] font-semibold uppercase tracking-wide text-slate-400 sm:grid sm:grid-cols-[1fr_10rem_10rem]">
                  <span>Parcel class</span>
                  <span>Cost to you</span>
                  <span>Charged to buyer</span>
                </div>
                {marginDraft.postage.map((row) => (
                  <div key={row.preset} className="grid items-center gap-2 sm:grid-cols-[1fr_10rem_10rem]">
                    <span className="flex items-center gap-2 text-xs text-slate-700">
                      {row.label}
                      <span className="font-mono text-[11px] text-slate-400">{row.preset}</span>
                      {row.is_default ? (
                        <span className="rounded-full bg-slate-100 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-slate-500">
                          default
                        </span>
                      ) : null}
                    </span>
                    <MoneyInput
                      value={row.cost_cents}
                      currency={marginDraft.currency}
                      onChange={(cents) =>
                        updateMarginPostage(row.preset, { cost_cents: cents ?? 0 })
                      }
                    />
                    <MoneyInput
                      value={row.charged_cents}
                      currency={marginDraft.currency}
                      onChange={(cents) =>
                        updateMarginPostage(row.preset, { charged_cents: cents ?? 0 })
                      }
                    />
                  </div>
                ))}

                <p className="text-[11px] text-slate-400">
                  Cost is what the parcel costs you to send; charged is the postage the buyer pays.
                  An item with no COGS shows no profit at all — never a £0.00 margin — until you
                  type what it cost.
                </p>
              </div>
            ) : (
              <p className="text-xs text-slate-500">Loading the margin assumptions…</p>
            )}
          </Card>

          <Card
            title="Promoted Listings"
            description="Promoted Listings Standard (cost-per-sale) needs a campaign on the account. Saving the link is free; Verify costs 1 eBay call and Find or create 1–3. Ads are only created for items whose resolved rate is at least 2%."
            actions={
              <>
                <Button
                  label={action === "promoted" ? "Saving…" : "Save link"}
                  busy={action === "promoted"}
                  disabled={!promotedDraft}
                  onClick={() => void savePromoted()}
                />
                <Button
                  label={action === "ensure-campaign" ? "Finding…" : "Find or create"}
                  busy={action === "ensure-campaign"}
                  tone="primary"
                  disabled={!state.auth.configured}
                  onClick={() => void ensureCampaign()}
                />
                <Button
                  label={action === "verify-campaign" ? "Verifying…" : "Verify"}
                  busy={action === "verify-campaign"}
                  disabled={!state.auth.configured || !promotedDraft?.campaign_id.trim()}
                  onClick={() => void verifyCampaign()}
                />
              </>
            }
          >
            {state.auth.marketing_reauth_required ? (
              <p className="mb-3 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800">
                The eBay refresh token lacks the <span className="font-mono">sell.marketing</span>{" "}
                scope, so Promoted Listings calls will be refused. Re-run{" "}
                <span className="font-mono">scripts/ebay_oauth_bootstrap.py</span> and replace{" "}
                <span className="font-mono">EBAY_REFRESH_TOKEN</span>, then restart the API.
              </p>
            ) : null}
            {promotedDraft ? (
              <div className="grid gap-2">
                <div className="mb-1 flex flex-wrap gap-2">
                  <Flag
                    label={promotedDraft.campaign_id ? "campaign linked" : "no campaign"}
                    on={Boolean(promotedDraft.campaign_id)}
                  />
                  <Flag
                    label={`auto-advertise ${promotedDraft.auto_advertise ? "on" : "off"}`}
                    on={promotedDraft.auto_advertise}
                  />
                  <Flag
                    label={`marketing scope ${
                      state.auth.marketing_scope === null
                        ? "unknown"
                        : state.auth.marketing_scope
                          ? "granted"
                          : "missing"
                    }`}
                    on={state.auth.marketing_scope !== false}
                  />
                </div>

                <label className="flex items-center justify-between gap-3 border-b border-slate-100 py-1.5">
                  <span className="text-xs text-slate-600">Campaign id</span>
                  <input
                    type="text"
                    value={promotedDraft.campaign_id}
                    placeholder="leave blank to link later"
                    onChange={(event) => updatePromoted({ campaign_id: event.target.value })}
                    className="w-56 rounded border border-slate-300 px-2 py-1 font-mono text-xs text-slate-800"
                  />
                </label>

                <label className="flex items-center justify-between gap-3 border-b border-slate-100 py-1.5">
                  <span className="text-xs text-slate-600">Campaign name</span>
                  <input
                    type="text"
                    value={promotedDraft.campaign_name}
                    onChange={(event) => updatePromoted({ campaign_name: event.target.value })}
                    className="w-72 rounded border border-slate-300 px-2 py-1 text-xs text-slate-800"
                  />
                </label>

                <label className="flex items-center justify-between gap-3 border-b border-slate-100 py-1.5">
                  <span className="text-xs text-slate-600">
                    Auto-apply ads after publish
                    <span className="mt-0.5 block text-[11px] text-slate-400">
                      Off means ads are only ever created by an explicit Apply.
                    </span>
                  </span>
                  <input
                    type="checkbox"
                    checked={promotedDraft.auto_advertise}
                    onChange={(event) => updatePromoted({ auto_advertise: event.target.checked })}
                    className="h-4 w-4 rounded border-slate-300 text-brand-600 focus:ring-brand-200"
                  />
                </label>

                <Row label="Campaign status" value={promotedDraft.campaign_status ?? "not verified"} />
                <Row label="Verified" value={formatTime(promotedDraft.verified_at)} />
                <p className="text-[11px] text-slate-400">
                  Per-item overrides live on the draft (review queue) and the inventory drawer; a
                  blank override uses the account default ad rate on the Margin assumptions card.
                </p>
              </div>
            ) : (
              <p className="text-xs text-slate-500">Loading the Promoted Listings settings…</p>
            )}
          </Card>

          <Card
            title="Seller Hub sync policy"
            description="How inventory sync reconciles manual eBay-side changes. Saving is local (0 eBay calls) and applies on the next sync immediately."
            actions={
              <Button
                label={action === "sync-policy" ? "Saving…" : "Save policy"}
                busy={action === "sync-policy"}
                disabled={!syncPolicyDraft}
                onClick={() => void saveSyncPolicy()}
              />
            }
          >
            {syncPolicyDraft ? (
              <div className="grid gap-2">
                <label className="flex items-center justify-between gap-3 border-b border-slate-100 py-1.5">
                  <span className="text-xs text-slate-600">
                    Auto-pull Seller Hub copy
                    <span className="mt-0.5 block text-[11px] text-slate-400">
                      Title, description, aspects, condition and category. Off (default) flags
                      drift only — sync never overwrites your copy automatically.
                    </span>
                  </span>
                  <input
                    type="checkbox"
                    checked={syncPolicyDraft.auto_pull_content}
                    onChange={(event) =>
                      updateSyncPolicy({ auto_pull_content: event.target.checked })
                    }
                    className="h-4 w-4 rounded border-slate-300 text-brand-600 focus:ring-brand-200"
                  />
                </label>
                <label className="flex items-center justify-between gap-3 border-b border-slate-100 py-1.5">
                  <span className="text-xs text-slate-600">
                    Auto-end missing listings after the grace window
                    <span className="mt-0.5 block text-[11px] text-slate-400">
                      Off keeps a listing flagged as missing on eBay instead of ending it.
                    </span>
                  </span>
                  <input
                    type="checkbox"
                    checked={syncPolicyDraft.auto_end_missing}
                    onChange={(event) =>
                      updateSyncPolicy({ auto_end_missing: event.target.checked })
                    }
                    className="h-4 w-4 rounded border-slate-300 text-brand-600 focus:ring-brand-200"
                  />
                </label>
                <label className="flex items-center justify-between gap-3 py-1.5">
                  <span className="text-xs text-slate-600">
                    Missing-listing grace window (minutes)
                    <span className="mt-0.5 block text-[11px] text-slate-400">
                      How long a listing that vanished from eBay stays flagged before it is
                      auto-ended. 0 ends it on the first miss; 60 is the default.
                    </span>
                  </span>
                  <input
                    type="number"
                    min={0}
                    max={43200}
                    step={5}
                    value={syncPolicyDraft.missing_grace_minutes}
                    onChange={(event) =>
                      updateSyncPolicy({ missing_grace_minutes: Number(event.target.value) || 0 })
                    }
                    className="w-24 rounded border border-slate-300 px-2 py-1 text-right text-xs tabular-nums"
                  />
                </label>
                <p className="text-[11px] text-slate-400">
                  Price and quantity conflicts always keep the local value and are flagged — they
                  are resolved per row with Use eBay / Keep mine / Ignore.
                </p>
              </div>
            ) : (
              <p className="text-xs text-slate-500">Loading the sync policy…</p>
            )}
          </Card>

          <Card
            title="Accounting & UK VAT"
            description="The Finances breakdown reads these assumptions to compute output VAT and realized profit (net payout − VAT − COGS). They are local only — nothing here is sent to eBay — and eBay's own fee VAT is reported separately, never mixed into your output VAT."
            actions={
              <Button
                label={action === "vat" ? "Saving…" : "Save VAT settings"}
                busy={action === "vat"}
                tone="primary"
                disabled={!vatDraft}
                onClick={() => void saveVat()}
              />
            }
          >
            {state.auth.finances_reauth_required ? (
              <p className="mb-3 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800">
                The eBay refresh token lacks the <span className="font-mono">sell.finances</span>{" "}
                scope, so the Finances sync will be refused. Re-run{" "}
                <span className="font-mono">scripts/ebay_oauth_bootstrap.py</span> and replace{" "}
                <span className="font-mono">EBAY_REFRESH_TOKEN</span>, then restart the API.
              </p>
            ) : null}
            {!state.auth.finances_signing_key_configured ? (
              <p className="mb-3 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800">
                No RFC 9421 signing key is configured, so Sell Finances calls go out unsigned —
                eBay UK/EU accounts refuse those with a 403 (it looks like a missing scope but
                is not). Run <span className="font-mono">scripts/ebay_signing_key_bootstrap.py</span>{" "}
                once, add <span className="font-mono">EBAY_SIGNING_JWE</span> and{" "}
                <span className="font-mono">EBAY_SIGNING_PRIVATE_KEY</span> to{" "}
                <span className="font-mono">backend/.env</span>, then restart the API.
              </p>
            ) : null}
            {vatDraft ? <VatCardBody draft={vatDraft} auth={state.auth} onChange={updateVat} /> : (
              <p className="text-xs text-slate-500">Loading the VAT settings…</p>
            )}
          </Card>

          <Card
            title="Vinted invoicing (local ledger)"
            description="The seller identity and the invoicing document printed on Vinted invoices. Issuing writes SQLite only — 0 Dotb calls, nothing is ever sent to Vinted. A registered seller left at 0% falls back to the UK 20% standard; a mixed-rate bundle prints MIXED with a per-rate breakdown."
            actions={
              <Button
                label={action === "vinted-invoicing" ? "Saving…" : "Save invoicing settings"}
                busy={action === "vinted-invoicing"}
                tone="primary"
                disabled={!vintedInvoicingDraft || !vintedSellerDraft}
                onClick={() => void saveVintedInvoicing()}
              />
            }
          >
            {vintedInvoicingDraft && vintedSellerDraft ? (
              <div className="grid gap-4">
                <div className="grid gap-2">
                  <div className="mb-1 flex flex-wrap gap-2">
                    <Flag
                      label={`issuing ${vintedInvoicingDraft.enabled ? "ON" : "OFF"}`}
                      on={vintedInvoicingDraft.enabled}
                    />
                    <Flag
                      label={`VAT ${
                        vintedSellerDraft.vat_registered
                          ? vintedInvoicingDraft.vat_rate_pct > 0
                            ? `${vintedInvoicingDraft.vat_rate_pct}%`
                            : "20% (fallback)"
                          : "not registered"
                      }`}
                      on={vintedSellerDraft.vat_registered}
                    />
                    <Flag
                      label={`hold unlinked ${
                        vintedInvoicingDraft.hold_unlinked_for_vat_review ? "ON" : "OFF"
                      }`}
                      on={vintedInvoicingDraft.hold_unlinked_for_vat_review}
                    />
                  </div>
                  <VintedToggle
                    label="Issue invoices (the switch)"
                    hint="Off: manual generate is refused (409) and the sync's auto-issue does nothing."
                    checked={vintedInvoicingDraft.enabled}
                    onChange={(value) => updateVintedInvoicing({ enabled: value })}
                  />
                  <VintedToggle
                    label="Auto-issue on sync"
                    hint="Issue every due invoice at the end of a sync (0 extra Dotb calls). Needs the switch above."
                    checked={vintedInvoicingDraft.auto_issue_on_sync}
                    onChange={(value) => updateVintedInvoicing({ auto_issue_on_sync: value })}
                  />
                  <VintedToggle
                    label="Hold unlinked orders for VAT review"
                    hint="An order with an unlinked item (no override, no catalog hit) — or no items at all — waits until a treatment is chosen."
                    checked={vintedInvoicingDraft.hold_unlinked_for_vat_review}
                    onChange={(value) =>
                      updateVintedInvoicing({ hold_unlinked_for_vat_review: value })
                    }
                  />
                  <label className="flex items-center justify-between gap-3 border-b border-slate-100 py-1.5">
                    <span className="text-xs text-slate-600">
                      Standard VAT rate %
                      <span className="mt-0.5 block text-[11px] text-slate-400">
                        0 = not configured: a VAT-registered seller falls back to 20%.
                      </span>
                    </span>
                    <input
                      type="number"
                      min={0}
                      max={100}
                      step={0.1}
                      value={vintedInvoicingDraft.vat_rate_pct}
                      onChange={(event) =>
                        updateVintedInvoicing({ vat_rate_pct: Number(event.target.value) || 0 })
                      }
                      className="w-24 rounded border border-slate-300 px-2 py-1 text-right text-xs tabular-nums"
                    />
                  </label>
                  <label className="flex items-center justify-between gap-3 border-b border-slate-100 py-1.5">
                    <span className="text-xs text-slate-600">
                      Issue when
                      <span className="mt-0.5 block text-[11px] text-slate-400">
                        The lifecycle threshold an order must reach before it is due.
                      </span>
                    </span>
                    <select
                      value={vintedInvoicingDraft.issue_on}
                      onChange={(event) =>
                        updateVintedInvoicing({
                          issue_on: event.target.value as VintedInvoicingSettings["issue_on"],
                        })
                      }
                      className="rounded border border-slate-300 px-2 py-1 text-xs text-slate-800"
                    >
                      <option value="CLEARED_AVAILABLE">CLEARED_AVAILABLE (hold elapsed)</option>
                      <option value="DELIVERED_HOLD">DELIVERED_HOLD (delivered)</option>
                    </select>
                  </label>
                  <div className="grid gap-2 sm:grid-cols-2">
                    <SellerField
                      label="Invoice prefix"
                      value={vintedInvoicingDraft.invoice_prefix}
                      onChange={(value) => updateVintedInvoicing({ invoice_prefix: value })}
                    />
                    <SellerField
                      label="Credit-note prefix"
                      value={vintedInvoicingDraft.credit_note_prefix}
                      onChange={(value) => updateVintedInvoicing({ credit_note_prefix: value })}
                    />
                  </div>
                  <Row
                    label="Next invoice / credit note (issuer-owned)"
                    value={`${vintedInvoicingDraft.invoice_prefix}-${String(
                      vintedInvoicingDraft.next_invoice_number,
                    ).padStart(4, "0")} / ${vintedInvoicingDraft.credit_note_prefix}-${String(
                      vintedInvoicingDraft.next_credit_note_number,
                    ).padStart(4, "0")}`}
                  />
                  <label className="grid gap-1 text-[11px] font-medium text-slate-500">
                    Zero-rated Vinted catalog ids (comma separated)
                    <input
                      type="text"
                      value={vintedCatalogText}
                      onChange={(event) => setVintedCatalogText(event.target.value)}
                      placeholder="1234, 5678"
                      className="rounded border border-slate-300 px-2 py-1 text-xs text-slate-800"
                    />
                    <span className="font-normal text-slate-400">
                      The catalog tier of the VAT resolution: order-item override → product →
                      this list → standard.
                    </span>
                  </label>
                  <label className="grid gap-1 text-[11px] font-medium text-slate-500">
                    Invoice notes (printed at the foot of the PDF)
                    <textarea
                      rows={2}
                      value={vintedInvoicingDraft.notes}
                      onChange={(event) => updateVintedInvoicing({ notes: event.target.value })}
                      className="rounded border border-slate-300 px-2 py-1 text-xs text-slate-800"
                    />
                  </label>
                </div>
                <div className="grid gap-2">
                  <p className="text-xs font-semibold text-slate-700">
                    Seller identity (printed on every invoice)
                  </p>
                  <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
                    <SellerField
                      label="Legal name"
                      value={vintedSellerDraft.legal_name}
                      onChange={(value) => updateVintedSeller({ legal_name: value })}
                    />
                    <SellerField
                      label="Trading name"
                      value={vintedSellerDraft.trading_name}
                      onChange={(value) => updateVintedSeller({ trading_name: value })}
                    />
                    <SellerField
                      label="Company number"
                      value={vintedSellerDraft.company_number}
                      onChange={(value) => updateVintedSeller({ company_number: value })}
                    />
                    <SellerField
                      label="Address line 1"
                      value={vintedSellerDraft.address_line1}
                      onChange={(value) => updateVintedSeller({ address_line1: value })}
                    />
                    <SellerField
                      label="Address line 2"
                      value={vintedSellerDraft.address_line2}
                      onChange={(value) => updateVintedSeller({ address_line2: value })}
                    />
                    <SellerField
                      label="City"
                      value={vintedSellerDraft.city}
                      onChange={(value) => updateVintedSeller({ city: value })}
                    />
                    <SellerField
                      label="Postal code"
                      value={vintedSellerDraft.postal_code}
                      onChange={(value) => updateVintedSeller({ postal_code: value })}
                    />
                    <SellerField
                      label="Country code"
                      value={vintedSellerDraft.country_code}
                      onChange={(value) => updateVintedSeller({ country_code: value })}
                    />
                    <SellerField
                      label="Email"
                      value={vintedSellerDraft.email}
                      onChange={(value) => updateVintedSeller({ email: value })}
                    />
                    <SellerField
                      label="Phone"
                      value={vintedSellerDraft.phone}
                      onChange={(value) => updateVintedSeller({ phone: value })}
                    />
                    <SellerField
                      label="VAT number"
                      value={vintedSellerDraft.vat_number}
                      onChange={(value) => updateVintedSeller({ vat_number: value })}
                    />
                    <SellerField
                      label="VAT place of registration"
                      value={vintedSellerDraft.place_of_registration}
                      onChange={(value) =>
                        updateVintedSeller({ place_of_registration: value })
                      }
                    />
                  </div>
                  <label className="flex items-center justify-between gap-3 py-1.5">
                    <span className="text-xs text-slate-600">
                      VAT registered
                      <span className="mt-0.5 block text-[11px] text-slate-400">
                        Off: every line is charged at 0% (no VAT number is printed). On: the
                        standard rate above applies to STANDARD lines.
                      </span>
                    </span>
                    <input
                      type="checkbox"
                      checked={vintedSellerDraft.vat_registered}
                      onChange={(event) =>
                        updateVintedSeller({ vat_registered: event.target.checked })
                      }
                      className="h-4 w-4 rounded border-slate-300 text-brand-600 focus:ring-brand-200"
                    />
                  </label>
                </div>
              </div>
            ) : (
              <p className="text-xs text-slate-500">Loading the Vinted invoicing settings…</p>
            )}
          </Card>

          <Card
            title="Vinted selling account (lock)"
            description="Which mirrored Dotb account a Vinted draft is created on. A sync never opts an account in — only the lock below does, and it writes SQLite only (0 Dotb calls). With nothing locked, “Prepare Dotb draft” answers 409 VINTED_SELLING_ACCOUNT_MISSING. Country, currency, photo limit and the publishing window live in the same vinted.listing document; Stage 2B publishing stays gated by VINTED_DIRECT_PUBLISH_ENABLED."
          >
            <SellingAccountLock bare />
          </Card>

          <Card
            title="Xero (direct, manual only)"
            description="Replaces LinkMyBooks: preview and stage a payout's invoice/bill locally (0 Xero calls), then push it on one click with the reconciled CSV attached. Nothing is ever sent automatically, and every push is refused while XERO_PUSH_ENABLED=false. LMB40-LMB49 is the chart-of-accounts mapping; pushes stay blocked until it is marked Verified."
            actions={
              <Button
                label={action === "xero-mapping" ? "Saving…" : "Save Xero mapping"}
                busy={action === "xero-mapping"}
                tone="primary"
                disabled={!xeroMappingDraft}
                onClick={() => void saveXeroMapping()}
              />
            }
          >
            {!xeroStatus ? (
              <p className="text-xs text-slate-500">Loading the Xero state… (0 Xero calls)</p>
            ) : (
              <div className="grid gap-4">
                <div className="flex flex-wrap items-center gap-2">
                  <Flag label="Xero configured" on={xeroStatus.configured} />
                  <Flag label="Connected" on={xeroStatus.connected} />
                  <Flag label="Mapping verified" on={xeroStatus.mapping_verified} />
                  <Flag label="Push gate (XERO_PUSH_ENABLED)" on={xeroStatus.push_enabled} />
                </div>
                <Row
                  label="Organisation"
                  value={
                    xeroStatus.connected
                      ? xeroStatus.tenant_name ?? xeroStatus.tenant_id ?? "connected"
                      : "not connected"
                  }
                />
                <Row label="Push status" value={xeroStatus.push_status} />
                <Row label="Token expires" value={formatTime(xeroStatus.token_expires_at)} />
                <Row label="Scopes" value={xeroStatus.scopes.join(" ")} />
                {xeroStatus.last_error ? (
                  <p className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
                    {xeroStatus.last_error}
                  </p>
                ) : null}
                {!xeroStatus.configured ? (
                  <p className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800">
                    Xero is dormant: add <span className="font-mono">XERO_CLIENT_ID</span> and{" "}
                    <span className="font-mono">XERO_CLIENT_SECRET</span> (plus{" "}
                    <span className="font-mono">XERO_REDIRECT_URI</span> matching the Xero app) to{" "}
                    <span className="font-mono">backend/.env</span> and restart the API. Nothing is
                    called until you connect.
                  </p>
                ) : null}
                <div className="flex flex-wrap gap-2">
                  <Button
                    label={action === "xero-connect" ? "Redirecting…" : "Connect Xero"}
                    busy={action === "xero-connect"}
                    disabled={!xeroStatus.configured}
                    onClick={() => void connectXero()}
                  />
                  <Button
                    label="Load chart of accounts (2 calls)"
                    busy={action === "xero-accounts"}
                    disabled={!xeroStatus.connected}
                    onClick={() => void loadXeroAccounts()}
                  />
                  <Button
                    label={action === "xero-unlink" ? "Unlinking…" : "Unlink"}
                    busy={action === "xero-unlink"}
                    disabled={!xeroStatus.connected}
                    onClick={() => void unlinkXero()}
                  />
                </div>
                {xeroAccounts ? (
                  <div className="grid gap-1">
                    <p className="text-[11px] text-slate-500">
                      {xeroAccounts.accounts.length} account(s) and {xeroAccounts.tax_rates.length}{" "}
                      tax rate(s) loaded in {xeroAccounts.xero_calls} calls.{" "}
                      {xeroAccounts.missing.length > 0
                        ? `Missing or inactive codes: ${xeroAccounts.missing.join(", ")}.`
                        : "Every mapped code exists and is active."}
                    </p>
                    {xeroAccounts.slots.map((check) => (
                      <p
                        key={check.slot}
                        className={`text-[11px] ${
                          check.found ? "text-emerald-700" : "text-rose-700"
                        }`}
                      >
                        {check.code} · {check.account_name ?? check.expected_name} —{" "}
                        {check.found
                          ? "found"
                          : `missing${check.account_status ? ` (${check.account_status})` : ""}`}
                      </p>
                    ))}
                  </div>
                ) : null}
                {xeroMappingDraft ? (
                  <div className="grid gap-1.5">
                    {XERO_SLOT_LABELS.map(({ slot, label }) => {
                      const account = xeroMappingDraft.accounts[slot];
                      return (
                        <div
                          key={slot}
                          className="flex flex-wrap items-center gap-2 border-b border-slate-100 py-1.5 last:border-b-0"
                        >
                          <span className="min-w-[16rem] flex-1 text-xs text-slate-600">{label}</span>
                          <input
                            type="text"
                            value={account.code}
                            onChange={(event) =>
                              updateXeroAccount(slot, { code: event.target.value })
                            }
                            aria-label={`${slot} account code`}
                            className="w-20 rounded border border-slate-300 px-2 py-1 font-mono text-xs"
                          />
                          <select
                            value={
                              XERO_TAX_TYPES.includes(account.tax_type)
                                ? account.tax_type
                                : "OUTPUT2"
                            }
                            onChange={(event) =>
                              updateXeroAccount(slot, { tax_type: event.target.value })
                            }
                            aria-label={`${slot} tax type`}
                            className="rounded border border-slate-300 px-2 py-1 text-xs"
                          >
                            {XERO_TAX_TYPES.map((taxType) => (
                              <option key={taxType} value={taxType}>
                                {taxType}
                              </option>
                            ))}
                          </select>
                        </div>
                      );
                    })}
                    <div className="flex flex-wrap items-center gap-2 py-1.5">
                      <span className="min-w-[16rem] flex-1 text-xs text-slate-600">
                        Export (GSP/eIS) tax type — the zero-rated line override on LMB40/LMB41
                      </span>
                      <select
                        value={xeroMappingDraft.export_tax_type}
                        onChange={(event) =>
                          updateXeroMapping({ export_tax_type: event.target.value })
                        }
                        className="rounded border border-slate-300 px-2 py-1 text-xs"
                      >
                        {XERO_TAX_TYPES.map((taxType) => (
                          <option key={taxType} value={taxType}>
                            {taxType}
                          </option>
                        ))}
                      </select>
                    </div>
                    <label className="flex flex-col gap-1 py-1.5">
                      <span className="text-xs text-slate-600">
                        Zero-rated order ids (export orders — one per line or comma separated)
                      </span>
                      <textarea
                        value={xeroZeroRatedText}
                        onChange={(event) => {
                          setXeroZeroRatedText(event.target.value);
                          updateXeroMapping({
                            zero_rated_orders: event.target.value
                              .split(/[\s,]+/)
                              .map((value) => value.trim())
                              .filter(Boolean),
                          });
                        }}
                        rows={2}
                        className="rounded border border-slate-300 px-2 py-1 font-mono text-xs"
                      />
                    </label>
                    <div className="grid gap-1.5 md:grid-cols-2">
                      <label className="flex flex-col gap-1 py-1.5">
                        <span className="text-xs text-slate-600">
                          COGS expense account (opt-in journal, Dr) — never LMB48/LMB49
                        </span>
                        <input
                          type="text"
                          value={xeroMappingDraft.cogs_expense_account}
                          onChange={(event) =>
                            updateXeroMapping({ cogs_expense_account: event.target.value })
                          }
                          className="rounded border border-slate-300 px-2 py-1 font-mono text-xs"
                        />
                      </label>
                      <label className="flex flex-col gap-1 py-1.5">
                        <span className="text-xs text-slate-600">
                          Inventory asset account (opt-in journal, Cr)
                        </span>
                        <input
                          type="text"
                          value={xeroMappingDraft.inventory_asset_account}
                          onChange={(event) =>
                            updateXeroMapping({ inventory_asset_account: event.target.value })
                          }
                          className="rounded border border-slate-300 px-2 py-1 font-mono text-xs"
                        />
                      </label>
                    </div>
                    <label className="flex items-center justify-between gap-3 py-1.5">
                      <span className="text-xs text-slate-600">
                        Mapping verified
                        <span className="mt-0.5 block text-[11px] text-slate-400">
                          Tick once the codes above match your Xero chart of accounts. Pushes stay
                          blocked until this is on.
                        </span>
                      </span>
                      <input
                        type="checkbox"
                        checked={xeroMappingDraft.verified}
                        onChange={(event) =>
                          updateXeroMapping({ verified: event.target.checked })
                        }
                        className="h-4 w-4 rounded border-slate-300 text-brand-600 focus:ring-brand-200"
                      />
                    </label>
                  </div>
                ) : null}
              </div>
            )}
          </Card>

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
                <Flag label="Xero" on={state.config.features.xero_configured} />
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

