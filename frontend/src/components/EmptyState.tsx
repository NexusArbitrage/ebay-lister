interface EmptyStateProps {
  title: string;
  description: string;
  /** What this screen will do once its build step lands. */
  points?: string[];
}

export function EmptyState({ title, description, points = [] }: EmptyStateProps) {
  return (
    <div className="rounded-xl border border-dashed border-slate-300 bg-white px-6 py-10 text-center">
      <div className="mx-auto mb-4 grid h-10 w-10 place-items-center rounded-full bg-slate-100 text-slate-400">
        <svg
          aria-hidden="true"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth={1.6}
          className="h-5 w-5"
        >
          <path strokeLinecap="round" strokeLinejoin="round" d="M12 6v12m6-6H6" />
        </svg>
      </div>
      <h3 className="text-sm font-semibold text-slate-800">{title}</h3>
      <p className="mx-auto mt-1 max-w-md text-sm text-slate-500">{description}</p>
      {points.length > 0 ? (
        <ul className="mx-auto mt-4 grid max-w-md gap-1 text-left text-sm text-slate-500">
          {points.map((point) => (
            <li key={point} className="flex items-start gap-2">
              <span aria-hidden="true" className="mt-2 h-1 w-1 shrink-0 rounded-full bg-slate-400" />
              <span>{point}</span>
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}
