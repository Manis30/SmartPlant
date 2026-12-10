import React, { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Zap } from "lucide-react";
import { usePlant } from "@/context/PlantContext";
import { api } from "@/lib/api";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge, statusVariant } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";

export default function EnergyFollowupPage() {
  const { role, plantId, currencySymbol, board, refresh, showToast } = usePlant();
  const navigate = useNavigate();
  const [data, setData] = useState<any | null>(null);
  const [busy, setBusy] = useState(false);
  const sym = data?.currency_symbol || currencySymbol;
  const defaultLine = board?.lines?.[2]?.id || board?.lines?.[0]?.id || (plantId === "PL-02" ? "P2-LN-1" : "LN-C");
  const defaultComp = plantId === "PL-02" ? "P2-AC-01" : "AC-01";

  const load = async () => {
    try {
      setData(await api.energyOverview(role, plantId));
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    load();
  }, [role, board, plantId]);

  const evalMv = async (id: string, insufficient: boolean) => {
    setBusy(true);
    try {
      const r = await api.evaluateMv(id, insufficient, role, plantId);
      await load();
      await refresh();
      showToast(`${r.mv_code}: ${r.status}${r.rejection_reason ? ` — ${r.rejection_reason}` : ""}`);
    } catch (e: any) {
      showToast(`Error: ${e.message}`);
    } finally {
      setBusy(false);
    }
  };

  const triggerEnergy = async (measureType: string) => {
    setBusy(true);
    try {
      const c = await api.triggerEnergy(
        { measure_type: measureType, line_id: defaultLine, asset_id: defaultComp },
        role,
        plantId
      );
      await load();
      await refresh();
      showToast(`Energy case ${c.case_code} opened`);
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
          <h1 className="text-lg font-semibold tracking-tight">Energy Follow-up & M&V</h1>
          <p className="text-xs text-muted-foreground">
            Estimates stay separated from verified savings. Savings remain Pending or Rejected unless comparable post-action window, meter boundary, and data-quality checks pass.
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button size="sm" variant="default" disabled={busy} onClick={() => triggerEnergy("tou_shift")}>
            <Zap className="w-3.5 h-3.5" /> Trigger {defaultLine} ToU Shift
          </Button>
          <Button size="sm" variant="outline" disabled={busy} onClick={() => triggerEnergy("air_leak_repair")}>
            Trigger {defaultComp} Air-Leak M&V
          </Button>
        </div>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <Card>
          <CardHeader>
            <CardTitle>SEC by Line vs Baseline (Active Tariff: {data?.current_tariff?.name} {sym}{data?.current_tariff?.rate_inr_kwh}/kWh)</CardTitle>
          </CardHeader>
          <CardContent>
            <table className="w-full text-xs">
              <thead className="text-left text-[11px] text-muted-foreground border-b border-border">
                <tr>
                  <th className="py-1.5">Line</th>
                  <th>Status</th>
                  <th>kW</th>
                  <th>Actual SEC</th>
                  <th>Baseline SEC</th>
                  <th>Drift</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border/50">
                {(data?.line_sec || []).map((l: any) => (
                  <tr key={l.line_id}>
                    <td className="py-1.5 font-medium">{l.name}</td>
                    <td><Badge variant={statusVariant(l.status)}>{l.status}</Badge></td>
                    <td>{l.current_kw}</td>
                    <td className="font-mono">{l.actual_sec ?? "—"}</td>
                    <td className="font-mono">{l.baseline_sec ?? "—"}</td>
                    <td>
                      {l.drift_pct != null ? (
                        <Badge variant={Math.abs(l.drift_pct) > 3 ? "warn" : "ok"}>{l.drift_pct}%</Badge>
                      ) : "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </CardContent>
        </Card>

        <Card>
          <CardHeader><CardTitle>Power Factor Feeders (Limit ≥ 0.90)</CardTitle></CardHeader>
          <CardContent>
            <table className="w-full text-xs">
              <thead className="text-left text-[11px] text-muted-foreground border-b border-border">
                <tr>
                  <th className="py-1.5">Sensor</th>
                  <th>Asset</th>
                  <th>Power Factor</th>
                  <th>Quality</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border/50">
                {(data?.power_factor || []).map((p: any) => (
                  <tr key={p.sensor_id}>
                    <td className="py-1.5 font-mono text-[11px]">{p.sensor_id}</td>
                    <td>{p.asset_id}</td>
                    <td className="font-semibold">{p.pf ?? "—"}</td>
                    <td><Badge variant={statusVariant(p.quality_flag)}>{p.quality_flag}</Badge></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader><CardTitle>Measurement & Verification (M&V) Follow-up Ledger</CardTitle></CardHeader>
        <CardContent>
          {!data?.mv_records?.length ? (
            <div className="text-xs text-muted-foreground py-8 text-center">
              No energy M&V records yet. Run a disruption or trigger an Energy opportunity.
            </div>
          ) : (
            <div className="space-y-3">
              {data.mv_records.map((m: any) => (
                <div key={m.id} className="p-3 rounded-lg border border-border bg-secondary/35 text-xs space-y-2">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <span className="font-mono font-bold text-primary">{m.mv_code}</span>
                      <Badge variant={statusVariant(m.status)}>{m.status}</Badge>
                      <span className="font-medium">{m.measure_type} · {m.line_id || m.asset_id}</span>
                    </div>
                    <div className="flex gap-1.5">
                      <Button size="sm" disabled={busy} onClick={() => evalMv(m.id, false)}>
                        Evaluate M&V Window
                      </Button>
                      <Button size="sm" variant="outline" onClick={() => navigate(`/incidents/${m.case_id}`)}>
                        Open Case
                      </Button>
                    </div>
                  </div>
                  <div className="grid grid-cols-2 md:grid-cols-5 gap-2 text-[11px]">
                    <div>Est. Saving: <b>{m.est_kwh} kWh / {sym}{m.est_inr}</b></div>
                    <div>Baseline kWh: <b>{m.baseline_kwh ?? "Pending"}</b></div>
                    <div>Post-Action kWh: <b>{m.post_action_kwh ?? "Pending"}</b></div>
                    <div>Measured Saving: <b className="text-emerald-300">{m.measured_savings_kwh != null ? `${m.measured_savings_kwh} kWh / ${sym}${m.measured_savings_inr}` : "Not verified"}</b></div>
                    <div>Boundary / Quality: <b>{m.boundary_supported ? "Boundary OK" : "Unsupported"} · {m.quality_passed ? "Quality OK" : "Unverified"}</b></div>
                  </div>
                  <div className="text-[11px] text-muted-foreground">
                    Methodology: {m.methodology}
                    {m.rejection_reason && <span className="text-amber-300 ml-2">· Note: {m.rejection_reason}</span>}
                  </div>
                </div>
              ))}
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
