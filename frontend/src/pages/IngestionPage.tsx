import { EmptyState } from "../components/EmptyState";
import { PageHeader } from "../components/PageHeader";

export function IngestionPage() {
  return (
    <>
      <PageHeader
        title="Ingestion"
        subtitle="Track the watched inbox, trigger a manual scan, and assign orphaned photos that arrived before their SKU label."
        badge="Step 3"
      />
      <EmptyState
        title="Watcher is not running yet"
        description="The inbox watcher starts in Step 3. Right now the backend only creates data/inbox, data/processed and the derived caches on boot."
        points={[
          "Watcher status plus manual rescan of data/inbox",
          "Run history with per-run counts and errors",
          "Orphan tray: photos captured before the first label, ready to assign",
        ]}
      />
    </>
  );
}
