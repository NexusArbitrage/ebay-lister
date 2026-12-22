import { NavLink } from "react-router-dom";

interface NavItem {
  to: string;
  label: string;
  hint: string;
}

const NAV_ITEMS: NavItem[] = [
  { to: "/review", label: "Review Queue", hint: "Approve AI copy" },
  { to: "/labels", label: "SKU Labels", hint: "Print QR sheets" },
  { to: "/ingest", label: "Ingestion", hint: "Inbox & orphans" },
  { to: "/publish", label: "Publish", hint: "Push to eBay" },
  { to: "/inventory", label: "Inventory", hint: "Live listings" },
  { to: "/dispatch", label: "Dispatch", hint: "Pick list" },
  { to: "/finances", label: "Finances", hint: "Payouts & fees" },
  { to: "/vinted", label: "Vinted", hint: "Orders & payouts" },
  { to: "/settings", label: "Settings", hint: "Defaults & keys" },
];

export function SideNav() {
  return (
    <nav
      aria-label="Primary"
      className="shrink-0 border-b border-slate-200 bg-white lg:w-60 lg:border-b-0 lg:border-r"
    >
      <ul className="flex gap-1 overflow-x-auto p-2 lg:flex-col lg:gap-1 lg:p-3">
        {NAV_ITEMS.map((item) => (
          <li key={item.to} className="shrink-0">
            <NavLink
              to={item.to}
              className={({ isActive }) =>
                [
                  "block rounded-lg px-3 py-2 text-sm transition-colors",
                  isActive
                    ? "bg-brand-50 text-brand-700 ring-1 ring-inset ring-brand-100"
                    : "text-slate-600 hover:bg-slate-50 hover:text-slate-900",
                ].join(" ")
              }
            >
              <span className="block font-medium">{item.label}</span>
              <span className="hidden text-xs text-slate-400 lg:block">{item.hint}</span>
            </NavLink>
          </li>
        ))}
      </ul>
    </nav>
  );
}
