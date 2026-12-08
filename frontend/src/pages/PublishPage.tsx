import { EmptyState } from "../components/EmptyState";
import { PageHeader } from "../components/PageHeader";

export function PublishPage() {
  return (
    <>
      <PageHeader
        title="Publish"
        subtitle="Push approved products to eBay in chunked bulk calls, with a dry-run preview and per-item error reporting."
        badge="Steps 5-6"
      />
      <EmptyState
        title="Nothing is ready to publish"
        description="Storage upload, eBay inventory and offer creation land in Steps 5-6. Approved products will appear here with an estimated call count before you run anything."
        points={[
          "Dry-run first: see exactly which calls would be made",
          "Chunked inventory + offer batches within the eBay rate budget",
          "Per-item results, retry of failures, and a published table",
        ]}
      />
    </>
  );
}
