import { useCallback, useEffect, useRef, useState } from "react";
import { Navigate, Route, Routes } from "react-router-dom";
import { AppShell } from "@/components/layout/AppShell";
import { api, type DashboardPayload } from "@/lib/api";
import { DecisionsPage } from "@/pages/DecisionsPage";
import { ExchangePage } from "@/pages/ExchangePage";
import { HomePage } from "@/pages/HomePage";
import { OpsPage } from "@/pages/OpsPage";
import { PaperPage } from "@/pages/PaperPage";

export const DASHBOARD_POLL_MS = 30_000;

export default function App() {
  const [dash, setDash] = useState<DashboardPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const inFlight = useRef(false);

  const refresh = useCallback(async () => {
    if (inFlight.current) return;
    inFlight.current = true;
    setLoading(true);
    try {
      const data = await api.dashboard();
      setDash(data);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      inFlight.current = false;
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  useEffect(() => {
    const tick = () => {
      if (document.visibilityState !== "visible") return;
      void refresh();
    };
    const id = window.setInterval(tick, DASHBOARD_POLL_MS);
    return () => window.clearInterval(id);
  }, [refresh]);

  return (
    <Routes>
      <Route
        element={
          <AppShell
            status={dash?.status ?? null}
            pendingCount={dash?.pending_count ?? 0}
          />
        }
      >
        <Route
          path="/"
          element={
            <HomePage
              data={dash}
              loading={loading}
              error={error}
              onRefresh={() => void refresh()}
            />
          }
        />
        <Route path="/paper" element={<PaperPage />} />
        <Route path="/decisions" element={<DecisionsPage />} />
        <Route path="/exchange" element={<ExchangePage />} />
        <Route path="/ops" element={<OpsPage onStatusChange={() => void refresh()} />} />
        <Route path="/analytics" element={<Navigate to="/" replace />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Route>
    </Routes>
  );
}
