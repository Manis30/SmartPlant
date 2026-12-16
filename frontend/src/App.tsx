import React, { Suspense, lazy } from "react";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { ThemeProvider } from "@/context/ThemeContext";
import { PlantProvider } from "@/context/PlantContext";
import { Layout } from "@/components/Layout";

const OperationsBoardPage = lazy(() => import("@/pages/OperationsBoardPage"));
const IncidentWorkspacePage = lazy(() => import("@/pages/IncidentWorkspacePage"));
const ActionQueuePage = lazy(() => import("@/pages/ActionQueuePage"));
const RecoveryCheckPage = lazy(() => import("@/pages/RecoveryCheckPage"));
const EnergyFollowupPage = lazy(() => import("@/pages/EnergyFollowupPage"));
const WorkforcePage = lazy(() => import("@/pages/WorkforcePage"));
const EhsPage = lazy(() => import("@/pages/EhsPage"));
const ShiftHandoverPage = lazy(() => import("@/pages/ShiftHandoverPage"));
const ReplayConfigPage = lazy(() => import("@/pages/ReplayConfigPage"));

function PageLoader() {
  return (
    <div className="p-6 text-xs font-medium text-muted-foreground">
      Loading SmartPlant view…
    </div>
  );
}

export default function App() {
  return (
    <ThemeProvider>
      <PlantProvider>
        <BrowserRouter>
          <Suspense fallback={<PageLoader />}>
            <Routes>
              <Route path="/" element={<Layout />}>
                <Route index element={<OperationsBoardPage />} />
                <Route path="incidents" element={<IncidentWorkspacePage />} />
                <Route path="incidents/:caseId" element={<IncidentWorkspacePage />} />
                <Route path="actions" element={<ActionQueuePage />} />
                <Route path="recovery" element={<RecoveryCheckPage />} />
                <Route path="energy" element={<EnergyFollowupPage />} />
                <Route path="workforce" element={<WorkforcePage />} />
                <Route path="ehs" element={<EhsPage />} />
                <Route path="handover" element={<ShiftHandoverPage />} />
                <Route path="replay" element={<ReplayConfigPage />} />
                <Route path="*" element={<Navigate to="/" replace />} />
              </Route>
            </Routes>
          </Suspense>
        </BrowserRouter>
      </PlantProvider>
    </ThemeProvider>
  );
}
