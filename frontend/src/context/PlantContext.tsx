import React, { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { api, DemoRole } from "@/lib/api";

interface PlantContextValue {
  role: DemoRole;
  setRole: (role: DemoRole) => void;
  plantId: string;
  setPlantId: (plantId: string) => void;
  plants: any[];
  currencySymbol: string;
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
  const [role, setRole] = useState<DemoRole>("Production Line Supervisor");
  const [plantId, setPlantId] = useState<string>("PL-01");
  const [plants, setPlants] = useState<any[]>([]);
  const [board, setBoard] = useState<any | null>(null);
  const [loading, setLoading] = useState(true);
  const [sseConnected, setSseConnected] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [toast, setToast] = useState<string | null>(null);
  const debounceTimer = useRef<number | null>(null);
  const inflightAbort = useRef<AbortController | null>(null);

  const showToast = useCallback((msg: string) => {
    setToast(msg);
    setTimeout(() => setToast((cur) => (cur === msg ? null : cur)), 4500);
  }, []);

  useEffect(() => {
    api.listPlants().then(setPlants).catch(() => {});
  }, []);

  const refresh = useCallback(async () => {
    inflightAbort.current?.abort();
    const controller = new AbortController();
    inflightAbort.current = controller;
    try {
      const data = await api.operationsBoard(role, plantId, controller.signal);
      if (!controller.signal.aborted) {
        setBoard(data);
        setError(null);
      }
    } catch (e: any) {
      if (e?.name === "AbortError") return;
      setError(e?.message || "Failed to load operations board");
    } finally {
      if (!controller.signal.aborted) {
        setLoading(false);
      }
    }
  }, [role, plantId]);

  useEffect(() => {
    setLoading(true);
    refresh();
    return () => {
      inflightAbort.current?.abort();
    };
  }, [refresh]);

  useEffect(() => {
    let wasDisconnected = false;
    const es = new EventSource(`/api/v1/live/stream?plant_id=${encodeURIComponent(plantId)}`);
    const onUpdate = () => {
      if (debounceTimer.current) window.clearTimeout(debounceTimer.current);
      debounceTimer.current = window.setTimeout(() => {
        refresh();
      }, 300);
    };
    es.addEventListener("connected", () => {
      setSseConnected(true);
      if (wasDisconnected) {
        wasDisconnected = false;
        refresh();
      }
    });
    es.addEventListener("resync_required", () => {
      refresh();
    });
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
      "live_stream_toggled",
      "telemetry_tick",
    ].forEach((ev) => es.addEventListener(ev, onUpdate));
    es.onerror = () => {
      wasDisconnected = true;
      setSseConnected(false);
    };
    return () => {
      if (debounceTimer.current) window.clearTimeout(debounceTimer.current);
      es.close();
      setSseConnected(false);
    };
  }, [refresh, plantId]);

  const currencySymbol = board?.plant?.currency_symbol || (plantId === "PL-02" ? "$" : "₹");

  return (
    <PlantContext.Provider
      value={{
        role,
        setRole,
        plantId,
        setPlantId,
        plants,
        currencySymbol,
        board,
        loading,
        sseConnected,
        error,
        refresh,
        toast,
        showToast,
      }}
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
