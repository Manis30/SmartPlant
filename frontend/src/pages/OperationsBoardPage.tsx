import React, { useState } from "react";
import { useNavigate } from "react-router-dom";
import { AlertTriangle, ArrowRight, CheckCircle2, Radio, ShieldAlert } from "lucide-react";
import { usePlant } from "@/context/PlantContext";
import { api } from "@/lib/api";
import { fmtLocalTime } from "@/lib/utils";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge, severityVariant, statusVariant } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";

export default function OperationsBoardPage() {
  const { board, loading, error, role, plantId, currencySymbol, refresh, showToast } = usePlant();
  const navigate = useNavigate();
  const [injecting, setInjecting] = useState(false);

  if (loading && !board) {
    return <div className="text-xs text-muted-foreground p-6">Loading synthetic operations board…</div>;
  }
  if (error) {
    return (
      <div className="text-xs text-rose-400 p-4 border border-rose-800 rounded flex items-center justify-between">
        <span>{error}</span>
        <Button size="sm" variant="outline" onClick={() => refresh()}>Retry</Button>
      </div>
    );
  }

  const kpis = board?.kpis || {};
  const vs = board?.value_summary || {};
  const lines = board?.lines || [];
  const zones = board?.zones || [];
  const cases = board?.cases || [];
  const signals = board?.signals || [];
  const qualityEvents = board?.quality_events || [];
  const orders = board?.orders || [];
  const compSensor = plantId === "PL-02" ? "S-P2-AC-01-press" : "S-AC-01-press";

  const injectCompressorFault = async (qualityFlag: "good" | "stale" = "good") => {
    setInjecting(true);
    try {
      const res = await api.injectUtility(
        {
          sensor_id: compSensor,
          values: qualityFlag === "stale" ? [7.1] : [4.65, 4.6, 4.55],
          quality_flag: qualityFlag,
          age_offset_s: qualityFlag === "stale" ? 45 : 0,
        },
        role,
        plantId
      );
      await refresh();
      showToast(`Utility event processed: ${res.status}${res.case_code ? ` (${res.case_code})` : ""}`);
    } catch (e: any) {
      showToast(`Injection failed: ${e.message}`);
    } finally {
      setInjecting(false);
    }
  };

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-lg font-semibold tracking-tight">Operations Board · {board?.plant?.short_name || plantId}</h1>
          <p className="text-xs text-muted-foreground">
            Event-driven synthetic plant view ({board?.plant?.manufacturing_type}) · Simulated plant time:{" "}
            <span className="font-mono text-foreground">{fmtLocalTime(board?.simulation?.sim_time_local)} ({board?.plant?.timezone})</span>{" "}
            (UTC stored in PostgreSQL)
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button size="sm" variant="destructive" disabled={injecting} onClick={() => injectCompressorFault("good")}>
            <AlertTriangle className="w-3.5 h-3.5" /> Inject Compressor Drop (4.55 bar)
          </Button>
          <Button size="sm" variant="warning" disabled={injecting} onClick={() => injectCompressorFault("stale")}>
            <Radio className="w-3.5 h-3.5" /> Inject Stale Reading
          </Button>
        </div>
      </div>

      {/* KPI Strip */}
      <div className="grid grid-cols-2 md:grid-cols-4 xl:grid-cols-6 gap-3">
        <Card>
          <CardHeader><CardTitle>Open Cases</CardTitle></CardHeader>
          <CardContent>
            <div className="text-2xl font-bold">{kpis.open_cases ?? 0}</div>
            <div className="text-[11px] text-muted-foreground">{kpis.active_alarms ?? 0} active alarm(s)</div>
          </CardContent>
        </Card>
        <Card>
          <CardHeader><CardTitle>Line Exposure</CardTitle></CardHeader>
          <CardContent>
            <div className="text-2xl font-bold text-rose-400">{kpis.stopped_lines ?? 0} / {lines.length}</div>
            <div className="text-[11px] text-muted-foreground">{kpis.output_loss_uph ?? 0} units/h at risk</div>
          </CardContent>
        </Card>
        <Card>
          <CardHeader><CardTitle>Signal Quality</CardTitle></CardHeader>
          <CardContent>
            <div className={`text-2xl font-bold ${(kpis.stale_or_bad_signals ?? 0) > 0 ? "text-amber-400" : "text-emerald-400"}`}>
              {(kpis.stale_or_bad_signals ?? 0) > 0 ? `${kpis.stale_or_bad_signals} Alert` : "100% Good"}
            </div>
            <div className="text-[11px] text-muted-foreground">Stale data blocks claims</div>
          </CardContent>
        </Card>
        <Card>
          <CardHeader><CardTitle>Dedupe Guard</CardTitle></CardHeader>
          <CardContent>
            <div className="text-2xl font-bold">{kpis.duplicates_suppressed ?? 0}</div>
            <div className="text-[11px] text-muted-foreground">Replayed events suppressed</div>
          </CardContent>
        </Card>
        <Card>
          <CardHeader><CardTitle>Verified Savings</CardTitle></CardHeader>
          <CardContent>
            <div className="text-2xl font-bold text-emerald-400">{kpis.verified_savings_kwh ?? 0} kWh</div>
            <div className="text-[11px] text-muted-foreground">{currencySymbol}{(kpis.verified_savings_inr ?? 0).toLocaleString()} M&V verified</div>
          </CardContent>
        </Card>
        <Card>
          <CardHeader><CardTitle>Pending Est. Energy</CardTitle></CardHeader>
          <CardContent>
            <div className="text-2xl font-bold text-amber-300">{kpis.pending_estimated_kwh ?? 0} kWh</div>
            <div className="text-[11px] text-muted-foreground">Not counted until M&V passes</div>
          </CardContent>
        </Card>
      </div>

      {/* Plant-Level Operational Value Summary */}
      <Card className="border-sky-800/40 bg-sky-950/10">
        <CardHeader>
          <CardTitle>Plant-Level Operational Value Summary (Synthetic / Estimated Basis)</CardTitle>
          <Badge variant="info">Est. vs Verified Tracked Separately</Badge>
        </CardHeader>
        <CardContent>
          <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-7 gap-3 text-xs">
            <div className="p-2 rounded bg-secondary/40 border border-border">
              <div className="text-[11px] text-muted-foreground">Open Risk Exposure</div>
              <div className="font-bold text-sm text-rose-300">{currencySymbol}{(vs.open_risk_exposure ?? 0).toLocaleString()}</div>
            </div>
            <div className="p-2 rounded bg-secondary/40 border border-border">
              <div className="text-[11px] text-muted-foreground">Avg MTTA</div>
              <div className="font-bold text-sm">{vs.mtta_seconds != null ? `${(vs.mtta_seconds / 60).toFixed(1)} min` : "—"}</div>
            </div>
            <div className="p-2 rounded bg-secondary/40 border border-border">
              <div className="text-[11px] text-muted-foreground">Avg MTTR</div>
              <div className="font-bold text-sm">{vs.mttr_seconds != null ? `${(vs.mttr_seconds / 60).toFixed(1)} min` : "—"}</div>
            </div>
            <div className="p-2 rounded bg-secondary/40 border border-border">
              <div className="text-[11px] text-muted-foreground">Cumul. Downtime</div>
              <div className="font-bold text-sm">{vs.cumulative_est_downtime_min ?? 0} min</div>
            </div>
            <div className="p-2 rounded bg-secondary/40 border border-border">
              <div className="text-[11px] text-muted-foreground">SEC / Cost/Unit</div>
              <div className="font-bold text-sm">
                {vs.factory_sec_kwh_per_unit ?? "—"} kWh/u
                {vs.energy_cost_per_unit != null ? ` (${currencySymbol}${vs.energy_cost_per_unit})` : ""}
              </div>
            </div>
            <div className="p-2 rounded bg-secondary/40 border border-border">
              <div className="text-[11px] text-muted-foreground">Action Completion</div>
              <div className="font-bold text-sm">{vs.action_completion_pct ?? 0}%</div>
            </div>
            <div className="p-2 rounded bg-secondary/40 border border-border">
              <div className="text-[11px] text-muted-foreground">Verification Pass</div>
              <div className="font-bold text-sm text-emerald-300">{vs.verification_pass_pct ?? 0}%</div>
            </div>
          </div>
        </CardContent>
      </Card>

      {/* Data Quality Banner if stale/missing present */}
      {qualityEvents.length > 0 && (
        <Card className="border-amber-600/60 bg-amber-950/20">
          <CardContent className="pt-3.5 flex items-start gap-3">
            <ShieldAlert className="w-5 h-5 text-amber-400 shrink-0 mt-0.5" />
            <div className="text-xs space-y-1">
              <div className="font-semibold text-amber-200">
                Data Quality Warning — Stale or Missing Readings Detected ({qualityEvents.length})
              </div>
              <div className="text-amber-200/80">
                {qualityEvents[0].details} Stale readings are visible and cannot support recovery or energy savings claims.
              </div>
            </div>
          </CardContent>
        </Card>
      )}

      {/* Prioritized Incidents & Line States */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <Card className="lg:col-span-2">
          <CardHeader>
            <CardTitle>Ranked Incident Cases (Unified Workflow)</CardTitle>
            <Button size="sm" variant="outline" onClick={() => navigate("/incidents")}>
              Workspace <ArrowRight className="w-3 h-3" />
            </Button>
          </CardHeader>
          <CardContent>
            {cases.length === 0 ? (
              <div className="text-xs text-muted-foreground py-8 text-center border border-dashed border-border rounded-md">
                <CheckCircle2 className="w-6 h-6 text-emerald-400 mx-auto mb-1.5" />
                No active incidents. Use <span className="font-semibold text-foreground">Run AC-01</span> or{" "}
                <span className="font-semibold text-foreground">Inject AC-01 Pressure Drop</span> to start the end-to-end scenario.
              </div>
            ) : (
              <div className="space-y-2.5">
                {cases.map((c: any) => (
                  <div
                    key={c.id}
                    onClick={() => navigate(`/incidents/${c.id}`)}
                    className="p-3 rounded-lg border border-border bg-secondary/40 hover:bg-secondary/80 cursor-pointer transition-colors"
                  >
                    <div className="flex flex-wrap items-center gap-2 mb-1">
                      <span className="font-mono text-xs font-bold text-primary">{c.case_code}</span>
                      <Badge variant={severityVariant(c.severity)}>{c.severity}</Badge>
                      <Badge variant={statusVariant(c.status)}>{c.status}</Badge>
                      <Badge variant="purple">
                        {c.priority_rank_label} ({c.priority_score})
                      </Badge>
                      {c.escalated && <Badge variant="bad">Escalated L{c.approval_level}</Badge>}
                      <span className="ml-auto text-[11px] text-muted-foreground">
                        Owner: <span className="text-foreground font-medium">{c.owner_name} ({c.owner_role})</span> · Ack: {c.ack_status}
                      </span>
                    </div>
                    <div className="text-sm font-medium">{c.title}</div>
                    <div className="text-xs text-muted-foreground mt-1 flex flex-wrap gap-3">
                      <span>Domains: {(c.domains_involved || []).join(", ")}</span>
                      <span>Lines: {(c.affected_lines || []).join(", ") || "—"}</span>
                      <span>Output loss: {c.business_impact?.output_loss_uph ?? 0} u/h</span>
                      <span>Exposure: {c.currency_symbol || currencySymbol}{(c.business_impact?.estimated_total_exposure_inr ?? 0).toLocaleString()}</span>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader><CardTitle>Production Lines & Order Urgency</CardTitle></CardHeader>
          <CardContent className="space-y-2.5">
            {lines.map((l: any) => {
              const ord = orders.find((o: any) => o.line_id === l.id);
              return (
                <div key={l.id} className="p-2.5 rounded-md border border-border bg-secondary/30">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-xs font-semibold">{l.name}</span>
                    <Badge variant={statusVariant(l.status)}>{l.status}</Badge>
                  </div>
                  <div className="text-[11px] text-muted-foreground mt-1 flex justify-between">
                    <span>Output: {l.units_per_hour_actual}/{l.rated_uph} u/h</span>
                    <span>Load: {l.current_kw} kW</span>
                  </div>
                  {ord && (
                    <div className="text-[11px] mt-1 flex items-center justify-between text-sky-300">
                      <span>{ord.order_code} ({ord.urgency_tier})</span>
                      <span>{currencySymbol}{ord.revenue_per_hour_inr.toLocaleString()}/h</span>
                    </div>
                  )}
                  {l.status_reason && (
                    <div className="text-[11px] text-rose-300 mt-1">{l.status_reason}</div>
                  )}
                </div>
              );
            })}
          </CardContent>
        </Card>
      </div>

      {/* 2D Plant Zone Grid & Key Telemetry */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <Card>
          <CardHeader><CardTitle>2D Synthetic Plant Zone Map</CardTitle></CardHeader>
          <CardContent>
            <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
              {zones.map((z: any) => {
                const line = lines.find((l: any) => l.zone_id === z.id);
                const badAsset = (board?.assets || []).find((a: any) => a.zone_id === z.id && a.state !== "normal");
                const tone =
                  line?.status === "stopped" || badAsset?.state === "critical"
                    ? "border-rose-600/80 bg-rose-950/30"
                    : line?.status === "degraded" || badAsset?.state === "warning"
                    ? "border-amber-600/80 bg-amber-950/30"
                    : badAsset?.state === "action"
                    ? "border-sky-500/80 bg-sky-950/30"
                    : "border-border bg-secondary/30";
                return (
                  <div key={z.id} className={`p-2 rounded border ${tone}`}>
                    <div className="flex items-center justify-between text-[11px]">
                      <span className="font-mono font-bold">{z.id}</span>
                      <span className="text-muted-foreground uppercase text-[10px]">{z.kind}</span>
                    </div>
                    <div className="text-[11px] font-medium mt-0.5 line-clamp-2">{z.name}</div>
                    {badAsset && <div className="text-[10px] text-rose-300 mt-1">{badAsset.id}: {badAsset.state}</div>}
                    {line && <div className="text-[10px] text-muted-foreground mt-0.5">{line.status}</div>}
                  </div>
                );
              })}
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader><CardTitle>Live Synthetic Signals & Freshness</CardTitle></CardHeader>
          <CardContent>
            <div className="max-h-64 overflow-auto">
              <table className="w-full text-xs">
                <thead className="text-left text-[11px] text-muted-foreground border-b border-border">
                  <tr>
                    <th className="py-1.5">Sensor</th>
                    <th>Asset</th>
                    <th>Value</th>
                    <th>Rule</th>
                    <th>Quality</th>
                    <th>Plant Time</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border/50">
                  {signals.slice(0, 12).map((s: any) => (
                    <tr key={s.sensor_id}>
                      <td className="py-1.5 font-mono text-[11px]">{s.sensor_id}</td>
                      <td>{s.asset_id}</td>
                      <td className="font-semibold">
                        {s.value != null ? `${s.value} ${s.unit}` : "MISSING"}
                      </td>
                      <td>{s.rule_code || "—"}</td>
                      <td><Badge variant={statusVariant(s.quality_flag)}>{s.quality_flag}</Badge></td>
                      <td className="font-mono text-[11px] text-muted-foreground">{fmtLocalTime(s.ts_local)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </CardContent>
        </Card>
      </div>
    </div>
  );
}
