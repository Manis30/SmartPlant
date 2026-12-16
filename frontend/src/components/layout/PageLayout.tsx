import React from "react";
import { cn } from "@/lib/utils";

export function PageContainer({
  children,
  className,
}: {
  children: React.ReactNode;
  className?: string;
}) {
  return (
    <div className={cn("w-full max-w-none space-y-5", className)}>
      {children}
    </div>
  );
}

export function PageHeader({
  title,
  subtitle,
  meta,
  actions,
  className,
}: {
  title: React.ReactNode;
  subtitle?: React.ReactNode;
  meta?: React.ReactNode;
  actions?: React.ReactNode;
  className?: string;
}) {
  return (
    <div className={cn("flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between", className)}>
      <div className="space-y-1 min-w-0">
        {meta && <div className="flex flex-wrap items-center gap-2">{meta}</div>}
        <h1 className="text-[28px] sm:text-[30px] font-bold tracking-tight text-foreground leading-tight">
          {title}
        </h1>
        {subtitle && (
          <p className="text-[13px] sm:text-[14px] text-muted-foreground leading-relaxed max-w-3xl">
            {subtitle}
          </p>
        )}
      </div>
      {actions && <div className="flex flex-wrap items-center gap-2 shrink-0">{actions}</div>}
    </div>
  );
}

export function SectionHeader({
  title,
  description,
  actions,
  className,
}: {
  title: React.ReactNode;
  description?: React.ReactNode;
  actions?: React.ReactNode;
  className?: string;
}) {
  return (
    <div className={cn("flex flex-wrap items-center justify-between gap-2", className)}>
      <div className="min-w-0">
        <h2 className="text-[18px] sm:text-[20px] font-semibold tracking-tight text-foreground leading-snug">
          {title}
        </h2>
        {description && <p className="text-xs text-muted-foreground mt-0.5">{description}</p>}
      </div>
      {actions && <div className="flex items-center gap-2 shrink-0">{actions}</div>}
    </div>
  );
}

export function ResponsiveGrid({
  children,
  cols = "4",
  className,
}: {
  children: React.ReactNode;
  cols?: "2" | "3" | "4" | "split-65-35";
  className?: string;
}) {
  const layoutClass =
    cols === "2"
      ? "grid grid-cols-1 lg:grid-cols-2 gap-4"
      : cols === "3"
      ? "grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4"
      : cols === "split-65-35"
      ? "grid grid-cols-1 xl:grid-cols-12 gap-4 items-start"
      : "grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-4";

  return <div className={cn(layoutClass, className)}>{children}</div>;
}
