import React, { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { AlertCircle, CheckCircle2, RefreshCw } from "lucide-react";
import { usePlant } from "@/context/PlantContext";
import { api } from "@/lib/api";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge, statusVariant } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";

export default function RecoveryCheckPage() {
  const { board, role, plantId, refresh, showToast } = usePlant();
  const navigate = useNavigate();
  const cases = board?.cases || [];
  const [selId, setSelId] = useState<string | null>(null);
  const [detail, setDetail] = useState<any | null>(null);
  const [busy, setBusy] = useState(false);

  const activeId = selId || cases[0]?.id || null;

  useEffect(() => {
    setSelId(null);
  }, [plantId]);

  useEffect(() => {
    if (activeId) {
      api.getCase(activeId, role, plantId).then(setDetail).catch(() => setDetail(null));
    } else {
      setDetail(null);
    }
  }, [activeId, board, role, plantId]);

  const verify = async () => {
    if (!detail) return;
    setBusy(true);
    try {
      const res = await api.verifyCase(detail.id, role, plantId);
      setDetail(res.case);
      await refresh();
      showToast(`Verification result: ${res.verification?.status}`);
    } catch (e: any) {
      showToast(`Verification error: ${e.message}`);
    } finally {
      setBusy(false);
    }
  };

  const utVerifs = (detail?.verifications || []).filter((v: any) => v.check_category === "equipment_recovery");
  const prodVerifs = (detail?.verifications || []).filter((v: any) => v.check_category === "production_recovery");
  const latestUt = utVerifs[utVerifs.length - 1];
  const latestProd = prodVerifs[prodVerifs.length - 1];

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-lg font-semibold tracking-tight">Recovery Check (Equipment vs. Production)</h1>
          <p className="text-xs text-muted-foreground">
            Equipment stability and production output are verified independently. If pressure recovers while lines remain stopped, the case stays open and routes next investigation.
          </p>
        </div>
        <div className="flex items-center gap-2">
          {cases.length > 0 && (
            <select
              value={activeId || ""}
              onChange={(e) => setSelId(e.target.value)}
              className="bg-card border border-border rounded-md px-2.5 py-1.5 text-xs"
            >
              {cases.map((c: any) => (
                <option key={c.id} value={c.id}>{c.case_code} — {c.status}</option>
              ))}
            </select>
          )}
          {detail && (
            <Button size="sm" variant="default" disabled={busy} onClick={verify}>
              <RefreshCw className="w-3.5 h-3.5" /> Run Verification Check
            </Button>
          )}
        </div>
      </div>

      {!detail ? (
        <Card><CardContent className="py-10 text-center text-xs text-muted-foreground">No cases to verify.</CardContent></Card>
      ) : (
        <div className="space-y-4">
          {detail.next_investigation && (
            <Card className="border-amber-600/70 bg-amber-950/25">
              <CardContent className="pt-3.5 text-xs text-amber-200 flex items-start gap-2.5">
                <AlertCircle className="w-5 h-5 text-amber-400 shrink-0" />
                <div>
                  <div className="font-semibold">Equipment Recovered — Production Still Stopped (Case Remains Open)</div>
                  <div className="mt-0.5">{detail.next_investigation}</div>
                  <Button size="sm" variant="outline" className="mt-2" onClick={() => navigate(`/incidents/${detail.id}`)}>
                    Inspect Routed Investigation in Case
                  </Button>
                </div>
              </CardContent>
            </Card>
          )}

          {/* Side-by-side Comparison */}
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            <Card className={detail.equipment_recovered ? "border-emerald-700/60" : "border-amber-700/50"}>
              <CardHeader>
                <CardTitle>1. Equipment Recovery (Utilities Stability)</CardTitle>
                <Badge variant={detail.equipment_recovered ? "ok" : "warn"}>
                  {detail.equipment_recovered ? "Recovered (20s Stable)" : "Not Yet Verified"}
                </Badge>
              </CardHeader>
              <CardContent className="space-y-2.5 text-xs">
                {(detail.affected_asset_details || []).map((a: any) => (
                  <div key={a.id} className="p-2 rounded bg-secondary/40 border border-border flex justify-between">
                    <span><b>{a.id}</b> — {a.name}</span>
                    <Badge variant={statusVariant(a.state === "normal" ? "good" : "stopped")}>{a.state}</Badge>
                  </div>
                ))}
                {latestUt ? (
                  <div className="space-y-1.5 pt-2 border-t border-border">
                    <div className="flex justify-between font-medium">
                      <span>Attempt #{latestUt.attempt}</span>
                      <Badge variant={statusVariant(latestUt.status)}>{latestUt.status}</Badge>
                    </div>
                    <div className="text-muted-foreground">{latestUt.explanation}</div>
                    {(latestUt.checks || []).map((chk: any, idx: number) => (
                      <div key={idx} className="flex items-start gap-2 p-2 rounded bg-background/60 border border-border">
                        {chk.ok ? <CheckCircle2 className="w-4 h-4 text-emerald-400 shrink-0" /> : <AlertCircle className="w-4 h-4 text-rose-400 shrink-0" />}
                        <div>
                          <div className="font-medium">{chk.name}</div>
                          <div className="text-[11px] text-muted-foreground">{chk.detail}</div>
                        </div>
                      </div>
                    ))}
                  </div>
                ) : (
                  <div className="text-muted-foreground">Verification has not been run yet for this case.</div>
                )}
              </CardContent>
            </Card>

            <Card className={detail.production_recovered ? "border-emerald-700/60" : "border-rose-700/50"}>
              <CardHeader>
                <CardTitle>2. Production Recovery (Resumed Output)</CardTitle>
                <Badge variant={detail.production_recovered ? "ok" : "bad"}>
                  {detail.production_recovered ? "Output Resumed" : "Output Not Resumed"}
                </Badge>
              </CardHeader>
              <CardContent className="space-y-2.5 text-xs">
                {(detail.affected_line_details || []).map((l: any) => (
                  <div key={l.id} className="p-2 rounded bg-secondary/40 border border-border flex justify-between">
                    <div>
                      <b>{l.name}</b>
                      <div className="text-[11px] text-muted-foreground">
                        {l.units_per_hour_actual} / {l.rated_uph} u/h (factor {l.output_factor})
                      </div>
                    </div>
                    <Badge variant={statusVariant(l.status)}>{l.status}</Badge>
                  </div>
                ))}
                {latestProd ? (
                  <div className="space-y-1.5 pt-2 border-t border-border">
                    <div className="flex justify-between font-medium">
                      <span>Attempt #{latestProd.attempt}</span>
                      <Badge variant={statusVariant(latestProd.status)}>{latestProd.status}</Badge>
                    </div>
                    <div className="text-muted-foreground">{latestProd.explanation}</div>
                    {(latestProd.checks || []).map((chk: any, idx: number) => (
                      <div key={idx} className="flex items-start gap-2 p-2 rounded bg-background/60 border border-border">
                        {chk.ok ? <CheckCircle2 className="w-4 h-4 text-emerald-400 shrink-0" /> : <AlertCircle className="w-4 h-4 text-rose-400 shrink-0" />}
                        <div>
                          <div className="font-medium">{chk.name}</div>
                          <div className="text-[11px] text-muted-foreground">{chk.detail}</div>
                        </div>
                      </div>
                    ))}
                  </div>
                ) : (
                  <div className="text-muted-foreground">Production recovery check pending.</div>
                )}
              </CardContent>
            </Card>
          </div>
        </div>
      )}
    </div>
  );
}
