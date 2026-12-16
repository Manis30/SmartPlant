import React from "react";
import { ArrowRight, Flame, Info, Users, Wrench, Zap, Cpu } from "lucide-react";
import { cn } from "@/lib/utils";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { DataSourceIndicator, StatusBadge } from "@/components/data/DataDisplay";
import { UnavailableData } from "@/components/data/States";

export interface DemandSeriesBar {
  id: string;
  label: string;
  kw: number | null;
  qualityFlag: string;
  status: string;
  driftPct?: number | null;
}

export function EnergyDemandChart({
  bars,
  totalKw,
  demandLimitKw,
  tariffName,
  tariffRate,
  currencySymbol,
  onOpenEnergy,
}: {
  bars: DemandSeriesBar[];
  totalKw: number | null;
  demandLimitKw: number | null;
  tariffName?: string | null;
  tariffRate?: number | null;
  currencySymbol: string;
  onOpenEnergy: () => void;
}) {
  const validValues = bars.map((b) => b.kw).filter((v): v is number => v != null && Number.isFinite(v));
  const hasAny = validValues.length > 0;
  const maxVal = Math.max(
    10,
    ...(validValues.length ? validValues : [0]),
    demandLimitKw != null ? demandLimitKw : 0
  );

  const chartHeight = 160;
  const chartWidth = Math.max(340, bars.length * 92);
  const padTop = 18;
  const padBottom = 34;
  const plotHeight = chartHeight - padTop - padBottom;

  const limitY =
    demandLimitKw != null
      ? padTop + plotHeight * (1 - Math.min(1, demandLimitKw / (maxVal * 1.1)))
      : null;

  return (
    <Card>
      <CardHeader className="border-b border-border/80 flex-wrap">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="inline-flex items-center gap-2 min-w-0">
              <span className="h-2.5 w-2.5 rounded-full bg-domain-energy shrink-0" aria-hidden="true" />
              <CardTitle>Energy Demand &amp; Line Load Snapshot</CardTitle>
            </span>
            <DataSourceIndicator kind="estimated" />
          </div>
          <CardDescription className="mt-0.5">
            Current line draw in kW from plant telemetry; missing or stale readings appear as explicit gaps rather than smoothed estimates.
          </CardDescription>
        </div>
        <Button size="sm" variant="outline" onClick={onOpenEnergy} className="shrink-0">
          Energy M&amp;V <ArrowRight className="w-3.5 h-3.5" />
        </Button>
      </CardHeader>
      <CardContent className="pt-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
          <div className="flex flex-wrap items-center gap-3">
            <div>
              <span className="text-muted-foreground">Active Plant Load: </span>
              <span className="font-bold text-foreground tabular-nums-data">
                {totalKw != null ? `${totalKw.toFixed(1)} kW` : "Unavailable"}
              </span>
            </div>
            {tariffName && tariffRate != null ? (
              <Badge variant="purple" className="tabular-nums-data">
                Tariff: {tariffName} ({currencySymbol}
                {tariffRate}/kWh)
              </Badge>
            ) : (
              <Badge variant="default">Tariff rate unavailable</Badge>
            )}
          </div>
          <div>
            {demandLimitKw != null ? (
              <Badge variant="warn" className="tabular-nums-data">
                Configured Demand Cap: {demandLimitKw} kW
              </Badge>
            ) : (
              <span className="text-[11px] text-muted-foreground inline-flex items-center gap-1">
                <Info className="w-3.5 h-3.5" aria-hidden="true" />
                No plant demand limit configured
              </span>
            )}
          </div>
        </div>

        {!hasAny ? (
          <div className="rounded-xl border border-dashed border-border bg-panel/60 p-6">
            <UnavailableData
              label="Line power telemetry unavailable"
              reason="No current kW readings available from production line meters for this plant."
            />
          </div>
        ) : (
          <div className="overflow-x-auto">
            <svg
              viewBox={`0 0 ${chartWidth} ${chartHeight}`}
              className="w-full h-44 min-w-[320px]"
              role="img"
              aria-label="Current electrical load in kilowatts by production line"
            >
              {/* Horizontal grid lines */}
              {[0, 0.25, 0.5, 0.75, 1].map((t) => {
                const y = padTop + plotHeight * t;
                return (
                  <line
                    key={t}
                    x1={12}
                    x2={chartWidth - 12}
                    y1={y}
                    y2={y}
                    className="stroke-chart-grid"
                    strokeWidth="1"
                    strokeDasharray={t === 1 ? undefined : "3 3"}
                  />
                );
              })}

              {/* Configured Demand Limit Line (only when backend config returns it) */}
              {limitY != null && (
                <g>
                  <line
                    x1={12}
                    x2={chartWidth - 12}
                    y1={limitY}
                    y2={limitY}
                    className="stroke-warning"
                    strokeWidth="1.5"
                    strokeDasharray="6 4"
                  />
                  <text
                    x={chartWidth - 16}
                    y={Math.max(12, limitY - 5)}
                    textAnchor="end"
                    className="fill-warning text-[10px] font-semibold tabular-nums-data"
                  >
                    Cap {demandLimitKw} kW
                  </text>
                </g>
              )}

              {/* Bars or explicit missing/stale gaps */}
              {bars.map((bar, idx) => {
                const slotW = (chartWidth - 24) / Math.max(1, bars.length);
                const xCenter = 12 + slotW * idx + slotW / 2;
                const barW = Math.min(44, Math.max(22, slotW * 0.52));
                const isGap = bar.kw == null || bar.qualityFlag === "missing" || bar.qualityFlag === "stale";

                if (isGap) {
                  return (
                    <g key={bar.id}>
                      <rect
                        x={xCenter - barW / 2}
                        y={padTop + 14}
                        width={barW}
                        height={plotHeight - 14}
                        rx={6}
                        fill="none"
                        className="stroke-warning"
                        strokeWidth="1.5"
                        strokeDasharray="4 3"
                      />
                      <text
                        x={xCenter}
                        y={padTop + plotHeight / 2 + 4}
                        textAnchor="middle"
                        className="fill-warning text-[10px] font-semibold"
                      >
                        {bar.qualityFlag === "stale" ? "STALE" : "GAP"}
                      </text>
                      <text
                        x={xCenter}
                        y={chartHeight - 12}
                        textAnchor="middle"
                        className="fill-muted-foreground text-[11px] font-semibold"
                      >
                        {bar.label}
                      </text>
                    </g>
                  );
                }

                const ratio = Math.min(1, Math.max(0.04, (bar.kw || 0) / (maxVal * 1.1)));
                const barH = plotHeight * ratio;
                const y = padTop + (plotHeight - barH);
                const overLimit = demandLimitKw != null && (bar.kw || 0) > demandLimitKw;
                const barFillClass = overLimit
                  ? "fill-critical"
                  : bar.status === "stopped"
                  ? "fill-muted-foreground/45"
                  : "fill-chart-series-2";

                return (
                  <g key={bar.id}>
                    <rect
                      x={xCenter - barW / 2}
                      y={y}
                      width={barW}
                      height={barH}
                      rx={6}
                      className={barFillClass}
                    />
                    <text
                      x={xCenter}
                      y={Math.max(12, y - 5)}
                      textAnchor="middle"
                      className="fill-foreground text-[10px] font-semibold tabular-nums-data"
                    >
                      {Math.round(bar.kw || 0)} kW
                    </text>
                    <text
                      x={xCenter}
                      y={chartHeight - 12}
                      textAnchor="middle"
                      className="fill-muted-foreground text-[11px] font-semibold"
                    >
                      {bar.label}
                    </text>
                  </g>
                );
              })}
            </svg>
          </div>
        )}

        <p className="text-[11px] text-muted-foreground leading-relaxed">
          Interval historian demand curves (15-min rolling window) require a customer sub-meter historian integration; current view plots live/synthetic line snapshot draw.
        </p>
      </CardContent>
    </Card>
  );
}

export interface DomainHealthItem {
  key: "energy" | "utilities" | "workforce" | "ehs" | "production";
  title: string;
  status: string;
  metric: string;
  detail: string;
  route: string;
}

export function DomainHealthPanel({
  items,
  onNavigate,
}: {
  items: DomainHealthItem[];
  onNavigate: (route: string) => void;
}) {
  const iconMap = {
    energy: { icon: Zap, bar: "bg-domain-energy", text: "text-domain-energy" },
    utilities: { icon: Wrench, bar: "bg-domain-utilities", text: "text-domain-utilities" },
    workforce: { icon: Users, bar: "bg-domain-workforce", text: "text-domain-workforce" },
    ehs: { icon: Flame, bar: "bg-domain-ehs", text: "text-domain-ehs" },
    production: { icon: Cpu, bar: "bg-domain-production", text: "text-domain-production" },
  };

  return (
    <Card>
      <CardHeader className="border-b border-border/80">
        <div>
          <CardTitle>Plant Health Across Domains</CardTitle>
          <CardDescription className="mt-0.5">
            Live readiness across all five operational pillars with drill-down to domain workspaces.
          </CardDescription>
        </div>
      </CardHeader>
      <CardContent className="pt-4 space-y-2.5">
        {items.map((item) => {
          const meta = iconMap[item.key];
          const Icon = meta.icon;
          return (
            <button
              key={item.key}
              type="button"
              onClick={() => onNavigate(item.route)}
              className="w-full text-left rounded-xl border border-border bg-panel/60 hover:bg-hover/80 hover:border-primary/35 p-3 transition-colors flex flex-col sm:flex-row sm:items-center justify-between gap-2.5 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <div className="flex items-start gap-2.5 min-w-0 flex-1">
                <span
                  className={cn("mt-1 h-7 w-1 rounded-full shrink-0", meta.bar)}
                  aria-hidden="true"
                />
                <div className="min-w-0 flex-1 space-y-0.5">
                  <div className="flex items-center gap-1.5">
                    <Icon className={cn("w-3.5 h-3.5 shrink-0", meta.text)} aria-hidden="true" />
                    <span className="text-[13px] font-semibold text-foreground">{item.title}</span>
                  </div>
                  <div className="text-[11px] text-muted-foreground leading-snug line-clamp-2">{item.detail}</div>
                </div>
              </div>
              <div className="flex items-center justify-between sm:justify-end gap-2 shrink-0 pl-3.5 sm:pl-0">
                <div className="text-left sm:text-right">
                  <div className="text-xs font-bold text-foreground tabular-nums-data">{item.metric}</div>
                </div>
                <div className="flex items-center gap-1.5">
                  <StatusBadge status={item.status} />
                  <ArrowRight className="w-3.5 h-3.5 text-muted-foreground" aria-hidden="true" />
                </div>
              </div>
            </button>
          );
        })}
      </CardContent>
    </Card>
  );
}
