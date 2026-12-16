/** @type {import('tailwindcss').Config} */
export default {
  darkMode: ["class"],
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      fontFamily: {
        sans: ['"Plus Jakarta Sans"', "ui-sans-serif", "system-ui", "-apple-system", "sans-serif"],
      },
      colors: {
        canvas: "rgb(var(--sp-canvas-rgb) / <alpha-value>)",
        panel: "rgb(var(--sp-panel-rgb) / <alpha-value>)",
        surface: "rgb(var(--sp-surface-rgb) / <alpha-value>)",
        background: "rgb(var(--sp-canvas-rgb) / <alpha-value>)",
        foreground: "rgb(var(--sp-fg-rgb) / <alpha-value>)",
        border: "rgb(var(--sp-border-rgb) / <alpha-value>)",
        input: "rgb(var(--sp-input-rgb) / <alpha-value>)",
        ring: "rgb(var(--sp-primary-rgb) / <alpha-value>)",
        selected: "rgb(var(--sp-selected-rgb) / <alpha-value>)",
        "selected-row": "rgb(var(--sp-selected-row-rgb) / <alpha-value>)",
        hover: "rgb(var(--sp-hover-rgb) / <alpha-value>)",
        active: "rgb(var(--sp-active-rgb) / <alpha-value>)",
        disabled: {
          DEFAULT: "rgb(var(--sp-disabled-rgb) / <alpha-value>)",
          foreground: "rgb(var(--sp-disabled-fg-rgb) / <alpha-value>)",
        },
        popover: "rgb(var(--sp-popover-rgb) / <alpha-value>)",
        tooltip: {
          DEFAULT: "rgb(var(--sp-tooltip-rgb) / <alpha-value>)",
          foreground: "rgb(var(--sp-tooltip-fg-rgb) / <alpha-value>)",
        },
        dialog: "rgb(var(--sp-dialog-rgb) / <alpha-value>)",
        skeleton: "rgb(var(--sp-skeleton-rgb) / <alpha-value>)",
        primary: {
          DEFAULT: "rgb(var(--sp-primary-rgb) / <alpha-value>)",
          foreground: "rgb(var(--sp-primary-fg-rgb) / <alpha-value>)",
        },
        secondary: {
          DEFAULT: "rgb(var(--sp-secondary-rgb) / <alpha-value>)",
          foreground: "rgb(var(--sp-secondary-fg-rgb) / <alpha-value>)",
        },
        destructive: {
          DEFAULT: "rgb(var(--sp-critical-rgb) / <alpha-value>)",
          foreground: "rgb(var(--sp-primary-fg-rgb) / <alpha-value>)",
        },
        critical: {
          DEFAULT: "rgb(var(--sp-critical-rgb) / <alpha-value>)",
          bg: "rgb(var(--sp-critical-bg-rgb) / <alpha-value>)",
        },
        warning: {
          DEFAULT: "rgb(var(--sp-warning-rgb) / <alpha-value>)",
          bg: "rgb(var(--sp-warning-bg-rgb) / <alpha-value>)",
        },
        success: {
          DEFAULT: "rgb(var(--sp-success-rgb) / <alpha-value>)",
          bg: "rgb(var(--sp-success-bg-rgb) / <alpha-value>)",
        },
        ai: {
          DEFAULT: "rgb(var(--sp-ai-rgb) / <alpha-value>)",
          bg: "rgb(var(--sp-ai-bg-rgb) / <alpha-value>)",
        },
        muted: {
          DEFAULT: "rgb(var(--sp-muted-rgb) / <alpha-value>)",
          foreground: "rgb(var(--sp-muted-fg-rgb) / <alpha-value>)",
        },
        accent: {
          DEFAULT: "rgb(var(--sp-accent-rgb) / <alpha-value>)",
          foreground: "rgb(var(--sp-accent-fg-rgb) / <alpha-value>)",
        },
        card: {
          DEFAULT: "rgb(var(--sp-surface-rgb) / <alpha-value>)",
          foreground: "rgb(var(--sp-fg-rgb) / <alpha-value>)",
        },
        domain: {
          energy: "rgb(var(--sp-domain-energy-rgb) / <alpha-value>)",
          utilities: "rgb(var(--sp-domain-utilities-rgb) / <alpha-value>)",
          workforce: "rgb(var(--sp-domain-workforce-rgb) / <alpha-value>)",
          ehs: "rgb(var(--sp-domain-ehs-rgb) / <alpha-value>)",
          production: "rgb(var(--sp-domain-production-rgb) / <alpha-value>)",
        },
        chart: {
          grid: "rgb(var(--sp-chart-grid-rgb) / <alpha-value>)",
          "series-1": "rgb(var(--sp-chart-series-1-rgb) / <alpha-value>)",
          "series-2": "rgb(var(--sp-chart-series-2-rgb) / <alpha-value>)",
          "series-3": "rgb(var(--sp-chart-series-3-rgb) / <alpha-value>)",
          "series-4": "rgb(var(--sp-chart-series-4-rgb) / <alpha-value>)",
          "series-5": "rgb(var(--sp-chart-series-5-rgb) / <alpha-value>)",
        },
      },
      boxShadow: {
        card: "var(--sp-shadow-card)",
        elevated: "var(--sp-shadow-elevated)",
      },
      borderRadius: {
        shell: "1rem",
        card: "1rem",
        control: "0.625rem",
        lg: "var(--radius)",
        md: "calc(var(--radius) - 2px)",
        sm: "calc(var(--radius) - 4px)",
      },
    },
  },
  plugins: [],
};
