import React, { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Clock } from "lucide-react";
import { usePlant } from "@/context/PlantContext";
import { api } from "@/lib/api";
import { fmtDuration, fmtLocalDateTime } from "@/lib/utils";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge, statusVariant } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";

export default function ActionQueuePage() {
  const { role, plantId, board, refresh, showToast } = usePlant();
  const navigate = useNavigate();
  const [queue, setQueue] = useState<any | null>(null);
  const [busy, setBusy] = useState(false);

  const load = async () => {
    try {
      setQueue(await api.actionQueue(role, plantId));
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    load();
  }, [role, board, plantId]);

  const checkSlas = async () => {
    setBusy(true);
    try {
      const r = await api.checkSlas(role, plantId);
      await load();
      await refresh();
      showToast(`SLA check complete: ${r.escalated?.length || 0} escalated`);
    } catch (e: any) {
      showToast(`Error: ${e.message}`);
    } finally {
      setBusy(false);
    }
  };

  const quickComplete = async (a: any) => {
    setBusy(true);
    try {
      await api.updateAction(a.case_id, a.id, "complete", "Completed from Action Queue", role, undefined, plantId);
      await load();
      await refresh();
      showToast(`${a.action_code} completed`);
    } catch (e: any) {
      showToast(`Blocked: ${e.message}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-lg font-semibold tracking-tight">Action Queue & SLA Escalations</h1>
          <p className="text-xs text-muted-foreground">
            Track owner, acknowledgement timer, restricted approvals, execution progress, and SLA escalations.
          </p>
        </div>
        <Button size="sm" variant="warning" disabled={busy} onClick={checkSlas}>
          <Clock className="w-3.5 h-3.5" /> Evaluate SLA Timers
        </Button>
      </div>

      {queue?.pending_approvals?.length > 0 && (
        <Card className="border-violet-600/50">
          <CardHeader><CardTitle>Pending Human Approvals ({queue.pending_approvals.length})</CardTitle></CardHeader>
          <CardContent className="space-y-2">
            {queue.pending_approvals.map((ap: any) => (
              <div key={ap.id} className="p-2.5 rounded border border-border bg-secondary/40 flex flex-wrap items-center justify-between gap-2 text-xs">
                <div>
                  <span className="font-mono font-bold text-primary mr-2">{ap.case_code}</span>
                  <span className="font-medium">{ap.action_scope}</span>
                  <div className="text-[11px] text-muted-foreground flex flex-wrap items-center gap-1.5">
                    <span>Level {ap.level} · Required: {(ap.required_roles || []).join(" / ")} · Timer: {fmtDuration(ap.remaining_s)}</span>
                    {ap.overdue && <Badge variant="bad">Overdue SLA</Badge>}
                  </div>
                </div>
                <Button size="sm" variant="default" onClick={() => navigate(`/incidents/${ap.case_id}`)}>
                  Review & Decide
                </Button>
              </div>
            ))}
          </CardContent>
        </Card>
      )}

      <Card>
        <CardHeader><CardTitle>Work Actions ({queue?.actions?.length ?? 0})</CardTitle></CardHeader>
        <CardContent>
          {!queue?.actions?.length ? (
            <div className="text-xs text-muted-foreground py-8 text-center">No work actions queued.</div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-xs">
                <thead className="text-left text-[11px] text-muted-foreground border-b border-border">
                  <tr>
                    <th className="py-2">Action</th>
                    <th>Case</th>
                    <th>Owner</th>
                    <th>Ack / Escalation</th>
                    <th>SLA Timer</th>
                    <th>Status</th>
                    <th>Controls</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border/50">
                  {queue.actions.map((a: any) => (
                    <tr key={a.id}>
                      <td className="py-2 pr-2">
                        <div className="font-mono font-bold">{a.action_code}</div>
                        <div className="font-medium">{a.title}</div>
                        {a.restricted_action_type && (
                          <span className="text-[10px] text-amber-300">Restricted: {a.restricted_action_type}</span>
                        )}
                      </td>
                      <td className="pr-2">
                        <button className="text-primary underline font-mono" onClick={() => navigate(`/incidents/${a.case_id}`)}>
                          {a.case_code}
                        </button>
                      </td>
                      <td className="pr-2">
                        <div>{a.owner_name}</div>
                        <div className="text-[11px] text-muted-foreground">{a.owner_role}</div>
                      </td>
                      <td className="pr-2">
                        <Badge variant={a.ack_status === "Acknowledged" ? "ok" : a.ack_status === "Breached" ? "bad" : "warn"}>
                          Ack: {a.ack_status}
                        </Badge>
                        {a.case_escalated && <div className="text-[10px] text-rose-300 mt-0.5">Escalated L{a.approval_level}</div>}
                      </td>
                      <td className="pr-2 font-mono text-[11px]">
                        {a.due_local ? fmtLocalDateTime(a.due_local) : "—"}
                        <div className={a.overdue || (a.remaining_s != null && a.remaining_s < 0) ? "text-rose-400" : "text-muted-foreground"}>
                          {fmtDuration(a.remaining_s)} {a.overdue ? "(OVERDUE)" : ""}
                        </div>
                      </td>
                      <td className="pr-2">
                        <Badge variant={statusVariant(a.status)}>{a.status}</Badge>
                        {a.retry_count > 0 && <div className="text-[10px] text-amber-300">Retry #{a.retry_count}</div>}
                      </td>
                      <td>
                        {["Assigned", "In Progress"].includes(a.status) ? (
                          <Button size="sm" variant="success" disabled={busy} onClick={() => quickComplete(a)}>
                            Complete
                          </Button>
                        ) : (
                          <span className="text-[11px] text-muted-foreground">—</span>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
