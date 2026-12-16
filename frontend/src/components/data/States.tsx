import React from "react";
import { AlertCircle, CheckCircle2, Lock, Radio, RefreshCw, ShieldAlert, WifiOff } from "lucide-react";
import { cn } from "@/lib/utils";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";

export function LoadingSkeleton({ rows = 3, className }: { rows?: number; className?: string }) {
  return (
    <div className={cn("space-y-3", className)} role="status" aria-label="Loading content">
      {Array.from({ length: rows }).map((_, i) => (
        <div
          key={i}
          className="h-14 w-full rounded-xl bg-skeleton animate-pulse border border-border/50"
        />
      ))}
    </div>
  );
}

export function EmptyState({
  icon,
  title,
  description,
  action,
  className,
}: {
  icon?: React.ReactNode;
  title: string;
  description: string;
  action?: React.ReactNode;
  className?: string;
}) {
  return (
    <div
      className={cn(
        "rounded-xl border border-dashed border-border bg-panel/60 px-6 py-8 text-center flex flex-col items-center gap-2",
        className
      )}
    >
      <div className="h-10 w-10 rounded-full bg-surface border border-border flex items-center justify-center text-success">
        {icon || <CheckCircle2 className="w-5 h-5" />}
      </div>
      <div className="text-sm font-semibold text-foreground">{title}</div>
      <p className="text-xs text-muted-foreground max-w-md leading-relaxed">{description}</p>
      {action && <div className="mt-2">{action}</div>}
    </div>
  );
}

export function ErrorState({
  title = "Unable to load plant operational view",
  message,
  onRetry,
  className,
}: {
  title?: string;
  message: string;
  onRetry?: () => void;
  className?: string;
}) {
  return (
    <Card className={cn("p-5 border-critical/40 bg-critical-bg/50", className)} role="alert">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div className="flex items-start gap-3">
          <AlertCircle className="w-5 h-5 text-critical shrink-0 mt-0.5" />
          <div>
            <div className="text-sm font-semibold text-foreground">{title}</div>
            <p className="text-xs text-muted-foreground mt-0.5">{message}</p>
          </div>
        </div>
        {onRetry && (
          <Button size="sm" variant="outline" onClick={onRetry}>
            <RefreshCw className="w-3.5 h-3.5" /> Retry
          </Button>
        )}
      </div>
    </Card>
  );
}

export function PermissionDenied({
  actionLabel = "this action",
  requiredRoles,
}: {
  actionLabel?: string;
  requiredRoles?: string[];
}) {
  return (
    <div className="inline-flex items-center gap-1.5 rounded-lg border border-border bg-panel px-2.5 py-1.5 text-[11px] text-muted-foreground">
      <Lock className="w-3.5 h-3.5 text-warning shrink-0" aria-hidden="true" />
      <span>
        Authorization required for {actionLabel}
        {requiredRoles && requiredRoles.length > 0 ? ` (${requiredRoles.join(" / ")})` : ""}.
      </span>
    </div>
  );
}

export function UnavailableData({
  label = "Unavailable",
  reason,
  className,
}: {
  label?: string;
  reason?: string;
  className?: string;
}) {
  return (
    <div className={cn("space-y-0.5", className)}>
      <span className="inline-flex items-center gap-1.5 text-base font-semibold text-muted-foreground">
        <AlertCircle className="w-4 h-4 text-warning shrink-0" aria-hidden="true" />
        <span>{label}</span>
      </span>
      {reason && <p className="text-[11px] text-muted-foreground leading-snug">{reason}</p>}
    </div>
  );
}

export function StaleDataIndicator({
  count,
  details,
}: {
  count: number;
  details?: string;
}) {
  if (count <= 0) return null;
  return (
    <span
      className="inline-flex items-center gap-1.5 rounded-full border border-warning/30 bg-warning-bg px-2.5 py-0.5 text-[11px] font-semibold text-warning"
      title={details}
    >
      <ShieldAlert className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
      <span>{count} Stale / Missing Signal{count > 1 ? "s" : ""}</span>
    </span>
  );
}

export function ConnectionStatus({
  connected,
  lastUpdated,
  isSynthetic,
}: {
  connected: boolean;
  lastUpdated?: string | null;
  isSynthetic?: boolean;
}) {
  return (
    <div
      className={cn(
        "inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px] font-semibold",
        connected
          ? "border-success/25 bg-success-bg text-success"
          : "border-warning/30 bg-warning-bg text-warning"
      )}
      title={
        lastUpdated
          ? `Last plant sync: ${lastUpdated}`
          : connected
          ? "Server-Sent Events connected"
          : "Reconnecting to SSE event stream"
      }
    >
      {connected ? (
        <Radio className="w-3 h-3 shrink-0" aria-hidden="true" />
      ) : (
        <WifiOff className="w-3 h-3 shrink-0" aria-hidden="true" />
      )}
      <span>{connected ? (isSynthetic ? "SSE Live (Synthetic)" : "SSE Connected") : "Reconnecting…"}</span>
    </div>
  );
}
