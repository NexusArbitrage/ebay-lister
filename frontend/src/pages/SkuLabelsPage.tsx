import { EmptyState } from "../components/EmptyState";
import { PageHeader } from "../components/PageHeader";

export function SkuLabelsPage() {
  return (
    <>
      <PageHeader
        title="SKU Labels"
        subtitle="Generate a batch of SKU codes, print the QR label sheet, and stick one label on the first photo of each item before you shoot the rest."
        badge="Step 2"
      />
      <EmptyState
        title="No label batches yet"
        description="Label generation (QR encode + PDF sheet) arrives in Step 2. Until then the SKU counter lives in the database, seeded at SKU-0001."
        points={[
          "Create a batch of N codes from the seeded SKU sequence",
          "Preview the codes, then download a print-ready PDF sheet",
          "Label-first shooting rule keeps photo runs deterministically grouped",
        ]}
      />
    </>
  );
}
