import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const badgeVariants = cva(
  "inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 text-[11px] font-semibold tracking-tight whitespace-nowrap border transition-colors",
  {
    variants: {
      variant: {
        default: "bg-panel text-muted-foreground border-border",
        ok: "bg-success-bg text-success border-success/25",
        warn: "bg-warning-bg text-warning border-warning/25",
        bad: "bg-critical-bg text-critical border-critical/25",
        info: "bg-selected text-primary border-primary/25",
        purple: "bg-ai-bg text-ai border-ai/25",
      },
    },
    defaultVariants: {
      variant: "default",
    },
  }
);

export interface BadgeProps
  extends React.HTMLAttributes<HTMLSpanElement>,
    VariantProps<typeof badgeVariants> {}

export function Badge({ className, variant, ...props }: BadgeProps) {
  return <span className={cn(badgeVariants({ variant }), className)} {...props} />;
}

export function severityVariant(sev: string): BadgeProps["variant"] {
  if (sev === "Critical") return "bad";
  if (sev === "High" || sev === "Medium") return "warn";
  if (sev === "Low") return "ok";
  return "default";
}

export function statusVariant(status: string): BadgeProps["variant"] {
  const s = (status || "").trim();
  if (
    s === "Closed" ||
    s === "Verified" ||
    s === "Passed" ||
    s === "running" ||
    s === "Running" ||
    s === "good" ||
    s === "Good" ||
    s === "Active" ||
    s === "Completed" ||
    s === "Approved" ||
    s === "Healthy"
  ) {
    return "ok";
  }
  if (
    s === "Pending Approval" ||
    s === "Case Opened" ||
    s === "Pending" ||
    s === "Awaiting Approval"
  ) {
    return "purple";
  }
  if (
    s === "In Execution" ||
    s === "In Progress" ||
    s === "Assigned" ||
    s === "Investigating"
  ) {
    return "info";
  }
  if (
    s === "Verification Failed" ||
    s === "Escalated" ||
    s === "Rejected" ||
    s === "Failed" ||
    s === "stopped" ||
    s === "Stopped" ||
    s === "stale" ||
    s === "missing" ||
    s === "Blocked_Stale_Data" ||
    s === "Critical"
  ) {
    return "bad";
  }
  if (
    s === "degraded" ||
    s === "Degraded" ||
    s === "Revision Requested" ||
    s === "Warning" ||
    s === "Idle"
  ) {
    return "warn";
  }
  return "default";
}
