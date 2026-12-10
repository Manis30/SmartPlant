import React, { useEffect, useState } from "react";
import { UserPlus } from "lucide-react";
import { usePlant } from "@/context/PlantContext";
import { api } from "@/lib/api";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";

export default function WorkforcePage() {
  const { role, plantId, board, refresh, showToast } = usePlant();
  const [data, setData] = useState<any | null>(null);
  const [skill, setSkill] = useState("Compressor Maintenance");
  const [shiftId, setShiftId] = useState("");
  const [lineId, setLineId] = useState("");
  const [searchRes, setSearchRes] = useState<any | null>(null);
  const [absEmp, setAbsEmp] = useState("");
  const [busy, setBusy] = useState(false);

  const load = async (targetShift: string | null = shiftId || null) => {
    try {
      const ov = await api.workforceOverview(targetShift, role, plantId);
      setData(ov);
      if (ov?.target_shift && (!shiftId || !ov.shifts?.some((s: any) => s.id === shiftId))) {
        setShiftId(ov.target_shift);
      }
      if (ov?.employees_sample?.length && (!absEmp || !ov.employees_sample.some((e: any) => e.id === absEmp))) {
        setAbsEmp(ov.employees_sample[0].id);
      }
      if (ov?.staffing?.length && (!lineId || !ov.staffing.some((l: any) => l.line_id === lineId))) {
        setLineId(ov.staffing[0].line_id);
      }
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    setShiftId("");
    setAbsEmp("");
    setLineId("");
    setSearchRes(null);
    load(null);
  }, [plantId]);

  useEffect(() => {
    load(shiftId || null);
  }, [shiftId, role, board]);

  const runSearch = async () => {
    const res = await api.searchCandidates(
      skill,
      shiftId || data?.target_shift || "SH-A",
      lineId || board?.lines?.[0]?.id || "LN-A",
      skill === "Compressor Maintenance",
      role,
      plantId
    );
    setSearchRes(res);
  };

  const reportAbsence = async () => {
    if (!absEmp) return;
    setBusy(true);
    try {
      const c = await api.reportAbsence(absEmp, "Unplanned sick leave (synthetic demo)", role, plantId);
      await load();
      await refresh();
      showToast(`Absence logged -> opened ${c.case_code}`);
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
          <h1 className="text-lg font-semibold tracking-tight">Workforce Coverage & Candidate Eligibility</h1>
          <p className="text-xs text-muted-foreground">
            Deterministic synthetic roster rules (skill, non-expired certs, rest ≥ 11h, OT ≤ 20h/wk). Overtime & reassignment require human approval.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <select
            value={absEmp}
            onChange={(e) => setAbsEmp(e.target.value)}
            className="bg-card border border-border rounded px-2 py-1 text-xs"
          >
            {(data?.employees_sample || []).map((e: any) => (
              <option key={e.id} value={e.id}>{e.id} {e.name} ({e.role}, {e.shift_id})</option>
            ))}
          </select>
          <Button size="sm" variant="warning" disabled={busy} onClick={reportAbsence}>
            <UserPlus className="w-3.5 h-3.5" /> Report Absence (Entry Point)
          </Button>
        </div>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <Card>
          <CardHeader>
            <CardTitle>Synthetic Staffing Coverage</CardTitle>
            <select
              value={shiftId}
              onChange={(e) => setShiftId(e.target.value)}
              className="bg-background border border-border rounded px-2 py-1 text-xs"
            >
              {(data?.shifts || [{ id: "SH-A", label: "06:00-14:00" }]).map((s: any) => (
                <option key={s.id} value={s.id}>{s.id} ({s.label})</option>
              ))}
            </select>
          </CardHeader>
          <CardContent>
            <table className="w-full text-xs">
              <thead className="text-left text-[11px] text-muted-foreground border-b border-border">
                <tr><th className="py-1.5">Line</th><th>Required</th><th>Present</th><th>Gap</th></tr>
              </thead>
              <tbody className="divide-y divide-border/50">
                {(data?.staffing || []).map((s: any) => (
                  <tr key={s.line_id}>
                    <td className="py-1.5 font-medium">{s.line_name}</td>
                    <td>{s.required}</td>
                    <td>{s.present}</td>
                    <td><Badge variant={s.gap > 0 ? "bad" : "ok"}>{s.gap > 0 ? `${s.gap} short` : "Covered"}</Badge></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </CardContent>
        </Card>

        <Card>
          <CardHeader><CardTitle>Explainable Candidate Eligibility Lookup</CardTitle></CardHeader>
          <CardContent className="space-y-3">
            <div className="flex flex-wrap gap-2">
              <select value={skill} onChange={(e) => setSkill(e.target.value)} className="bg-background border border-border rounded px-2 py-1 text-xs">
                {["Compressor Maintenance", "CNC Operation", "Assembly", "Packaging", "Electrical", "Mechanical", "Boiler Ops"].map((sk) => (
                  <option key={sk} value={sk}>{sk}</option>
                ))}
              </select>
              <select value={lineId} onChange={(e) => setLineId(e.target.value)} className="bg-background border border-border rounded px-2 py-1 text-xs">
                {["LN-A", "LN-B", "LN-C", "LN-D"].map((l) => <option key={l} value={l}>{l}</option>)}
              </select>
              <Button size="sm" variant="default" onClick={runSearch}>Find & Explain</Button>
            </div>

            {searchRes && (
              <div className="grid grid-cols-1 md:grid-cols-2 gap-2 text-xs">
                <div className="p-2 rounded border border-emerald-800/50 bg-emerald-950/20 max-h-56 overflow-auto space-y-1.5">
                  <div className="font-semibold text-emerald-300">Eligible ({searchRes.eligible.length})</div>
                  {searchRes.eligible.map((c: any) => (
                    <div key={c.employee_id} className="p-1.5 rounded bg-background/60 border border-border">
                      <div className="font-medium">{c.name} ({c.employee_id}) · Score {c.score}</div>
                      <div className="text-[11px] text-muted-foreground">{(c.reasons || []).join("; ")}</div>
                    </div>
                  ))}
                </div>
                <div className="p-2 rounded border border-rose-800/50 bg-rose-950/20 max-h-56 overflow-auto space-y-1.5">
                  <div className="font-semibold text-rose-300">Excluded ({searchRes.excluded.length})</div>
                  {searchRes.excluded.map((c: any) => (
                    <div key={c.employee_id} className="p-1.5 rounded bg-background/60 border border-border">
                      <div className="font-medium">{c.name} ({c.employee_id})</div>
                      <div className="text-[11px] text-rose-300">{(c.excluded_reasons || []).join("; ")}</div>
                    </div>
                  ))}
                </div>
              </div>
            )}
          </CardContent>
        </Card>
      </div>

      {data?.candidate_evals?.length > 0 && (
        <Card>
          <CardHeader><CardTitle>Persisted Case Candidate Evaluations</CardTitle></CardHeader>
          <CardContent className="max-h-64 overflow-auto">
            <table className="w-full text-xs">
              <thead className="text-left text-[11px] text-muted-foreground border-b border-border">
                <tr><th className="py-1.5">Employee</th><th>Skill</th><th>Eligible</th><th>Score</th><th>Explanation</th></tr>
              </thead>
              <tbody className="divide-y divide-border/50">
                {data.candidate_evals.map((w: any, i: number) => (
                  <tr key={i}>
                    <td className="py-1.5 font-medium">{w.employee_name} ({w.employee_id})</td>
                    <td>{w.required_skill}</td>
                    <td><Badge variant={w.eligible ? "ok" : "bad"}>{w.eligible ? "Eligible" : "Excluded"}</Badge></td>
                    <td>{w.rank_score}</td>
                    <td className="text-[11px] text-muted-foreground">
                      {w.eligible ? (w.reasons || []).join("; ") : (w.excluded_reasons || []).join("; ")}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </CardContent>
        </Card>
      )}
    </div>
  );
}
