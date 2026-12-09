import React, { createContext, useCallback, useContext, useEffect, useState } from "react";
import { api, DemoRole } from "@/lib/api";

interface PlantContextValue {
  role: DemoRole;
  setRole: (role: DemoRole) => void;
  board: any | null;
  loading: boolean;
  sseConnected: boolean;
  error: string | null;
  refresh: () => Promise<void>;
  toast: string | null;
  showToast: (msg: string) => void;
}

const PlantContext = createContext<PlantContextValue | undefined>(undefined);

export function PlantProvider({ children }: { children: React.ReactNode }) {
  const [role, setRole] = useState<DemoRole>("Shift Lead");
  const [board, setBoard] = useState<any | null>(null);
  const [loading, setLoading] = useState(true);
  const [sseConnected, setSseConnected] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [toast, setToast] = useState<string | null>(null);

  const showToast = useCallback((msg: string) => {
    setToast(msg);
    setTimeout(() => setToast((cur) => (cur === msg ? null : cur)), 4500);
  }, []);

  const refresh = useCallback(async () => {
    try {
      const data = await api.operationsBoard(role);
      setBoard(data);
      setError(null);
    } catch (e: any) {
      setError(e?.message || "Failed to load operations board");
    } finally {
      setLoading(false);
    }
  }, [role]);

  useEffect(() => {
    refresh();
  }, [refresh]);

  useEffect(() => {
    const es = new EventSource("/api/v1/live/stream");
    const onUpdate = () => {
      refresh();
    };
    es.addEventListener("connected", () => setSseConnected(true));
    [
      "case_opened",
      "case_updated",
      "case_acknowledged",
      "approval_decided",
      "action_updated",
      "case_closed",
      "partial_recovery",
      "verification_failed",
      "sla_escalated",
      "dedupe_suppressed",
      "data_quality_alert",
      "mv_evaluated",
      "ehs_incident_opened",
      "ehs_cleared",
      "handover_generated",
      "replay_updated",
      "replay_stepped",
      "replay_reset",
    ].forEach((ev) => es.addEventListener(ev, onUpdate));
    es.onerror = () => setSseConnected(false);
    return () => {
      es.close();
      setSseConnected(false);
    };
  }, [refresh]);

  return (
    <PlantContext.Provider
      value={{ role, setRole, board, loading, sseConnected, error, refresh, toast, showToast }}
    >
      {children}
    </PlantContext.Provider>
  );
}

export function usePlant() {
  const ctx = useContext(PlantContext);
  if (!ctx) throw new Error("usePlant must be used inside PlantProvider");
  return ctx;
}
