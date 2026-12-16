import React, { useMemo, useState } from "react";
import {
  Activity,
  AlertCircle,
  AlertTriangle,
  ArrowDown,
  ArrowUp,
  ArrowUpDown,
  CheckCircle2,
  Clock,
  Cpu,
  FileText,
  Flame,
  Info,
  ShieldAlert,
  Sparkles,
  Users,
  Wrench,
  XCircle,
  Zap,
} from "lucide-react";
import { cn, fmtLocalTime } from "@/lib/utils";
import { Badge, severityVariant, statusVariant } from "@/components/ui/badge";
import { Card } from "@/components/ui/card";

export type DomainKey = "energy" | "utilities" | "workforce" | "ehs" | "production";

const DOMAIN_META: Record<
  DomainKey,
  { label: string; dotClass: string; textClass: string; icon: React.ComponentType<{ className?: string }> }
> = {
  energy: {
    label: "Energy",
    dotClass: "bg-domain-energy",
    textClass: "text-domain-energy",
    icon: Zap,
  },
  utilities: {
    label: "Utilities & Equipment",
    dotClass: "bg-domain-utilities",
    textClass: "text-domain-utilities",
    icon: Wrench,
  },
  workforce: {
    label: "Workforce",
    dotClass: "bg-domain-workforce",
    textClass: "text-domain-workforce",
    icon: Users,
  },
  ehs: {
    label: "EHS & Safety",
    dotClass: "bg-domain-ehs",
    textClass: "text-domain-ehs",
    icon: Flame,
  },
  production: {
    label: "Production & Quality",
    dotClass: "bg-domain-production",
    textClass: "text-domain-production",
    icon: Cpu,
  },
};

export function normalizeDomainKey(raw: string): DomainKey {
  const v = (raw || "").toLowerCase();
  if (v.includes("energy")) return "energy";
  if (v.includes("util") || v.includes("maint") || v.includes("equip")) return "utilities";
  if (v.includes("work") || v.includes("staff") || v.includes("hr")) return "workforce";
  if (v.includes("ehs") || v.includes("safe")) return "ehs";
  return "production";
}

export function DomainIndicator({
  domain,
  compact = false,
  className,
}: {
  domain: string;
  compact?: boolean;
  className?: string;
}) {
  const key = normalizeDomainKey(domain);
  const meta = DOMAIN_META[key];
  const Icon = meta.icon;
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1.5 text-[11px] font-medium text-muted-foreground",
        className
      )}
    >
      <span className={cn("h-2 w-2 rounded-full shrink-0", meta.dotClass)} aria-hidden="true" />
      {!compact && <Icon className={cn("w-3 h-3 shrink-0", meta.textClass)} aria-hidden="true" />}
      <span>{compact ? meta.label.split(" ")[0] : meta.label}</span>
    </span>
  );
}

export function SeverityBadge({ severity }: { severity: string }) {
  const variant = severityVariant(severity);
  const Icon =
    variant === "bad"
      ? ShieldAlert
      : variant === "warn"
      ? AlertTriangle
      : variant === "ok"
      ? CheckCircle2
      : Info;
  return (
    <Badge variant={variant}>
      <Icon className="w-3 h-3 shrink-0" aria-hidden="true" />
      <span>{severity}</span>
    </Badge>
  );
}

export function StatusBadge({ status }: { status: string }) {
  const variant = statusVariant(status);
  const Icon =
    variant === "ok"
      ? CheckCircle2
      : variant === "bad"
      ? XCircle
      : variant === "warn"
      ? AlertCircle
      : variant === "purple"
      ? Clock
      : Activity;
  return (
    <Badge variant={variant}>
      <Icon className="w-3 h-3 shrink-0" aria-hidden="true" />
      <span>{status}</span>
    </Badge>
  );
}

export function DataSourceIndicator({
  kind,
  className,
}: {
  kind: "synthetic" | "live" | "estimated" | "verified";
  className?: string;
}) {
  const config = {
    synthetic: {
      label: "Synthetic Demo",
      variant: "purple" as const,
      icon: Sparkles,
    },
    live: {
      label: "Live Read-Only OT",
      variant: "ok" as const,
      icon: Activity,
    },
    estimated: {
      label: "Estimated Basis",
      variant: "warn" as const,
      icon: AlertCircle,
    },
    verified: {
      label: "M&V Verified",
      variant: "ok" as const,
      icon: CheckCircle2,
    },
  }[kind];
  const Icon = config.icon;
  return (
    <Badge variant={config.variant} className={className}>
      <Icon className="w-3 h-3 shrink-0" aria-hidden="true" />
      <span>{config.label}</span>
    </Badge>
  );
}

export function LastUpdatedIndicator({
  timestamp,
  timezone,
  label = "Plant time",
  className,
}: {
  timestamp: string | null | undefined;
  timezone?: string;
  label?: string;
  className?: string;
}) {
  const tzShort = timezone ? timezone.split("/").pop()?.replace(/_/g, " ") : "";
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1.5 text-[11px] font-medium text-muted-foreground tabular-nums-data",
        className
      )}
    >
      <Clock className="w-3 h-3 shrink-0" aria-hidden="true" />
      <span>{label}:</span>
      <span className="font-semibold text-foreground">{fmtLocalTime(timestamp)}</span>
      {tzShort && <span>({tzShort})</span>}
    </span>
  );
}

export function EvidenceReference({
  code,
  label,
  onClick,
}: {
  code: string;
  label?: string;
  onClick?: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={!onClick}
      className={cn(
        "inline-flex items-center gap-1 rounded-md border border-border bg-panel px-2 py-0.5 text-[11px] font-medium text-foreground tabular-nums-data",
        onClick ? "hover:bg-selected hover:border-primary/40 cursor-pointer" : "cursor-default"
      )}
    >
      <FileText className="w-3 h-3 text-primary shrink-0" aria-hidden="true" />
      <span className="font-semibold">{code}</span>
      {label && <span className="text-muted-foreground">· {label}</span>}
    </button>
  );
}

export function MetricCard({
  title,
  value,
  subtext,
  statusLabel,
  statusTone = "neutral",
  domain,
  sourceTag,
  onClick,
  footer,
}: {
  title: string;
  value: React.ReactNode;
  subtext?: React.ReactNode;
  statusLabel?: string;
  statusTone?: "neutral" | "ok" | "warn" | "bad" | "info" | "ai";
  domain?: DomainKey;
  sourceTag?: React.ReactNode;
  onClick?: () => void;
  footer?: React.ReactNode;
}) {
  const domainAccent = domain ? DOMAIN_META[domain].dotClass : null;
  const toneClass =
    statusTone === "ok"
      ? "text-success"
      : statusTone === "warn"
      ? "text-warning"
      : statusTone === "bad"
      ? "text-critical"
      : statusTone === "info"
      ? "text-primary"
      : statusTone === "ai"
      ? "text-ai"
      : "text-foreground";

  return (
    <Card
      onClick={onClick}
      className={cn(
        "p-4 sm:p-5 flex flex-col justify-between gap-3 relative overflow-hidden",
        onClick && "cursor-pointer hover:border-primary/40 hover:bg-hover/40"
      )}
    >
      {domainAccent && (
        <span
          className={cn("absolute top-0 left-0 right-0 h-[3px]", domainAccent)}
          aria-hidden="true"
        />
      )}
      <div className="flex items-start justify-between gap-2">
        <span className="text-[12px] font-semibold text-muted-foreground leading-snug">
          {title}
        </span>
        {sourceTag}
      </div>
      <div className="space-y-1">
        <div
          className={cn(
            "text-[26px] sm:text-[28px] font-bold tracking-tight leading-none tabular-nums-data",
            toneClass
          )}
        >
          {value}
        </div>
        {subtext && <div className="text-[12px] text-muted-foreground leading-snug">{subtext}</div>}
      </div>
      {(statusLabel || footer) && (
        <div className="pt-2 border-t border-border/70 flex items-center justify-between gap-2 text-[11px]">
          {statusLabel ? <span className="font-medium text-muted-foreground">{statusLabel}</span> : <span />}
          {footer}
        </div>
      )}
    </Card>
  );
}

export function MetricGrid({ children, className }: { children: React.ReactNode; className?: string }) {
  return (
    <div className={cn("grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-4", className)}>
      {children}
    </div>
  );
}

export interface DataColumn<T> {
  key: string;
  header: string;
  align?: "left" | "right";
  sortable?: boolean;
  sortValue?: (row: T) => string | number;
  render: (row: T) => React.ReactNode;
  className?: string;
}

export function DataTable<T>({
  columns,
  rows,
  rowKey,
  onRowClick,
  selectedKey,
  emptyState,
  caption,
}: {
  columns: DataColumn<T>[];
  rows: T[];
  rowKey: (row: T) => string;
  onRowClick?: (row: T) => void;
  selectedKey?: string | null;
  emptyState?: React.ReactNode;
  caption?: string;
}) {
  const [sortCol, setSortCol] = useState<string | null>(null);
  const [sortDir, setSortDir] = useState<"asc" | "desc">("desc");

  const sortedRows = useMemo(() => {
    if (!sortCol) return rows;
    const col = columns.find((c) => c.key === sortCol);
    if (!col?.sortValue) return rows;
    const valFn = col.sortValue;
    return [...rows].sort((a, b) => {
      const av = valFn(a);
      const bv = valFn(b);
      if (av === bv) return 0;
      const cmp = av < bv ? -1 : 1;
      return sortDir === "asc" ? cmp : -cmp;
    });
  }, [rows, sortCol, sortDir, columns]);

  if (rows.length === 0 && emptyState) {
    return <>{emptyState}</>;
  }

  return (
    <div className="overflow-x-auto">
      <table className="w-full border-collapse text-left">
        {caption && <caption className="sr-only">{caption}</caption>}
        <thead>
          <tr className="border-b border-border bg-panel/70">
            {columns.map((col) => {
              const isSorted = sortCol === col.key;
              return (
                <th
                  key={col.key}
                  scope="col"
                  className={cn(
                    "px-2.5 py-2.5 text-[11px] font-semibold uppercase tracking-wide text-muted-foreground whitespace-nowrap",
                    col.align === "right" && "text-right",
                    col.className
                  )}
                >
                  {col.sortable && col.sortValue ? (
                    <button
                      type="button"
                      onClick={() => {
                        if (isSorted) {
                          setSortDir((d) => (d === "asc" ? "desc" : "asc"));
                        } else {
                          setSortCol(col.key);
                          setSortDir("desc");
                        }
                      }}
                      className="inline-flex items-center gap-1 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded"
                    >
                      <span>{col.header}</span>
                      {isSorted ? (
                        sortDir === "asc" ? (
                          <ArrowUp className="w-3 h-3 text-primary" />
                        ) : (
                          <ArrowDown className="w-3 h-3 text-primary" />
                        )
                      ) : (
                        <ArrowUpDown className="w-3 h-3 opacity-50" />
                      )}
                    </button>
                  ) : (
                    col.header
                  )}
                </th>
              );
            })}
          </tr>
        </thead>
        <tbody className="divide-y divide-border/80">
          {sortedRows.map((row) => {
            const key = rowKey(row);
            const selected = selectedKey === key;
            return (
              <tr
                key={key}
                onClick={onRowClick ? () => onRowClick(row) : undefined}
                tabIndex={onRowClick ? 0 : undefined}
                onKeyDown={
                  onRowClick
                    ? (e) => {
                        if (e.key === "Enter" || e.key === " ") {
                          e.preventDefault();
                          onRowClick(row);
                        }
                      }
                    : undefined
                }
                className={cn(
                  "text-[13px] transition-colors",
                  onRowClick && "cursor-pointer hover:bg-hover/70 focus-visible:outline-none focus-visible:bg-selected",
                  selected && "bg-selected-row"
                )}
              >
                {columns.map((col) => (
                  <td
                    key={col.key}
                    className={cn(
                      "px-2.5 py-3 align-middle",
                      col.align === "right" && "text-right tabular-nums-data",
                      col.className
                    )}
                  >
                    {col.render(row)}
                  </td>
                ))}
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
