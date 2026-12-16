import React, { useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  AlertTriangle,
  ArrowRight,
  Cpu,
  Radio,
  ShieldCheck,
} from "lucide-react";
import { usePlant } from "@/context/PlantContext";
import { api } from "@/lib/api";
import { fmtDuration, fmtLocalTime } from "@/lib/utils";
import { Card, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  PageContainer,
  PageHeader,
  ResponsiveGrid,
} from "@/components/layout/PageLayout";
import {
  DataSourceIndicator,
  MetricCard,
  MetricGrid,
  StatusBadge,
} from "@/components/data/DataDisplay";
import {
  ErrorState,
  LoadingSkeleton,
  UnavailableData,
} from "@/components/data/States";
import {
  DataQualityBanner,
  DecisionQueue,
  PriorityIncidentTable,
} from "@/components/manufacturing/OperationalComponents";
import {
  DemandSeriesBar,
  DomainHealthItem,
  DomainHealthPanel,
  EnergyDemandChart,
} from "@/components/manufacturing/IntelligencePanels";

interface OverviewExtras {
  energy: any | null;
  workforce: any | null;
  queue: any | null;
  ehs: any | null;
  permits: any | null;
  dailyReport: any | null;
  config: any | null;
  readiness: any | null;
}

const EMPTY_EXTRAS: OverviewExtras = {
  energy: null,
  workforce: null,
  queue: null,
  ehs: null,
  permits: null,
  dailyReport: null,
  config: null,
  readiness: null,
};

export default function OperationsBoardPage() {
  const { board, loading, error, role, plantId, currencySymbol, refresh, showToast } = usePlant();
  const navigate = useNavigate();

  const [extras, setExtras] = useState<OverviewExtras>(EMPTY_EXTRAS);
  const [extrasLoading, setExtrasLoading] = useState(true);
  const [injecting, setInjecting] = useState(false);
  const [ackBusyCaseId, setAckBusyCaseId] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    const sig = controller.signal;
    setExtrasLoading(true);

    const safe = <T,>(p: Promise<T>): Promise<T | null> => p.catch(() => null);

    Promise.all([
      safe(api.energyOverview(role, plantId, sig)),
      safe(api.workforceOverview(null, role, plantId, sig)),
      safe(api.actionQueue(role, plantId, sig)),
      safe(api.ehsIncidents(role, plantId, sig)),
      safe(api.ehsPermits(role, plantId, sig)),
      safe(api.dailyProductionReport(role, plantId, sig)),
      safe(api.getConfig(role, plantId, sig)),
      safe(api.dataReadiness(role, plantId, sig)),
    ]).then(([energy, workforce, queue, ehs, permits, dailyReport, config, readiness]) => {
      if (sig.aborted) return;
      setExtras({
        energy,
        workforce,
        queue,
        ehs,
        permits,
        dailyReport,
        config,
        readiness,
      });
      setExtrasLoading(false);
    });

    return () => {
      controller.abort();
    };
  }, [role, plantId, board?.simulation?.sim_time_utc, board?.cases?.length, board?.kpis?.open_cases]);

  const kpis = board?.kpis || {};
  const vs = board?.value_summary || {};
  const lines = board?.lines || [];
  const assets = board?.assets || [];
  const cases = board?.cases || [];
  const signals = board?.signals || [];
  const qualityEvents = board?.quality_events || [];
  const rolePerm = useMemo(
    () => (board?.roles || []).find((r: any) => r.role === role),
    [board?.roles, role]
  );
  const canApprove = Boolean(rolePerm?.can_approve);
  const canExecuteActions = Boolean(rolePerm?.can_execute_actions);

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

  const handleAckCase = async (caseId: string) => {
    setAckBusyCaseId(caseId);
    try {
      await api.ackCase(caseId, role, plantId);
      await refresh();
      showToast("Incident acknowledged");
    } catch (e: any) {
      showToast(`Acknowledge blocked: ${e.message}`);
    } finally {
      setAckBusyCaseId(null);
    }
  };

  // Shift context & operational posture
  const openCases = cases.filter((c: any) => c.status !== "Closed");
  const criticalCases = openCases.filter((c: any) => c.severity === "Critical").length;
  const escalatedCases = openCases.filter((c: any) => c.escalated).length;
  const stoppedLines = lines.filter((l: any) => l.status === "stopped").length;
  const degradedLines = lines.filter((l: any) => l.status === "degraded").length;
  const runningLines = lines.filter((l: any) => l.status === "running").length;

  const targetShiftId = extras.workforce?.target_shift;
  const shiftObj = (extras.workforce?.shifts || []).find((s: any) => s.id === targetShiftId);
  const shiftLabel = shiftObj ? `${shiftObj.name} (${shiftObj.label})` : targetShiftId || "Current Shift";

  const shiftPosture =
    criticalCases > 0 || stoppedLines > 0
      ? "Critical"
      : openCases.length > 0 || degradedLines > 0 || (kpis.stale_or_bad_signals ?? 0) > 0
      ? "Degraded"
      : "Healthy";

  // KPI 1: Production attainment (strictly from dailyReport or explicit unavailable)
  const dailyReport = extras.dailyReport;
  const attainmentPct =
    dailyReport?.actual_units != null && dailyReport?.target_units > 0
      ? Math.round((dailyReport.actual_units / dailyReport.target_units) * 100)
      : null;

  // KPI 4: Qualified workforce coverage
  const staffingRows = extras.workforce?.staffing || [];
  const totalReqCrew = staffingRows.reduce((acc: number, s: any) => acc + (s.required || 0), 0);
  const totalPresentCrew = staffingRows.reduce((acc: number, s: any) => acc + (s.present || 0), 0);
  const totalCrewGap = staffingRows.reduce((acc: number, s: any) => acc + (s.gap || 0), 0);
  const workforceCoveragePct =
    staffingRows.length > 0 && totalReqCrew > 0
      ? Math.round((totalPresentCrew / totalReqCrew) * 100)
      : null;

  // Demand limit from configured plant thresholds (never invented)
  const demandLimitThreshold = (extras.config?.thresholds || []).find(
    (t: any) => t.key === "optimization_demand_limit_kw"
  );
  const configuredDemandLimitKw =
    demandLimitThreshold?.value_num != null ? Number(demandLimitThreshold.value_num) : null;

  // Line power series with explicit missing/stale signal detection
  const demandBars: DemandSeriesBar[] = useMemo(() => {
    const secMap = new Map<string, any>(
      (extras.energy?.line_sec || []).map((row: any) => [row.line_id, row])
    );
    return lines.map((line: any) => {
      const secRow = secMap.get(line.id);
      const linePowerSignal = signals.find(
        (s: any) => s.metric_key === "kw" && (s.asset_id === line.id || s.sensor_id?.includes(line.short_code))
      );
      const qFlag = linePowerSignal?.quality_flag || "good";
      const kwVal =
        qFlag === "missing" || qFlag === "stale"
          ? null
          : secRow?.current_kw ?? line.current_kw ?? null;
      return {
        id: line.id,
        label: line.short_code || line.id,
        kw: kwVal != null ? Number(kwVal) : null,
        qualityFlag: kwVal == null && qFlag === "good" ? "missing" : qFlag,
        status: line.status,
        driftPct: secRow?.drift_pct ?? null,
      };
    });
  }, [lines, extras.energy?.line_sec, signals]);

  const totalLineKw = useMemo(() => {
    const valid = demandBars.map((b) => b.kw).filter((v): v is number => v != null);
    if (valid.length === 0) return null;
    return valid.reduce((a, b) => a + b, 0);
  }, [demandBars]);

  // Domain Health Panel items derived from live API responses
  const domainHealthItems: DomainHealthItem[] = useMemo(() => {
    const lineSec = extras.energy?.line_sec || [];
    const driftCount = lineSec.filter((l: any) => l.drift_pct != null && Math.abs(l.drift_pct) >= 10).length;
    const pendingMv = (extras.energy?.mv_records || []).filter((m: any) => m.status === "Pending").length;
    const abnormalAssets = assets.filter((a: any) => a.state !== "normal").length;
    const openEhs = (extras.ehs?.incidents || []).filter((e: any) => !e.hazard_cleared).length;
    const activePermits = (extras.permits?.permits || []).filter((p: any) => p.status === "active").length;

    return [
      {
        key: "production",
        title: "Production & Quality",
        status: stoppedLines > 0 ? "Stopped" : degradedLines > 0 ? "Degraded" : "Healthy",
        metric: `${runningLines}/${lines.length || 0} Running`,
        detail:
          stoppedLines > 0
            ? `${stoppedLines} line stopped · ${kpis.output_loss_uph ?? 0} u/h exposed`
            : `${lines.length} lines monitored · ${dailyReport?.bottleneck_lines?.length ?? 0} bottlenecks`,
        route: "/incidents",
      },
      {
        key: "utilities",
        title: "Utilities & Equipment",
        status:
          abnormalAssets > 0 || (kpis.stale_or_bad_signals ?? 0) > 0
            ? criticalCases > 0
              ? "Critical"
              : "Degraded"
            : "Healthy",
        metric: `${assets.length - abnormalAssets}/${assets.length || 0} Normal`,
        detail:
          (kpis.stale_or_bad_signals ?? 0) > 0
            ? `${kpis.stale_or_bad_signals} stale/bad signal(s) blocking recovery`
            : `${abnormalAssets} abnormal asset(s) across zones`,
        route: "/recovery",
      },
      {
        key: "energy",
        title: "Energy & M&V",
        status: driftCount > 0 ? "Degraded" : pendingMv > 0 ? "Pending" : "Healthy",
        metric: vs.factory_sec_kwh_per_unit != null ? `${vs.factory_sec_kwh_per_unit} kWh/u` : "N/A",
        detail:
          extras.energy?.current_tariff?.name
            ? `${extras.energy.current_tariff.name} tariff · ${pendingMv} M&V pending`
            : "Tariff telemetry status",
        route: "/energy",
      },
      {
        key: "workforce",
        title: "Workforce Coverage",
        status:
          workforceCoveragePct == null
            ? "Pending"
            : totalCrewGap > 0
            ? "Degraded"
            : "Healthy",
        metric: workforceCoveragePct != null ? `${workforceCoveragePct}% Covered` : "Unavailable",
        detail:
          workforceCoveragePct != null
            ? `${totalPresentCrew}/${totalReqCrew} on ${shiftLabel} · ${totalCrewGap} gap`
            : "Shift staffing telemetry loading or unavailable",
        route: "/workforce",
      },
      {
        key: "ehs",
        title: "EHS & Permits",
        status: openEhs > 0 ? "Critical" : "Healthy",
        metric: `${openEhs} Open Hazard${openEhs === 1 ? "" : "s"}`,
        detail: `${activePermits} active LOTO/work permit(s) · advisory only`,
        route: "/ehs",
      },
    ];
  }, [
    extras,
    assets,
    lines.length,
    runningLines,
    stoppedLines,
    degradedLines,
    criticalCases,
    kpis.output_loss_uph,
    kpis.stale_or_bad_signals,
    vs.factory_sec_kwh_per_unit,
    dailyReport?.bottleneck_lines?.length,
    workforceCoveragePct,
    totalPresentCrew,
    totalReqCrew,
    totalCrewGap,
    shiftLabel,
  ]);

  if (loading && !board) {
    return (
      <PageContainer>
        <LoadingSkeleton rows={5} />
      </PageContainer>
    );
  }

  if (error && !board) {
    return (
      <PageContainer>
        <ErrorState message={error} onRetry={refresh} />
      </PageContainer>
    );
  }

  return (
    <PageContainer>
      <PageHeader
        meta={
          <>
            <DataSourceIndicator kind={board?.plant?.is_synthetic === false ? "live" : "synthetic"} />
            <Badge variant="info">
              <ShieldCheck className="w-3 h-3" aria-hidden="true" />
              Advisory Only · No Direct PLC / SCADA Writes
            </Badge>
          </>
        }
        title={`Operations Overview · ${board?.plant?.short_name || plantId}`}
        subtitle={`${board?.plant?.manufacturing_type || "Manufacturing Operations"} · Plant clock ${fmtLocalTime(board?.simulation?.sim_time_local)} (${board?.plant?.timezone || "UTC"})`}
        actions={
          board?.plant?.is_synthetic !== false ? (
            <div
              className="inline-flex flex-wrap items-center gap-1.5 rounded-xl border border-border bg-panel px-2 py-1.5"
              aria-label="Synthetic Demo Controls"
            >
              <span className="text-[11px] font-semibold text-muted-foreground px-1">
                Demo Injection:
              </span>
              <Button
                size="sm"
                variant="destructive"
                disabled={injecting}
                onClick={() => injectCompressorFault("good")}
              >
                <AlertTriangle className="w-3.5 h-3.5" />
                Drop 4.55 bar
              </Button>
              <Button
                size="sm"
                variant="warning"
                disabled={injecting}
                onClick={() => injectCompressorFault("stale")}
              >
                <Radio className="w-3.5 h-3.5" />
                Stale Signal
              </Button>
            </div>
          ) : undefined
        }
      />

      {/* Section A — Shift Overview Panel */}
      <Card className="p-4 sm:p-5 bg-panel/75">
        <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-4">
          <div className="space-y-1.5">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                Shift Overview
              </span>
              <StatusBadge status={shiftPosture} />
              <Badge variant="default">{shiftLabel}</Badge>
            </div>
            <p className="text-[13px] text-foreground leading-relaxed">
              {openCases.length === 0
                ? `All ${lines.length} production lines are within configured limits with zero active disruption cases.`
                : `${openCases.length} active operational case${openCases.length > 1 ? "s" : ""} across ${stoppedLines} stopped and ${degradedLines} degraded line(s). Estimated open exposure: ${currencySymbol}${Number(vs.open_risk_exposure ?? 0).toLocaleString()}.`}
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-3 shrink-0">
            <div className="rounded-xl border border-border bg-surface px-3.5 py-2 text-xs">
              <div className="text-[11px] text-muted-foreground">Open Risk (Est.)</div>
              <div className="font-bold text-sm text-critical tabular-nums-data">
                {vs.open_risk_exposure != null
                  ? `${currencySymbol}${Number(vs.open_risk_exposure).toLocaleString()}`
                  : "Unavailable"}
              </div>
            </div>
            <div className="rounded-xl border border-border bg-surface px-3.5 py-2 text-xs">
              <div className="text-[11px] text-muted-foreground">M&amp;V Verified Savings</div>
              <div className="font-bold text-sm text-success tabular-nums-data">
                {kpis.verified_savings_kwh ?? 0} kWh ({currencySymbol}
                {Number(kpis.verified_savings ?? 0).toLocaleString()})
              </div>
            </div>
            <div className="rounded-xl border border-border bg-surface px-3.5 py-2 text-xs">
              <div className="text-[11px] text-muted-foreground">Avg MTTA / MTTR</div>
              <div className="font-bold text-sm text-foreground tabular-nums-data">
                {vs.mtta_seconds != null ? fmtDuration(vs.mtta_seconds) : "—"} /{" "}
                {vs.mttr_seconds != null ? fmtDuration(vs.mttr_seconds) : "—"}
              </div>
            </div>
            <Button size="sm" variant="outline" onClick={() => navigate("/handover")}>
              <Cpu className="w-3.5 h-3.5" /> Shift Handover <ArrowRight className="w-3.5 h-3.5" />
            </Button>
          </div>
        </div>
      </Card>

      {/* Telemetry Data Quality Warning Banner */}
      <DataQualityBanner
        qualityEvents={qualityEvents}
        staleCount={kpis.stale_or_bad_signals ?? 0}
        onInspect={() => navigate("/recovery")}
      />

      {/* Section B — 4 Equal-Width KPI Cards */}
      <MetricGrid>
        <MetricCard
          domain="production"
          title="Production Attainment"
          sourceTag={
            dailyReport?.actual_units_basis === "interval_counter" ? (
              <DataSourceIndicator kind="verified" />
            ) : dailyReport?.actual_units != null ? (
              <DataSourceIndicator kind="estimated" />
            ) : undefined
          }
          value={
            extrasLoading && !dailyReport ? (
              "Loading…"
            ) : attainmentPct != null ? (
              `${attainmentPct}%`
            ) : (
              <UnavailableData label="Unavailable" />
            )
          }
          statusTone={
            attainmentPct == null
              ? "neutral"
              : attainmentPct >= 95
              ? "ok"
              : attainmentPct >= 80
              ? "warn"
              : "bad"
          }
          subtext={
            dailyReport?.actual_units != null
              ? `${Number(dailyReport.actual_units).toLocaleString()} / ${Number(dailyReport.target_units).toLocaleString()} units (${dailyReport.actual_units_basis})`
              : "Shift interval unit counters unavailable; cumulative lifetime order totals are not treated as shift attainment."
          }
          statusLabel={`${runningLines}/${lines.length} lines running · ${kpis.output_loss_uph ?? 0} u/h exposed`}
          onClick={() => navigate("/incidents")}
        />

        <MetricCard
          domain="utilities"
          title="Active Incidents"
          value={kpis.open_cases ?? 0}
          statusTone={criticalCases > 0 ? "bad" : openCases.length > 0 ? "warn" : "ok"}
          subtext={
            openCases.length > 0
              ? `${criticalCases} critical · ${escalatedCases} SLA escalated`
              : "Zero open cross-domain disruptions"
          }
          statusLabel={`${kpis.active_alarms ?? 0} active alarm(s) · ${kpis.duplicates_suppressed ?? 0} deduped`}
          onClick={() => navigate("/incidents")}
        />

        <MetricCard
          domain="energy"
          title="Energy Intensity"
          sourceTag={
            kpis.pending_estimated_kwh ? <DataSourceIndicator kind="estimated" /> : undefined
          }
          value={
            vs.factory_sec_kwh_per_unit != null ? (
              `${vs.factory_sec_kwh_per_unit} kWh/u`
            ) : (
              <UnavailableData label="Unavailable" />
            )
          }
          statusTone={vs.factory_sec_kwh_per_unit != null ? "ai" : "neutral"}
          subtext={
            vs.energy_cost_per_unit != null
              ? `${currencySymbol}${vs.energy_cost_per_unit}/unit · ${kpis.pending_estimated_kwh ?? 0} kWh pending M&V`
              : "Pending M&V savings remain separate from verified outcomes"
          }
          statusLabel={`${kpis.verified_savings_kwh ?? 0} kWh M&V verified`}
          onClick={() => navigate("/energy")}
        />

        <MetricCard
          domain="workforce"
          title="Qualified Workforce Coverage"
          value={
            extrasLoading && !extras.workforce ? (
              "Loading…"
            ) : workforceCoveragePct != null ? (
              `${workforceCoveragePct}%`
            ) : (
              <UnavailableData label="Unavailable" />
            )
          }
          statusTone={
            workforceCoveragePct == null
              ? "neutral"
              : totalCrewGap > 0
              ? "warn"
              : "ok"
          }
          subtext={
            workforceCoveragePct != null
              ? `${totalPresentCrew} present of ${totalReqCrew} required (${totalCrewGap} gap on ${targetShiftId || "shift"})`
              : "Shift coverage requirements unavailable from current roster view"
          }
          statusLabel={
            extras.workforce?.workforce_risk?.risk_level
              ? `Staffing risk: ${extras.workforce.workforce_risk.risk_level}`
              : "Deterministic eligibility active"
          }
          onClick={() => navigate("/workforce")}
        />
      </MetricGrid>

      {/* Section C — Primary Split Row: Priority Incidents (65%) + Needs Your Attention (35%) */}
      <ResponsiveGrid cols="split-65-35">
        <div className="xl:col-span-8 min-w-0">
          <PriorityIncidentTable
            cases={cases}
            currencySymbol={currencySymbol}
            onSelectCase={(caseId) => navigate(`/incidents/${caseId}`)}
            onOpenWorkspace={() => navigate("/incidents")}
          />
        </div>
        <div className="xl:col-span-4 min-w-0">
          <DecisionQueue
            approvals={extras.queue?.pending_approvals || []}
            actions={extras.queue?.actions || []}
            cases={cases}
            currentRole={role}
            canApprove={canApprove}
            canExecuteActions={canExecuteActions}
            onInspectCase={(caseId) => navigate(`/incidents/${caseId}`)}
            onOpenActionQueue={() => navigate("/actions")}
            onAcknowledgeCase={handleAckCase}
            busyCaseId={ackBusyCaseId}
          />
        </div>
      </ResponsiveGrid>

      {/* Section D — Secondary Row: Energy Demand Chart + Plant Health Panel */}
      <ResponsiveGrid cols="2">
        <EnergyDemandChart
          bars={demandBars}
          totalKw={totalLineKw}
          demandLimitKw={configuredDemandLimitKw}
          tariffName={extras.energy?.current_tariff?.name}
          tariffRate={extras.energy?.current_tariff?.rate_per_kwh}
          currencySymbol={currencySymbol}
          onOpenEnergy={() => navigate("/energy")}
        />

        <DomainHealthPanel
          items={domainHealthItems}
          onNavigate={(route) => navigate(route)}
        />
      </ResponsiveGrid>
    </PageContainer>
  );
}
