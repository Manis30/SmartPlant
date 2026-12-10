import React, { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Flame, ShieldCheck } from "lucide-react";
import { usePlant } from "@/context/PlantContext";
import { api } from "@/lib/api";
import { fmtLocalDateTime } from "@/lib/utils";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge, severityVariant } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";

export default function EhsPage() {
  const { role, plantId, board, refresh, showToast } = usePlant();
  const navigate = useNavigate();
  const [data, setData] = useState<any | null>(null);
  const [zoneId, setZoneId] = useState("Z01");
  const [incidentType, setIncidentType] = useState("Coolant Spill / Slip Hazard");
  const [severity, setSeverity] = useState("High");
  const [description, setDescription] = useState("Operator reported hydraulic/coolant leak near Line A CNC walkway.");
  const [busy, setBusy] = useState(false);

  const load = async () => {
    try {
      setData(await api.ehsIncidents(role, plantId));
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    if (board?.zones?.length && !board.zones.some((z: any) => z.id === zoneId)) {
      setZoneId(board.zones[0].id);
    }
  }, [board?.zones]);

  useEffect(() => {
    load();
  }, [role, board, plantId]);

  const submitReport = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    try {
      const c = await api.reportEhs({ zone_id: zoneId, incident_type: incidentType, severity, description }, role, plantId);
      await load();
      await refresh();
      showToast(`EHS incident reported -> opened ${c.case_code}`);
    } catch (err: any) {
      showToast(`Error: ${err.message}`);
    } finally {
      setBusy(false);
    }
  };

  const clearHazard = async (id: string) => {
    setBusy(true);
    try {
      await api.clearEhs(id, role, plantId);
      await load();
      await refresh();
      showToast("Hazard cleared & CAPA closed");
    } catch (err: any) {
      showToast(`Error: ${err.message}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-lg font-semibold tracking-tight">EHS Safety & CAPA</h1>
          <p className="text-xs text-muted-foreground">
            {data?.monitoring_mode || "Human-reported incidents & synthetic case evidence (no live CCTV monitoring in initial demo). Certified fire/emergency procedures remain authoritative."}
          </p>
        </div>
        <Badge variant="info">
          <ShieldCheck className="w-3 h-3 mr-1" /> Certified Fire & Emergency SOP Authoritative
        </Badge>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <Card>
          <CardHeader><CardTitle>Report Human EHS Incident</CardTitle></CardHeader>
          <CardContent>
            <form onSubmit={submitReport} className="space-y-2.5 text-xs">
              <div>
                <label className="text-[11px] text-muted-foreground block mb-1">Zone</label>
                <select value={zoneId} onChange={(e) => setZoneId(e.target.value)} className="w-full bg-background border border-border rounded px-2 py-1.5">
                  {(board?.zones || [{ id: "Z01", name: "Line A — CNC" }]).map((z: any) => (
                    <option key={z.id} value={z.id}>{z.id} — {z.name}</option>
                  ))}
                </select>
              </div>
              <div>
                <label className="text-[11px] text-muted-foreground block mb-1">Incident Type</label>
                <input value={incidentType} onChange={(e) => setIncidentType(e.target.value)} className="w-full bg-background border border-border rounded px-2 py-1.5" />
              </div>
              <div>
                <label className="text-[11px] text-muted-foreground block mb-1">Severity</label>
                <select value={severity} onChange={(e) => setSeverity(e.target.value)} className="w-full bg-background border border-border rounded px-2 py-1.5">
                  {["Low", "Medium", "High", "Critical"].map((s) => <option key={s} value={s}>{s}</option>)}
                </select>
              </div>
              <div>
                <label className="text-[11px] text-muted-foreground block mb-1">Description & Synthetic Evidence Note</label>
                <textarea value={description} onChange={(e) => setDescription(e.target.value)} rows={3} className="w-full bg-background border border-border rounded px-2 py-1.5" />
              </div>
              <Button type="submit" variant="destructive" className="w-full" disabled={busy}>
                <Flame className="w-3.5 h-3.5" /> Submit Human EHS Report
              </Button>
            </form>
          </CardContent>
        </Card>

        <Card className="lg:col-span-2">
          <CardHeader><CardTitle>Reported EHS Incidents & Corrective Actions</CardTitle></CardHeader>
          <CardContent>
            {!data?.incidents?.length ? (
              <div className="text-xs text-muted-foreground py-8 text-center">No EHS incidents reported yet.</div>
            ) : (
              <div className="space-y-2.5">
                {data.incidents.map((inc: any) => (
                  <div key={inc.id} className="p-3 rounded border border-border bg-secondary/35 text-xs space-y-1.5">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <span className="font-mono font-bold text-rose-300">{inc.ehs_code}</span>
                        <Badge variant={severityVariant(inc.severity)}>{inc.severity}</Badge>
                        <Badge variant={inc.hazard_cleared ? "ok" : "warn"}>
                          {inc.hazard_cleared ? "Hazard Cleared" : "Open Hazard"}
                        </Badge>
                      </div>
                      <span className="text-[11px] text-muted-foreground">{fmtLocalDateTime(inc.reported_at_local)}</span>
                    </div>
                    <div className="font-medium">{inc.incident_type} — Zone {inc.zone_id}</div>
                    <div className="text-muted-foreground">{inc.description}</div>
                    <div className="text-[11px] text-sky-300">{inc.emergency_procedure_ref}</div>
                    <div className="flex gap-2 pt-1">
                      {inc.case_id && (
                        <Button size="sm" variant="outline" onClick={() => navigate(`/incidents/${inc.case_id}`)}>
                          Open Linked Case
                        </Button>
                      )}
                      {!inc.hazard_cleared && (
                        <Button size="sm" variant="success" disabled={busy} onClick={() => clearHazard(inc.id)}>
                          Clear Hazard & Close CAPA
                        </Button>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </CardContent>
        </Card>
      </div>
    </div>
  );
}
