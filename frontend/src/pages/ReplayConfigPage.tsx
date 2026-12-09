import React, { useEffect, useState } from "react";
import { Pause, Play, RotateCcw, StepForward } from "lucide-react";
import { usePlant } from "@/context/PlantContext";
import { api } from "@/lib/api";
import { fmtLocalTime } from "@/lib/utils";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";

export default function ReplayConfigPage() {
  const { role, board, refresh, showToast } = usePlant();
  const [scenarios, setScenarios] = useState<any[]>([]);
  const [simState, setSimState] = useState<any | null>(null);
  const [cfg, setCfg] = useState<any | null>(null);
  const [busy, setBusy] = useState(false);

  const load = async () => {
    try {
      const [sc, st, cf] = await Promise.all([
        api.scenarios(role),
        api.replayState(role),
        api.getConfig(role),
      ]);
      setScenarios(sc);
      setSimState(st);
      setCfg(cf);
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    load();
  }, [role, board]);

  const runScenario = async (key: string, autoComplete: boolean) => {
    setBusy(true);
    try {
      await api.replayStart(key, autoComplete, role);
      await load();
      await refresh();
      showToast(`Scenario '${key}' started${autoComplete ? " (auto-completed)" : ""}`);
    } catch (e: any) {
      showToast(`Error: ${e.message}`);
    } finally {
      setBusy(false);
    }
  };

  const updateThreshold = async (key: string, valNum: number) => {
    try {
      await api.updateThreshold(key, valNum, null, role);
      await load();
      await refresh();
      showToast(`Updated '${key}' -> ${valNum}`);
    } catch (e: any) {
      showToast(`Permission / Error: ${e.message}`);
    }
  };

  const toggleBoundary = async (b: any) => {
    try {
      await api.updateMeterBoundary(b.id, !b.supports_idle_calc, !b.supports_mv, role);
      await load();
      showToast(`Updated meter boundary ${b.meter_code}`);
    } catch (e: any) {
      showToast(`Permission / Error: ${e.message}`);
    }
  };

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-lg font-semibold tracking-tight">Deterministic Replay Controls & Plant Config</h1>
          <p className="text-xs text-muted-foreground">
            Replay deterministic disruption variations or adjust plant thresholds, ranking weights, and meter boundaries (Plant Head / System Administrator only).
          </p>
        </div>
        <div className="flex flex-wrap gap-1.5">
          <Button size="sm" disabled={busy} onClick={() => api.replayStep(role).then(load).then(refresh)}>
            <StepForward className="w-3.5 h-3.5" /> Step
          </Button>
          <Button
            size="sm"
            disabled={busy}
            onClick={() => (simState?.status === "paused" ? api.replayResume(role) : api.replayPause(role)).then(load)}
          >
            <Pause className="w-3.5 h-3.5" /> {simState?.status === "paused" ? "Resume" : "Pause"}
          </Button>
          <Button size="sm" variant="destructive" disabled={busy} onClick={() => api.replayReset(role).then(load).then(refresh)}>
            <RotateCcw className="w-3.5 h-3.5" /> Reset
          </Button>
        </div>
      </div>

      {/* Scenarios Grid */}
      <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-3">
        {scenarios.map((s) => (
          <Card key={s.key} className={simState?.scenario_key === s.key ? "border-primary" : ""}>
            <CardHeader>
              <CardTitle className="normal-case text-foreground text-xs">{s.name}</CardTitle>
              {simState?.scenario_key === s.key && <Badge variant="purple">{simState.status}</Badge>}
            </CardHeader>
            <CardContent className="space-y-2.5 text-xs">
              <p className="text-[11px] text-muted-foreground">{s.description}</p>
              <div className="flex gap-1.5">
                <Button size="sm" variant="default" disabled={busy} onClick={() => runScenario(s.key, false)}>
                  <Play className="w-3 h-3" /> Start Step-by-Step
                </Button>
                <Button size="sm" variant="outline" disabled={busy} onClick={() => runScenario(s.key, true)}>
                  Run Full
                </Button>
              </div>
            </CardContent>
          </Card>
        ))}
      </div>

      {/* Replay Log & Configurable Plant Rules */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <Card>
          <CardHeader><CardTitle>Replay Execution Log</CardTitle></CardHeader>
          <CardContent className="max-h-72 overflow-auto space-y-1.5 text-xs">
            {(simState?.log_entries || []).slice().reverse().map((l: any, idx: number) => (
              <div key={idx} className="p-2 rounded bg-secondary/35 border border-border flex gap-2">
                <span className="font-mono text-[11px] text-muted-foreground shrink-0">{fmtLocalTime(l.ts_utc)}</span>
                <span>{l.message}</span>
              </div>
            ))}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Configurable Plant Thresholds & Meter Boundaries (v{cfg?.plant?.config_version ?? 1})</CardTitle>
          </CardHeader>
          <CardContent className="space-y-3 max-h-72 overflow-auto text-xs">
            <div className="space-y-1.5">
              {(cfg?.thresholds || []).filter((t: any) => t.value_num != null).slice(0, 10).map((t: any) => (
                <div key={t.key} className="flex items-center justify-between gap-2 border-b border-border/40 pb-1">
                  <span className="text-[11px]">{t.description} ({t.unit})</span>
                  <input
                    type="number"
                    defaultValue={t.value_num}
                    step="0.1"
                    onBlur={(e) => {
                      const v = parseFloat(e.target.value);
                      if (!Number.isNaN(v) && v !== t.value_num) updateThreshold(t.key, v);
                    }}
                    className="w-24 bg-background border border-border rounded px-2 py-0.5 text-right font-mono"
                  />
                </div>
              ))}
            </div>
            <div className="pt-2 border-t border-border space-y-1.5">
              <div className="font-semibold text-[11px] text-muted-foreground uppercase">Meter Boundaries (Idle & M&V Eligibility)</div>
              {(cfg?.meter_boundaries || []).map((b: any) => (
                <div key={b.id} className="flex items-center justify-between text-[11px]">
                  <span>{b.meter_code} ({b.line_id || b.asset_id})</span>
                  <Button size="sm" variant={b.supports_mv ? "success" : "destructive"} onClick={() => toggleBoundary(b)}>
                    {b.supports_mv ? "Supported" : "Unsupported"}
                  </Button>
                </div>
              ))}
            </div>
          </CardContent>
        </Card>
      </div>
    </div>
  );
}
