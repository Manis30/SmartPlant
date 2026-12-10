import React, { useEffect, useState } from "react";
import { Pause, Play, Radio, RotateCcw, StepForward } from "lucide-react";
import { usePlant } from "@/context/PlantContext";
import { api } from "@/lib/api";
import { fmtLocalTime } from "@/lib/utils";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";

export default function ReplayConfigPage() {
  const { role, plantId, board, refresh, showToast } = usePlant();
  const [scenarios, setScenarios] = useState<any[]>([]);
  const [simState, setSimState] = useState<any | null>(null);
  const [cfg, setCfg] = useState<any | null>(null);
  const [adapters, setAdapters] = useState<any | null>(null);
  const [busy, setBusy] = useState(false);

  const load = async () => {
    try {
      const [sc, st, cf, ad] = await Promise.all([
        api.scenarios(role, plantId),
        api.replayState(role, plantId),
        api.getConfig(role, plantId),
        api.adapterContracts(role, plantId),
      ]);
      setScenarios(sc);
      setSimState(st);
      setCfg(cf);
      setAdapters(ad);
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    load();
  }, [role, board, plantId]);

  const runScenario = async (key: string, autoComplete: boolean) => {
    setBusy(true);
    try {
      await api.replayStart(key, autoComplete, role, plantId);
      await load();
      await refresh();
      showToast(`Scenario '${key}' started on ${plantId}${autoComplete ? " (auto-completed)" : ""}`);
    } catch (e: any) {
      showToast(`Error: ${e.message}`);
    } finally {
      setBusy(false);
    }
  };

  const updateThreshold = async (key: string, valNum: number) => {
    try {
      await api.updateThreshold(key, valNum, null, role, plantId);
      await load();
      await refresh();
      showToast(`Updated '${key}' -> ${valNum}`);
    } catch (e: any) {
      showToast(`Permission / Error: ${e.message}`);
    }
  };

  const toggleBoundary = async (b: any) => {
    try {
      await api.updateMeterBoundary(b.id, !b.supports_idle_calc, !b.supports_mv, role, plantId);
      await load();
      showToast(`Updated meter boundary ${b.meter_code}`);
    } catch (e: any) {
      showToast(`Permission / Error: ${e.message}`);
    }
  };

  const toggleLive = async () => {
    setBusy(true);
    try {
      const res = await api.toggleLiveStream(!simState?.live_stream_active, role, plantId);
      await load();
      await refresh();
      showToast(res.live_stream_active ? "Continuous telemetry ticker started" : "Continuous telemetry ticker paused");
    } catch (e: any) {
      showToast(`Error: ${e.message}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-lg font-semibold tracking-tight">Deterministic Replay Controls & Plant Config ({plantId})</h1>
          <p className="text-xs text-muted-foreground">
            Replay deterministic disruption variations or adjust plant thresholds, ranking weights, and meter boundaries (Plant Head / System Administrator only).
          </p>
        </div>
        <div className="flex flex-wrap gap-1.5">
          <Button size="sm" variant={simState?.live_stream_active ? "success" : "outline"} disabled={busy} onClick={toggleLive}>
            <Radio className="w-3.5 h-3.5" /> {simState?.live_stream_active ? "Live Ticker On" : "Live Ticker Off"}
          </Button>
          <Button size="sm" disabled={busy} onClick={() => api.replayStep(role, plantId).then(load).then(refresh)}>
            <StepForward className="w-3.5 h-3.5" /> Step
          </Button>
          <Button
            size="sm"
            disabled={busy}
            onClick={() => (simState?.status === "paused" ? api.replayResume(role, plantId) : api.replayPause(role, plantId)).then(load)}
          >
            <Pause className="w-3.5 h-3.5" /> {simState?.status === "paused" ? "Resume" : "Pause"}
          </Button>
          <Button size="sm" variant="destructive" disabled={busy} onClick={() => api.replayReset(role, plantId).then(load).then(refresh)}>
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
                    key={`${cfg?.plant?.id}-${t.key}-${t.value_num}`}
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

      {/* Customer OT/IT Adapter Boundaries */}
      {adapters?.adapters?.length > 0 && (
        <Card>
          <CardHeader>
            <CardTitle>OT/IT Adapter Contracts & Production Integration Boundary</CardTitle>
            <Badge variant="purple">Synthetic Adapters Active</Badge>
          </CardHeader>
          <CardContent className="space-y-2 text-xs">
            <p className="text-[11px] text-muted-foreground">{adapters.customer_integration_note}</p>
            <div className="overflow-x-auto">
              <table className="w-full text-xs">
                <thead className="text-left text-[11px] text-muted-foreground border-b border-border">
                  <tr>
                    <th className="py-1.5">Domain</th>
                    <th>Contract Protocol</th>
                    <th>Safety Mode</th>
                    <th>Active Adapter</th>
                    <th>Required Customer Integration</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border/50">
                  {adapters.adapters.map((ad: any) => (
                    <tr key={ad.domain}>
                      <td className="py-1.5 font-medium uppercase">{ad.domain}</td>
                      <td className="font-mono text-[11px]">{ad.contract_protocol}</td>
                      <td><Badge variant="info">{ad.mode}</Badge></td>
                      <td className="font-mono text-[11px] text-emerald-300">{ad.synthetic_implementation}</td>
                      <td className="text-[11px] text-muted-foreground">{ad.customer_requirements}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </CardContent>
        </Card>
      )}
    </div>
  );
}
