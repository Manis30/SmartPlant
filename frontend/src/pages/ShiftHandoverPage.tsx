import React, { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { FileCheck2 } from "lucide-react";
import { usePlant } from "@/context/PlantContext";
import { api } from "@/lib/api";
import { fmtLocalDateTime } from "@/lib/utils";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge, statusVariant } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";

export default function ShiftHandoverPage() {
  const { role, plantId, board, refresh, showToast } = usePlant();
  const navigate = useNavigate();
  const [handovers, setHandovers] = useState<any[]>([]);
  const [busy, setBusy] = useState(false);

  const load = async () => {
    try {
      setHandovers(await api.listHandovers(role, plantId));
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    load();
  }, [role, board, plantId]);

  const generate = async () => {
    setBusy(true);
    try {
      const h = await api.createHandover(role, plantId);
      await load();
      await refresh();
      showToast(`Handover ${h.handover_code} prepared (${h.summary_source})`);
    } catch (e: any) {
      showToast(`Error: ${e.message}`);
    } finally {
      setBusy(false);
    }
  };

  const latest = handovers[0];

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-lg font-semibold tracking-tight">Shift Handover</h1>
          <p className="text-xs text-muted-foreground">
            Carries forward unresolved cases, last verified state, owner, next action, and pending M&V records (Domo AI draft with deterministic fallback).
          </p>
        </div>
        <Button size="sm" variant="default" disabled={busy} onClick={generate}>
          <FileCheck2 className="w-3.5 h-3.5" /> Prepare Shift Handover
        </Button>
      </div>

      {!latest ? (
        <Card><CardContent className="py-10 text-center text-xs text-muted-foreground">No shift handovers prepared yet.</CardContent></Card>
      ) : (
        <div className="space-y-4">
          <Card className="border-primary/40">
            <CardHeader>
              <CardTitle>{latest.handover_code} · {latest.from_shift} → {latest.to_shift}</CardTitle>
              <div className="flex items-center gap-2">
                <Badge variant={latest.readiness_score >= 85 ? "ok" : "warn"}>Readiness {latest.readiness_score}%</Badge>
                <Badge variant="purple">{latest.summary_source}</Badge>
              </div>
            </CardHeader>
            <CardContent className="space-y-2 text-xs">
              <div className="p-3 rounded bg-secondary/50 border border-border whitespace-pre-wrap">{latest.draft_summary}</div>
              <div className="text-[11px] text-muted-foreground">
                Prepared by {latest.prepared_by_name} ({latest.prepared_by_role}) at {fmtLocalDateTime(latest.created_at_local)}
              </div>
            </CardContent>
          </Card>

          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            <Card>
              <CardHeader><CardTitle>Unresolved Carried-Over Cases ({latest.unresolved_cases?.length ?? 0})</CardTitle></CardHeader>
              <CardContent className="space-y-2 text-xs">
                {!latest.unresolved_cases?.length ? (
                  <div className="text-muted-foreground">Zero unresolved cases carried over.</div>
                ) : (
                  latest.unresolved_cases.map((c: any) => (
                    <div key={c.case_id} className="p-2.5 rounded border border-border bg-secondary/35 space-y-1">
                      <div className="flex items-center justify-between">
                        <button className="font-mono font-bold text-primary underline" onClick={() => navigate(`/incidents/${c.case_id}`)}>
                          {c.case_code}
                        </button>
                        <Badge variant={statusVariant(c.status)}>{c.status}</Badge>
                      </div>
                      <div className="font-medium">{c.title}</div>
                      <div className="text-[11px] text-muted-foreground">Owner: {c.owner} · Ack: {c.ack_status}</div>
                      <div className="text-[11px]"><b>Last verified state:</b> {c.last_verified_state}</div>
                      <div className="text-[11px] text-sky-300"><b>Next action:</b> {c.next_action}</div>
                    </div>
                  ))
                )}
              </CardContent>
            </Card>

            <Card>
              <CardHeader><CardTitle>Pending Energy M&V & Open EHS Items</CardTitle></CardHeader>
              <CardContent className="space-y-2 text-xs">
                {(latest.pending_mv_records || []).map((m: any) => (
                  <div key={m.mv_code} className="p-2 rounded border border-border bg-secondary/35 flex justify-between">
                    <div>
                      <span className="font-mono font-bold">{m.mv_code}</span> ({m.line_id || "asset"}) · Est {m.est_kwh} kWh
                      <div className="text-[11px] text-muted-foreground">{m.reason}</div>
                    </div>
                    <Badge variant={statusVariant(m.status)}>{m.status}</Badge>
                  </div>
                ))}
                {(latest.open_ehs_items || []).map((e: any) => (
                  <div key={e.ehs_code} className="p-2 rounded border border-rose-800/40 bg-rose-950/20">
                    <b>{e.ehs_code}</b> ({e.zone_id}): {e.incident_type} — CAPA {e.capa_status}
                  </div>
                ))}
                {!latest.pending_mv_records?.length && !latest.open_ehs_items?.length && (
                  <div className="text-muted-foreground">No pending M&V or open EHS items.</div>
                )}
              </CardContent>
            </Card>
          </div>
        </div>
      )}
    </div>
  );
}
