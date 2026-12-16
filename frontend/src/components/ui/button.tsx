import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const buttonVariants = cva(
  "inline-flex items-center justify-center gap-1.5 whitespace-nowrap rounded-[10px] text-xs font-semibold transition-all duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-surface disabled:pointer-events-none disabled:bg-disabled disabled:text-disabled-foreground disabled:border-border",
  {
    variants: {
      variant: {
        default: "bg-primary text-primary-foreground hover:bg-primary/90 shadow-sm",
        secondary:
          "bg-panel text-foreground hover:bg-hover border border-border",
        destructive:
          "bg-critical text-white hover:bg-critical/90 shadow-sm",
        outline:
          "border border-border bg-surface text-foreground hover:bg-hover",
        ghost:
          "bg-transparent text-muted-foreground hover:bg-hover hover:text-foreground",
        success: "bg-success text-white hover:bg-success/90 shadow-sm",
        warning: "bg-warning text-white hover:bg-warning/90 shadow-sm",
        ai: "bg-ai text-white hover:bg-ai/90 shadow-sm",
      },
      size: {
        default: "h-9 px-3.5 py-2",
        sm: "h-8 rounded-lg px-2.5 text-xs",
        lg: "h-10 rounded-[10px] px-4 text-sm",
        icon: "h-9 w-9 p-0",
        "icon-sm": "h-8 w-8 rounded-lg p-0",
      },
    },
    defaultVariants: {
      variant: "secondary",
      size: "default",
    },
  }
);

export interface ButtonProps
  extends React.ButtonHTMLAttributes<HTMLButtonElement>,
    VariantProps<typeof buttonVariants> {}

export const Button = React.forwardRef<HTMLButtonElement, ButtonProps>(
  ({ className, variant, size, type = "button", ...props }, ref) => (
    <button
      ref={ref}
      type={type}
      className={cn(buttonVariants({ variant, size, className }))}
      {...props}
    />
  )
);
Button.displayName = "Button";

export interface IconButtonProps extends Omit<ButtonProps, "size"> {
  label: string;
  size?: "icon" | "icon-sm";
}

export const IconButton = React.forwardRef<HTMLButtonElement, IconButtonProps>(
  ({ label, size = "icon", title, ...props }, ref) => (
    <Button
      ref={ref}
      size={size}
      aria-label={label}
      title={title || label}
      {...props}
    />
  )
);
IconButton.displayName = "IconButton";
