import React, { useEffect, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { Check, FileText, ShieldAlert, XCircle } from "lucide-react";
import { usePlant } from "@/context/PlantContext";
import { api } from "@/lib/api";
import { fmtLocalDateTime } from "@/lib/utils";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge, severityVariant, statusVariant } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";

export default function IncidentWorkspacePage() {
  const { caseId } = useParams();
  const navigate = useNavigate();
  const { board, role, plantId, currencySymbol, refresh, showToast } = usePlant();
  const [detail, setDetail] = useState<any | null>(null);
  const [comment, setComment] = useState("");
  const [actionNote, setActionNote] = useState("");
  const [busy, setBusy] = useState(false);

  const cases = board?.cases || [];
  const activeId = caseId || cases[0]?.id || null;
  const sym = detail?.currency_symbol || currencySymbol;

  const loadDetail = async (id: string) => {
    try {
      const d = await api.getCase(id, role, plantId);
      setDetail(d);
    } catch {
      setDetail(null);
    }
  };

  useEffect(() => {
    if (activeId) {
      loadDetail(activeId);
    } else {
      setDetail(null);
    }
  }, [activeId, board, plantId]);

  const runAction = async (fn: () => Promise<any>, msg: string) => {
    setBusy(true);
    try {
      const updated = await fn();
      if (updated?.case) setDetail(updated.case);
      else if (updated?.id) setDetail(updated);
      await refresh();
      showToast(msg);
    } catch (e: any) {
      showToast(`Blocked / Error: ${e.message}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-lg font-semibold tracking-tight">Incident Workspace</h1>
          <p className="text-xs text-muted-foreground">
            Unified cross-domain case, evidence, priority ranking, approvals & append-only timeline.
          </p>
        </div>
        {cases.length > 0 && (
          <select
            value={activeId || ""}
            onChange={(e) => navigate(`/incidents/${e.target.value}`)}
            className="bg-card border border-border rounded-md px-2.5 py-1.5 text-xs"
          >
            {cases.map((c: any) => (
              <option key={c.id} value={c.id}>
                {c.case_code} — {c.title} ({c.status})
              </option>
            ))}
          </select>
        )}
      </div>

      {!detail ? (
        <Card>
          <CardContent className="py-10 text-center text-xs text-muted-foreground">
            No incident case selected or created yet. Run the AC-01 scenario or trigger an event from any domain screen.
          </CardContent>
        </Card>
      ) : (
        <div className="space-y-4">
          {/* Header Banner */}
          <Card className="border-primary/40">
            <CardContent className="pt-4 space-y-3">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-mono font-bold text-primary text-sm">{detail.case_code}</span>
                <Badge variant={severityVariant(detail.severity)}>{detail.severity}</Badge>
                <Badge variant={statusVariant(detail.status)}>{detail.status}</Badge>
                <Badge variant="purple">
                  {detail.priority_rank_label} ({detail.priority_score}/100)
                </Badge>
                <Badge variant="default">Confidence {Math.round((detail.confidence || 0) * 100)}%</Badge>
                <span className="ml-auto text-xs text-muted-foreground">
                  Owner: <b className="text-foreground">{detail.owner_name} ({detail.owner_role})</b> · Ack:{" "}
                  <Badge variant={detail.ack_status === "Acknowledged" ? "ok" : detail.ack_status === "Breached" ? "bad" : "warn"}>
                    {detail.ack_status}
                  </Badge>
                </span>
              </div>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <h2 className="text-base font-semibold">{detail.title}</h2>
                  <p className="text-xs text-muted-foreground mt-0.5">{detail.cause}</p>
                </div>
                <div className="flex flex-wrap gap-2">
                  {detail.ack_status === "Pending" && (
                    <Button
                      size="sm"
                      variant="default"
                      disabled={busy}
                      onClick={() => runAction(() => api.ackCase(detail.id, role, plantId), "Ownership acknowledged")}
                    >
                      <Check className="w-3.5 h-3.5" /> Acknowledge Ownership
                    </Button>
                  )}
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={busy}
                    onClick={() => runAction(() => api.verifyCase(detail.id, role, plantId), "Recovery verification executed")}
                  >
                    Run Recovery Verification
                  </Button>
                </div>
              </div>

              {detail.next_investigation && (
                <div className="p-2.5 rounded-md bg-amber-950/30 border border-amber-700/60 text-xs text-amber-200 flex items-start gap-2">
                  <ShieldAlert className="w-4 h-4 shrink-0 mt-0.5 text-amber-400" />
                  <div>
                    <b>Partial Recovery — Next Investigation Routed:</b> {detail.next_investigation}
                  </div>
                </div>
              )}

              {detail.llm_narrative?.plan_wording && (
                <div className="p-2.5 rounded-md bg-secondary/60 border border-border text-xs">
                  <div className="flex items-center gap-2 text-[11px] text-muted-foreground mb-1">
                    <FileText className="w-3.5 h-3.5 text-primary" />
                    <span>Advisory Narrative ({detail.llm_narrative.source}) — Separate from Authoritative Rules</span>
                  </div>
                  <div>{detail.llm_narrative.plan_wording}</div>
                </div>
              )}
            </CardContent>
          </Card>

          {/* Agent Recommendations & Recovery Options Compared */}
          {(detail.recommendations?.length > 0 || detail.options_compared?.length > 0) && (
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
              <Card>
                <CardHeader>
                  <CardTitle>Structured Agent Recommendations (Allow-List & Approval Gated)</CardTitle>
                </CardHeader>
                <CardContent className="space-y-2.5">
                  {(detail.recommendations || []).map((rec: any) => (
                    <div key={rec.id} className="p-2.5 rounded-md border border-border bg-secondary/35 text-xs space-y-1.5">
                      <div className="flex flex-wrap items-center gap-1.5 justify-between">
                        <span className="font-semibold text-primary">{rec.id} · {rec.title}</span>
                        <div className="flex items-center gap-1">
                          <Badge variant={rec.approval_required ? "warn" : "ok"}>
                            {rec.approval_required ? `Approval: ${rec.restricted_action_type || "restricted"}` : "Auto Digital Allowed"}
                          </Badge>
                          <Badge variant="default">{Math.round((rec.confidence || 0) * 100)}% conf</Badge>
                        </div>
                      </div>
                      <div>{rec.reason}</div>
                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-1 text-[11px] text-muted-foreground">
                        <div>Expected Benefit: <span className="text-emerald-300">{rec.expected_benefit}</span></div>
                        <div>Risks / Constraints: <span className="text-amber-300">{rec.risks_constraints}</span></div>
                        <div>Owner: <span className="text-foreground">{rec.owner_name || rec.owner_role} ({rec.owner_role})</span></div>
                        <div>Deadline: <span className="text-foreground font-mono">{fmtLocalDateTime(rec.deadline_utc)}</span></div>
                      </div>
                      <div className="text-[11px] text-muted-foreground">
                        Evidence: {(rec.evidence_ids || []).join(", ") || "rule evaluation"}
                      </div>
                    </div>
                  ))}
                </CardContent>
              </Card>

              <Card>
                <CardHeader><CardTitle>Feasible Recovery Options Compared</CardTitle></CardHeader>
                <CardContent>
                  <div className="overflow-x-auto">
                    <table className="w-full text-xs">
                      <thead className="text-left text-[11px] text-muted-foreground border-b border-border">
                        <tr>
                          <th className="py-1.5">Option</th>
                          <th>Downtime</th>
                          <th>Est. Exposure</th>
                          <th>Risk / Tradeoff</th>
                          <th>Verdict</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-border/50">
                        {(detail.options_compared || []).map((opt: any, idx: number) => (
                          <tr key={idx} className={opt.verdict === "Recommended" ? "bg-primary/10" : ""}>
                            <td className="py-1.5 pr-2 font-medium">{opt.option}</td>
                            <td className="font-mono">{opt.est_downtime_min ?? "—"}m</td>
                            <td className="font-mono">{sym}{Number(opt.est_cost_exposure ?? 0).toLocaleString()}</td>
                            <td className="text-[11px] text-muted-foreground">{opt.risk}</td>
                            <td>
                              <Badge variant={opt.verdict === "Recommended" ? "ok" : "warn"}>
                                {opt.verdict}
                              </Badge>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </CardContent>
              </Card>
            </div>
          )}

          {/* Priority Ranking Breakdown + Affected Lines & Orders */}
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            <Card>
              <CardHeader><CardTitle>Priority Ranking Reasons & Source Data</CardTitle></CardHeader>
              <CardContent className="space-y-2">
                {(detail.priority_breakdown?.factors || []).map((f: any) => (
                  <div key={f.factor} className="text-xs border-b border-border/50 pb-1.5">
                    <div className="flex justify-between font-medium">
                      <span>{f.factor} (weight {(f.weight * 100).toFixed(0)}%)</span>
                      <span className="font-mono">{f.raw_score} → +{f.weighted} pts</span>
                    </div>
                    <div className="text-[11px] text-muted-foreground">{f.reason}</div>
                  </div>
                ))}
                <div className="text-[11px] text-muted-foreground pt-1">
                  Sources: {(detail.priority_breakdown?.sources || []).join(" · ")}
                </div>
              </CardContent>
            </Card>

            <Card>
              <CardHeader><CardTitle>Affected Lines & Synthetic Production Orders</CardTitle></CardHeader>
              <CardContent className="space-y-2.5">
                {(detail.affected_line_details || []).map((l: any) => (
                  <div key={l.id} className="p-2 rounded bg-secondary/40 border border-border text-xs flex justify-between">
                    <div>
                      <div className="font-semibold">{l.name}</div>
                      <div className="text-[11px] text-muted-foreground">
                        {l.units_per_hour_actual}/{l.rated_uph} u/h · {l.current_kw} kW
                      </div>
                    </div>
                    <Badge variant={statusVariant(l.status)}>{l.status}</Badge>
                  </div>
                ))}
                {(detail.affected_orders || []).map((o: any) => (
                  <div key={o.id} className="p-2 rounded bg-sky-950/20 border border-sky-800/40 text-xs flex justify-between">
                    <div>
                      <div className="font-medium">{o.order_code} — {o.product_name}</div>
                      <div className="text-[11px] text-muted-foreground">
                        {o.customer_name} · Due {fmtLocalDateTime(o.due_local)}
                      </div>
                    </div>
                    <div className="text-right">
                      <Badge variant={o.urgency_tier === "Critical" ? "bad" : "warn"}>{o.urgency_tier}</Badge>
                      <div className="text-[11px] text-muted-foreground mt-0.5">{sym}{o.revenue_per_hour.toLocaleString()}/h</div>
                    </div>
                  </div>
                ))}
              </CardContent>
            </Card>
          </div>

          {/* Human Approvals & Work Actions */}
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            <Card>
              <CardHeader><CardTitle>Human Approval Gate (Restricted Actions)</CardTitle></CardHeader>
              <CardContent className="space-y-3">
                {(detail.approvals || []).map((ap: any) => (
                  <div key={ap.id} className="p-3 rounded-md border border-border bg-secondary/40 space-y-2 text-xs">
                    <div className="flex items-center justify-between">
                      <span className="font-semibold">Plan v{ap.plan_version} · Level {ap.level}</span>
                      <Badge variant={statusVariant(ap.status)}>{ap.status}</Badge>
                    </div>
                    <div>{ap.action_scope}</div>
                    <div className="text-[11px] text-muted-foreground">
                      Required roles: {(ap.required_roles || []).join(" / ")} · Restricted: {ap.restricted_action_type}
                    </div>
                    {ap.status === "Pending" && (
                      <div className="space-y-2 pt-1">
                        <input
                          value={comment}
                          onChange={(e) => setComment(e.target.value)}
                          placeholder="Approval / revision comment…"
                          className="w-full bg-background border border-border rounded px-2.5 py-1 text-xs"
                        />
                        <div className="flex flex-wrap gap-1.5">
                          <Button
                            size="sm"
                            variant="success"
                            disabled={busy}
                            onClick={() =>
                              runAction(
                                () => api.approveCase(detail.id, "approve", comment || "Approved under LOTO", role, plantId, ap.id),
                                "Restricted action approved"
                              )
                            }
                          >
                            Approve ({role})
                          </Button>
                          <Button
                            size="sm"
                            variant="warning"
                            disabled={busy}
                            onClick={() =>
                              runAction(
                                () => api.approveCase(detail.id, "revise", comment || "Clarify isolation boundary", role, plantId, ap.id),
                                "Revision requested"
                              )
                            }
                          >
                            Request Revision
                          </Button>
                          <Button
                            size="sm"
                            variant="destructive"
                            disabled={busy}
                            onClick={() =>
                              runAction(
                                () => api.approveCase(detail.id, "reject", comment || "Rejected", role, plantId, ap.id),
                                "Plan rejected"
                              )
                            }
                          >
                            Reject
                          </Button>
                          <Button
                            size="sm"
                            disabled={busy}
                            onClick={() =>
                              runAction(
                                () => api.approveCase(detail.id, "escalate", comment || "Escalate to next level", role, plantId, ap.id),
                                "Escalated approval"
                              )
                            }
                          >
                            Escalate
                          </Button>
                        </div>
                      </div>
                    )}
                    {ap.decided_by_role && (
                      <div className="text-[11px] text-muted-foreground">
                        Decided by {ap.decided_by_name} ({ap.decided_by_role}): {ap.decision_comment}
                      </div>
                    )}
                  </div>
                ))}
              </CardContent>
            </Card>

            <Card>
              <CardHeader><CardTitle>Work Requests & Maintenance Execution</CardTitle></CardHeader>
              <CardContent className="space-y-2.5">
                <input
                  value={actionNote}
                  onChange={(e) => setActionNote(e.target.value)}
                  placeholder="Maintenance execution note / evidence description…"
                  className="w-full bg-background border border-border rounded px-2.5 py-1 text-xs"
                />
                {(detail.actions || []).map((act: any) => (
                  <div key={act.id} className="p-3 rounded-md border border-border bg-secondary/30 text-xs space-y-1.5">
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-mono font-bold">{act.action_code}</span>
                      <Badge variant={statusVariant(act.status)}>{act.status}</Badge>
                    </div>
                    <div className="font-medium">{act.title}</div>
                    <div className="text-[11px] text-muted-foreground">{act.description}</div>
                    <div className="text-[11px] text-muted-foreground">
                      Owner: {act.owner_name} ({act.owner_role}) · Evidence: {(act.evidence_ids || []).join(", ") || "none yet"}
                    </div>
                    {["Assigned", "In Progress"].includes(act.status) && (
                      <div className="flex flex-wrap gap-1.5 pt-1">
                        {act.status === "Assigned" && (
                          <Button
                            size="sm"
                            disabled={busy}
                            onClick={() =>
                              runAction(
                                () => api.updateAction(detail.id, act.id, "start", actionNote || "Started work under LOTO", role, undefined, plantId),
                                `${act.action_code} started`
                              )
                            }
                          >
                            Start Work
                          </Button>
                        )}
                        <Button
                          size="sm"
                          variant="success"
                          disabled={busy}
                          onClick={() =>
                            runAction(
                              () =>
                                api.updateAction(
                                  detail.id,
                                  act.id,
                                  "complete",
                                  actionNote || "Maintenance completed & leak repaired",
                                  role,
                                  actionNote || "Field inspection & pressure test log",
                                  plantId
                                ),
                              `${act.action_code} completed`
                            )
                          }
                        >
                          Complete with Evidence
                        </Button>
                        <Button
                          size="sm"
                          variant="destructive"
                          disabled={busy}
                          onClick={() =>
                            runAction(
                              () => api.updateAction(detail.id, act.id, "fail", actionNote || "Field check failed", role, undefined, plantId),
                              `${act.action_code} marked failed`
                            )
                          }
                        >
                          <XCircle className="w-3 h-3" /> Fail
                        </Button>
                      </div>
                    )}
                  </div>
                ))}
              </CardContent>
            </Card>
          </div>

          {/* Agent Findings, Evidence & Append-Only Timeline */}
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            <Card>
              <CardHeader><CardTitle>Agent Findings & Source Evidence</CardTitle></CardHeader>
              <CardContent className="space-y-2.5">
                {(detail.findings || []).map((f: any) => (
                  <div key={f.id} className="p-2.5 rounded border border-border bg-secondary/30 text-xs">
                    <div className="flex items-center justify-between">
                      <span className="font-semibold uppercase text-[11px] text-primary">{f.domain} · {f.finding_type}</span>
                      <Badge variant={severityVariant(f.severity)}>{f.severity}</Badge>
                    </div>
                    <div className="font-medium mt-0.5">{f.title}</div>
                    <div className="text-muted-foreground mt-0.5">{f.summary}</div>
                    <div className="text-[11px] text-muted-foreground mt-1">
                      Evidence: {(f.evidence_ids || []).join(", ")}
                    </div>
                  </div>
                ))}
                {(detail.evidence || []).map((e: any) => (
                  <div key={e.id} className="text-[11px] p-2 rounded bg-background/60 border border-border flex justify-between gap-2">
                    <div>
                      <span className="font-mono font-semibold">{e.evidence_code}</span> ({e.evidence_type}): {e.description}
                    </div>
                    <Badge variant={statusVariant(e.quality_flag)}>{e.quality_flag}</Badge>
                  </div>
                ))}
              </CardContent>
            </Card>

            <Card>
              <CardHeader><CardTitle>Append-Only Case Timeline</CardTitle></CardHeader>
              <CardContent className="max-h-96 overflow-auto space-y-2">
                {(detail.timeline || []).map((ev: any) => (
                  <div key={ev.seq} className="text-xs border-l-2 border-primary/50 pl-3 py-1">
                    <div className="flex items-center justify-between text-[11px] text-muted-foreground">
                      <span>#{ev.seq} · {ev.actor_name} ({ev.actor_role})</span>
                      <span className="font-mono">{fmtLocalDateTime(ev.created_at_local)}</span>
                    </div>
                    <div className="font-medium">{ev.to_status}: {ev.summary}</div>
                  </div>
                ))}
              </CardContent>
            </Card>
          </div>
        </div>
      )}
    </div>
  );
}
