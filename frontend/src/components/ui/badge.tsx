import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const badgeVariants = cva(
  "inline-flex items-center rounded-full px-2 py-0.5 text-[11px] font-semibold tracking-tight whitespace-nowrap border",
  {
    variants: {
      variant: {
        default: "bg-secondary text-secondary-foreground border-border",
        ok: "bg-emerald-950/70 text-emerald-300 border-emerald-700/60",
        warn: "bg-amber-950/70 text-amber-300 border-amber-700/60",
        bad: "bg-rose-950/80 text-rose-300 border-rose-700/60",
        info: "bg-sky-950/70 text-sky-300 border-sky-700/60",
        purple: "bg-violet-950/70 text-violet-300 border-violet-700/60",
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
  if (status === "Closed" || status === "Verified" || status === "Passed" || status === "running" || status === "good") return "ok";
  if (status === "Pending Approval" || status === "Case Opened" || status === "Approved" || status === "Pending") return "purple";
  if (status === "In Execution" || status === "In Progress" || status === "Assigned") return "info";
  if (status === "Verification Failed" || status === "Escalated" || status === "Rejected" || status === "Failed" || status === "stopped" || status === "stale" || status === "missing" || status === "Blocked_Stale_Data") return "bad";
  if (status === "degraded" || status === "Revision Requested") return "warn";
  return "default";
}
