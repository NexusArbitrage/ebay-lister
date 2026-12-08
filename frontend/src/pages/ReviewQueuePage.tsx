import { EmptyState } from "../components/EmptyState";
import { PageHeader } from "../components/PageHeader";

export function ReviewQueuePage() {
  return (
    <>
      <PageHeader
        title="Review Queue"
        subtitle="Approve or edit the AI-drafted title, description, item specifics and price for each labelled product."
        badge="Step 4"
      />
      <EmptyState
        title="No products to review yet"
        description="This queue fills up after the ingestion watcher (Step 3) groups your photos by SKU label and the vision model (Step 4) drafts the listings."
        points={[
          "Photo carousel with the label photo first, plus drag-free reordering",
          "Editable title, description, item specifics and price (defaults to USED_GOOD)",
          "Keyboard workflow: j / k to move, a to approve",
        ]}
      />
    </>
  );
}
