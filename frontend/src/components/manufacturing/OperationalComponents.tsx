import React from "react";
import {
  AlertTriangle,
  ArrowRight,
  Bot,
  CheckCircle2,
  Clock,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
} from "lucide-react";
import { cn, fmtDuration } from "@/lib/utils";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  DataColumn,
  DataSourceIndicator,
  DataTable,
  DomainIndicator,
  EvidenceReference,
  SeverityBadge,
  StatusBadge,
} from "@/components/data/DataDisplay";
import { EmptyState, PermissionDenied } from "@/components/data/States";

export function DataQualityBanner({
  qualityEvents,
  staleCount,
  onInspect,
}: {
  qualityEvents: any[];
  staleCount: number;
  onInspect?: () => void;
}) {
  if ((qualityEvents?.length || 0) === 0 && staleCount === 0) return null;
  const first = qualityEvents?.[0];
  return (
    <Card
      className="border-warning/40 bg-warning-bg/70 px-4 py-3"
      role="status"
      aria-live="polite"
    >
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2.5">
        <div className="flex items-start gap-2.5">
          <ShieldAlert className="w-5 h-5 text-warning shrink-0 mt-0.5" aria-hidden="true" />
          <div className="space-y-0.5 text-xs">
            <div className="font-semibold text-foreground">
              Telemetry Data Quality Guard Active — {Math.max(staleCount, qualityEvents.length)} Stale or Missing Reading(s)
            </div>
            <p className="text-muted-foreground leading-relaxed">
              {first?.details
                ? `${first.details} `
                : "Stale or missing telemetry readings detected. "}
              Recovery verification and M&amp;V energy savings claims remain blocked until valid sensor evidence passes quality checks.
            </p>
          </div>
        </div>
        {onInspect && (
          <Button size="sm" variant="outline" onClick={onInspect} className="shrink-0">
            Inspect Recovery Gate
          </Button>
        )}
      </div>
    </Card>
  );
}

export function ApprovalStatus({
  status,
  level,
  requiredRoles,
  overdue,
}: {
  status: string;
  level?: number;
  requiredRoles?: string[];
  overdue?: boolean;
}) {
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      <StatusBadge status={status} />
      {level != null && level > 0 && <Badge variant="default">L{level}</Badge>}
      {overdue && (
        <Badge variant="bad">
          <Clock className="w-3 h-3" aria-hidden="true" /> Overdue SLA
        </Badge>
      )}
      {requiredRoles && requiredRoles.length > 0 && (
        <span className="text-[11px] text-muted-foreground">
          Requires: {requiredRoles.join(" / ")}
        </span>
      )}
    </div>
  );
}

export function RecoveryStatus({
  equipmentRecovered,
  productionRecovered,
  nextInvestigation,
}: {
  equipmentRecovered: boolean;
  productionRecovered: boolean;
  nextInvestigation?: string | null;
}) {
  return (
    <div className="space-y-1.5 text-xs">
      <div className="flex flex-wrap items-center gap-2">
        <Badge variant={equipmentRecovered ? "ok" : "warn"}>
          {equipmentRecovered ? (
            <CheckCircle2 className="w-3 h-3" aria-hidden="true" />
          ) : (
            <AlertTriangle className="w-3 h-3" aria-hidden="true" />
          )}
          Equipment: {equipmentRecovered ? "Stable" : "Unverified"}
        </Badge>
        <Badge variant={productionRecovered ? "ok" : "warn"}>
          {productionRecovered ? (
            <CheckCircle2 className="w-3 h-3" aria-hidden="true" />
          ) : (
            <AlertTriangle className="w-3 h-3" aria-hidden="true" />
          )}
          Production: {productionRecovered ? "Resumed" : "Unverified"}
        </Badge>
      </div>
      {nextInvestigation && (
        <p className="text-[11px] text-warning font-medium">{nextInvestigation}</p>
      )}
    </div>
  );
}

export function AIRecommendationCard({
  title,
  reason,
  evidenceIds,
  confidence,
  expectedBenefit,
  constraints,
  requiresApproval,
  ownerRole,
  source = "deterministic",
  onReview,
}: {
  title: string;
  reason: string;
  evidenceIds?: string[];
  confidence?: number | null;
  expectedBenefit?: string | null;
  constraints?: string | null;
  requiresApproval?: boolean;
  ownerRole?: string;
  source?: "deterministic" | "domo_advisory";
  onReview?: () => void;
}) {
  return (
    <div className="rounded-xl border border-ai/25 bg-panel p-3.5 space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 text-xs font-semibold text-foreground">
          {source === "domo_advisory" ? (
            <Sparkles className="w-3.5 h-3.5 text-ai shrink-0" aria-hidden="true" />
          ) : (
            <Bot className="w-3.5 h-3.5 text-primary shrink-0" aria-hidden="true" />
          )}
          <span>{title}</span>
        </div>
        <div className="flex items-center gap-1.5">
          {confidence != null && (
            <Badge variant="purple" className="tabular-nums-data">
              {Math.round(confidence * 100)}% conf.
            </Badge>
          )}
          {requiresApproval && (
            <Badge variant="warn">
              <ShieldCheck className="w-3 h-3" aria-hidden="true" /> Approval Required
            </Badge>
          )}
        </div>
      </div>
      <p className="text-xs text-muted-foreground leading-relaxed">{reason}</p>
      {(expectedBenefit || constraints || ownerRole) && (
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 text-[11px] pt-1">
          {expectedBenefit && (
            <div className="rounded-lg bg-surface border border-border px-2.5 py-1.5">
              <span className="text-muted-foreground font-medium">Expected benefit: </span>
              <span className="text-foreground font-semibold">{expectedBenefit}</span>
            </div>
          )}
          {constraints && (
            <div className="rounded-lg bg-surface border border-border px-2.5 py-1.5">
              <span className="text-muted-foreground font-medium">Constraints: </span>
              <span className="text-foreground">{constraints}</span>
            </div>
          )}
        </div>
      )}
      <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
        <div className="flex flex-wrap items-center gap-1.5">
          {(evidenceIds || []).slice(0, 3).map((id) => (
            <EvidenceReference key={id} code={id} />
          ))}
          {ownerRole && <span className="text-[11px] text-muted-foreground">Owner: {ownerRole}</span>}
        </div>
        {onReview && (
          <Button size="sm" variant="outline" onClick={onReview}>
            Inspect <ArrowRight className="w-3 h-3" />
          </Button>
        )}
      </div>
    </div>
  );
}

export function OperationalCaseRow({
  item,
  currencySymbol,
  onSelect,
}: {
  item: any;
  currencySymbol: string;
  onSelect: (caseId: string) => void;
}) {
  const exposure = item.business_impact?.estimated_total_exposure;
  return (
    <button
      type="button"
      onClick={() => onSelect(item.id)}
      className="w-full text-left rounded-xl border border-border bg-surface p-3.5 hover:bg-hover/70 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring transition-colors space-y-2"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <span className="font-mono text-xs font-bold text-primary">{item.case_code}</span>
          <SeverityBadge severity={item.severity} />
        </div>
        <StatusBadge status={item.status} />
      </div>
      <div className="text-sm font-semibold text-foreground leading-snug">{item.title}</div>
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
        <DomainIndicator domain={item.primary_domain} />
        <span className="tabular-nums-data font-medium text-foreground">
          {exposure != null ? `${item.currency_symbol || currencySymbol}${Number(exposure).toLocaleString()} est.` : "Exposure n/a"}
        </span>
      </div>
      <div className="flex items-center justify-between gap-2 pt-1 border-t border-border/70 text-[11px] text-muted-foreground">
        <span>Owner: {item.owner_name || item.owner_role}</span>
        <span>Ack: {item.ack_status}</span>
      </div>
    </button>
  );
}

export function PriorityIncidentTable({
  cases,
  currencySymbol,
  onSelectCase,
  onOpenWorkspace,
}: {
  cases: any[];
  currencySymbol: string;
  onSelectCase: (caseId: string) => void;
  onOpenWorkspace: () => void;
}) {
  const columns: DataColumn<any>[] = [
    {
      key: "case_code",
      header: "Incident",
      sortable: true,
      sortValue: (c) => c.case_code,
      className: "whitespace-nowrap",
      render: (c) => (
        <div className="space-y-0.5 whitespace-nowrap">
          <div className="flex items-center gap-1.5">
            <span className="font-mono text-xs font-bold text-primary whitespace-nowrap">{c.case_code}</span>
            <Badge variant="purple" className="tabular-nums-data">
              P{Math.round(c.priority_score ?? 0)}
            </Badge>
          </div>
          <DomainIndicator domain={c.primary_domain} compact />
        </div>
      ),
    },
    {
      key: "title",
      header: "Summary",
      render: (c) => (
        <div className="min-w-[140px] max-w-[230px] space-y-0.5">
          <div className="font-semibold text-foreground leading-snug line-clamp-2 text-[12.5px]">{c.title}</div>
          <div className="text-[11px] text-muted-foreground flex flex-wrap gap-x-2">
            <span>Lines: {(c.affected_lines || []).join(", ") || "—"}</span>
            {c.business_impact?.output_loss_uph ? (
              <span className="tabular-nums-data">{c.business_impact.output_loss_uph} u/h</span>
            ) : null}
          </div>
        </div>
      ),
    },
    {
      key: "severity",
      header: "Severity",
      sortable: true,
      sortValue: (c) => c.priority_score ?? 0,
      render: (c) => (
        <div className="space-y-1">
          <SeverityBadge severity={c.severity} />
          {c.escalated && (
            <div>
              <Badge variant="bad">Escalated L{c.approval_level}</Badge>
            </div>
          )}
        </div>
      ),
    },
    {
      key: "impact",
      header: "Est. Impact",
      align: "right",
      sortable: true,
      sortValue: (c) => c.business_impact?.estimated_total_exposure ?? -1,
      className: "whitespace-nowrap",
      render: (c) => {
        const exp = c.business_impact?.estimated_total_exposure;
        return exp != null ? (
          <div className="whitespace-nowrap">
            <div className="font-semibold text-foreground tabular-nums-data">
              {c.currency_symbol || currencySymbol}
              {Number(exp).toLocaleString()}
            </div>
            <div className="text-[10px] text-muted-foreground">Est.</div>
          </div>
        ) : (
          <span className="text-xs text-muted-foreground">N/A</span>
        );
      },
    },
    {
      key: "status",
      header: "Status",
      render: (c) => (
        <div className="space-y-1 max-w-[140px]">
          <StatusBadge status={c.status} />
          <div className="text-[11px] text-muted-foreground truncate">
            {c.owner_name || c.owner_role}
          </div>
        </div>
      ),
    },
    {
      key: "action",
      header: "",
      align: "right",
      className: "whitespace-nowrap",
      render: (c) => (
        <Button
          size="sm"
          variant="ghost"
          className="px-2"
          onClick={(e) => {
            e.stopPropagation();
            onSelectCase(c.id);
          }}
        >
          Open <ArrowRight className="w-3.5 h-3.5" />
        </Button>
      ),
    },
  ];

  return (
    <Card className="overflow-hidden">
      <CardHeader className="border-b border-border/80">
        <div>
          <div className="flex items-center gap-2">
            <CardTitle>Priority Operational Incidents</CardTitle>
            <DataSourceIndicator kind="estimated" />
          </div>
          <CardDescription className="mt-0.5">
            Ranked by deterministic safety priority, production loss, order urgency, downtime, cost, and signal confidence.
          </CardDescription>
        </div>
        <Button size="sm" variant="outline" onClick={onOpenWorkspace}>
          All Cases <ArrowRight className="w-3.5 h-3.5" />
        </Button>
      </CardHeader>

      {/* Desktop / Tablet Table */}
      <div className="hidden md:block">
        <DataTable
          columns={columns}
          rows={cases.slice(0, 8)}
          rowKey={(c) => c.id}
          onRowClick={(c) => onSelectCase(c.id)}
          caption="Prioritized operational incidents"
          emptyState={
            <div className="p-5">
              <EmptyState
                title="No active disruptions"
                description="All monitored plant domains are operating within configured thresholds. Use Incident Workspace or Replay & Config to simulate an operational event."
                action={
                  <Button size="sm" variant="outline" onClick={onOpenWorkspace}>
                    Open Incident Workspace
                  </Button>
                }
              />
            </div>
          }
        />
      </div>

      {/* Mobile Compact Cards */}
      <div className="md:hidden p-3 space-y-2.5">
        {cases.length === 0 ? (
          <EmptyState
            title="No active disruptions"
            description="All monitored domains are within configured thresholds."
          />
        ) : (
          cases.slice(0, 6).map((c) => (
            <OperationalCaseRow
              key={c.id}
              item={c}
              currencySymbol={currencySymbol}
              onSelect={onSelectCase}
            />
          ))
        )}
      </div>
    </Card>
  );
}

export function DecisionQueue({
  approvals,
  actions,
  cases,
  currentRole,
  canApprove,
  canExecuteActions,
  onInspectCase,
  onOpenActionQueue,
  onAcknowledgeCase,
  busyCaseId,
}: {
  approvals: any[];
  actions: any[];
  cases: any[];
  currentRole: string;
  canApprove: boolean;
  canExecuteActions: boolean;
  onInspectCase: (caseId: string) => void;
  onOpenActionQueue: () => void;
  onAcknowledgeCase?: (caseId: string) => void;
  busyCaseId?: string | null;
}) {
  const unackedCases = (cases || []).filter(
    (c) => c.status !== "Closed" && c.ack_status === "Pending"
  );
  const openActions = (actions || []).filter((a) =>
    ["Assigned", "In Progress", "Pending Approval"].includes(a.status)
  );
  const totalCount = (approvals?.length || 0) + unackedCases.length + openActions.length;

  return (
    <Card className="overflow-hidden">
      <CardHeader className="border-b border-border/80">
        <div>
          <div className="flex items-center gap-2">
            <CardTitle>Needs Your Attention</CardTitle>
            {totalCount > 0 && <Badge variant="bad">{totalCount}</Badge>}
          </div>
          <CardDescription className="mt-0.5">
            Restricted approvals, SLA acknowledgements, and active work orders gated by role policy.
          </CardDescription>
        </div>
        <Button size="sm" variant="outline" onClick={onOpenActionQueue}>
          Queue
        </Button>
      </CardHeader>
      <CardContent className="pt-4 space-y-3">
        {totalCount === 0 ? (
          <EmptyState
            title="Decision queue clear"
            description="No pending human approvals, unacknowledged incidents, or overdue work actions."
          />
        ) : (
          <>
            {(approvals || []).slice(0, 2).map((ap) => {
              const uniqueRoles = Array.from(new Set<string>(ap.required_roles || []));
              const roleAllowed =
                canApprove &&
                (!uniqueRoles.length || uniqueRoles.includes(currentRole));
              return (
                <div
                  key={ap.id}
                  className={cn(
                    "rounded-xl border p-3 space-y-2 transition-colors",
                    ap.overdue ? "border-critical/40 bg-critical-bg/35" : "border-ai/30 bg-panel"
                  )}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-mono text-xs font-bold text-primary whitespace-nowrap">{ap.case_code}</span>
                    <ApprovalStatus
                      status="Pending Approval"
                      level={ap.level}
                      overdue={ap.overdue}
                    />
                  </div>
                  <div className="text-xs font-semibold text-foreground leading-snug">
                    {ap.action_scope}
                  </div>
                  <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-muted-foreground">
                    <span>
                      Deadline: {ap.remaining_s != null ? fmtDuration(ap.remaining_s) : "—"}
                    </span>
                    <span>Required: {uniqueRoles.join(" / ") || "Authorized lead"}</span>
                  </div>
                  {roleAllowed ? (
                    <Button
                      size="sm"
                      variant="default"
                      className="w-full"
                      onClick={() => onInspectCase(ap.case_id)}
                    >
                      Review &amp; Decide <ArrowRight className="w-3.5 h-3.5" />
                    </Button>
                  ) : (
                    <div className="flex flex-col gap-1.5">
                      <PermissionDenied
                        actionLabel="approval"
                        requiredRoles={uniqueRoles}
                      />
                      <Button
                        size="sm"
                        variant="outline"
                        className="w-full"
                        onClick={() => onInspectCase(ap.case_id)}
                      >
                        Inspect Case Details
                      </Button>
                    </div>
                  )}
                </div>
              );
            })}

            {unackedCases.slice(0, 2).map((c) => (
              <div
                key={`ack-${c.id}`}
                className="rounded-xl border border-warning/35 bg-warning-bg/35 p-3 space-y-2"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="font-mono text-xs font-bold text-primary whitespace-nowrap">{c.case_code}</span>
                  <SeverityBadge severity={c.severity} />
                </div>
                <div className="text-xs font-semibold text-foreground leading-snug">
                  Acknowledge incident owner assignment: {c.title}
                </div>
                <div className="text-[11px] text-muted-foreground flex justify-between gap-2">
                  <span>Owner: {c.owner_role}</span>
                  <span>Ack due: {c.ack_due_local ? c.ack_due_local.slice(11, 19) : "—"}</span>
                </div>
                <div className="flex items-center gap-2">
                  {onAcknowledgeCase && (
                    <Button
                      size="sm"
                      variant="warning"
                      className="flex-1"
                      disabled={busyCaseId === c.id}
                      onClick={() => onAcknowledgeCase(c.id)}
                    >
                      {busyCaseId === c.id ? "Acknowledging…" : "Acknowledge"}
                    </Button>
                  )}
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={() => onInspectCase(c.id)}
                  >
                    Open
                  </Button>
                </div>
              </div>
            ))}

            {openActions.slice(0, 2).map((a) => (
              <div
                key={a.id}
                className="rounded-xl border border-border bg-surface p-3 space-y-1.5"
              >
                <div className="flex items-center justify-between gap-2">
                  <DomainIndicator domain={a.domain} compact />
                  <StatusBadge status={a.status} />
                </div>
                <div className="text-xs font-semibold text-foreground leading-snug">
                  {a.action_code} · {a.title}
                </div>
                <div className="flex items-center justify-between gap-2 text-[11px] text-muted-foreground">
                  <span>Owner: {a.owner_role}</span>
                  <span className="tabular-nums-data">
                    {a.remaining_s != null ? `Due ${fmtDuration(a.remaining_s)}` : "No timer"}
                  </span>
                </div>
                <div className="pt-1 flex items-center justify-between gap-2">
                  {!canExecuteActions && (
                    <span className="text-[11px] text-muted-foreground">View only</span>
                  )}
                  <Button
                    size="sm"
                    variant="ghost"
                    className="ml-auto"
                    onClick={() => onInspectCase(a.case_id)}
                  >
                    Inspect <ArrowRight className="w-3 h-3" />
                  </Button>
                </div>
              </div>
            ))}

            {totalCount > 6 && (
              <Button
                size="sm"
                variant="outline"
                className="w-full"
                onClick={onOpenActionQueue}
              >
                View all {totalCount} items in Action Queue <ArrowRight className="w-3.5 h-3.5" />
              </Button>
            )}
          </>
        )}
      </CardContent>
    </Card>
  );
}
