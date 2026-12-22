import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";

import { Layout } from "./components/Layout";
import { DispatchPage } from "./pages/DispatchPage";
import { FinancesPage } from "./pages/FinancesPage";
import { IngestionPage } from "./pages/IngestionPage";
import { InventoryPage } from "./pages/InventoryPage";
import { PublishPage } from "./pages/PublishPage";
import { ReviewQueuePage } from "./pages/ReviewQueuePage";
import { SettingsPage } from "./pages/SettingsPage";
import { SkuLabelsPage } from "./pages/SkuLabelsPage";
import { VintedOrdersPage } from "./pages/VintedOrdersPage";

export function App() {
  return (
    <BrowserRouter>
      <Routes>
        <Route path="/" element={<Layout />}>
          <Route index element={<Navigate to="/review" replace />} />
          <Route path="review" element={<ReviewQueuePage />} />
          <Route path="labels" element={<SkuLabelsPage />} />
          <Route path="ingest" element={<IngestionPage />} />
          <Route path="publish" element={<PublishPage />} />
          <Route path="inventory" element={<InventoryPage />} />
          <Route path="dispatch" element={<DispatchPage />} />
          <Route path="finances" element={<FinancesPage />} />
          <Route path="vinted" element={<VintedOrdersPage />} />
          <Route path="settings" element={<SettingsPage />} />
          <Route path="*" element={<Navigate to="/review" replace />} />
        </Route>
      </Routes>
    </BrowserRouter>
  );
}
