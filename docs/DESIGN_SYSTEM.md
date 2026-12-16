# SmartPlant AI — Arctic Precision v1.0 Design System

> **Figma Reference:** `Overview · Desktop · Concept` (1440×1080)  
> **Scope:** Shared Design System Tokens, Theme Infrastructure (`Light` primary + `Midnight Frost` secondary dark adaptation), Floating Sidebar Shell, Compact Global Header, Reusable Component Library, and Decision-First Operations Overview.

## 1. Color Tokens

### Light Theme — Arctic Precision v1.0 (Approved Primary Reference)
Defined in `frontend/src/index.css` (`:root`, `.light`) and exposed semantically in `frontend/tailwind.config.js`:

| Token | CSS Variable | Hex | Usage |
|---|---|---|---|
| Canvas | `--sp-canvas-rgb` | `#E4EDF7` | Outer workspace canvas behind shell cards |
| Panel | `--sp-panel-rgb` | `#F0F6FC` | Floating sidebar rail, filter bars, secondary wells |
| Surface | `--sp-surface-rgb` | `#FFFFFF` | Cards, tables, header bar, dialogs, popovers |
| Primary | `--sp-primary-rgb` | `#216BD5` | Primary CTA, focus ring, selected links |
| Primary Foreground | `--sp-primary-fg-rgb` | `#FFFFFF` | Text on primary CTA |
| Foreground | `--sp-fg-rgb` | `#152B42` | Primary headings & body text |
| Muted Foreground | `--sp-muted-fg-rgb` | `#506980` | Secondary metadata, table subheaders |
| Border | `--sp-border-rgb` | `#D6E3F1` | 1px card, table, and control hairlines |
| Selected Background | `--sp-selected-rgb` | `#DCEBFC` | Active nav item & selected table rows |
| Critical / Critical Bg | `--sp-critical-rgb` / `-bg-rgb` | `#B52F43` / `#FCE9ED` | Critical severity, escalations, line stops |
| Warning / Warning Bg | `--sp-warning-rgb` / `-bg-rgb` | `#925A0C` / `#FFF0D7` | Warnings, stale telemetry, overdue SLAs |
| Success / Success Bg | `--sp-success-rgb` / `-bg-rgb` | `#13785D` / `#E0F3EB` | Verified recovery, M&V passed, healthy status |
| AI Accent | `--sp-ai-rgb` | `#6952BA` | Advisory Copilot triggers & confidence pills |

### Dark Theme — Midnight Frost (Secondary Adaptation)
Defined under `.dark` (`frontend/src/index.css`). Controlled via `ThemeProvider` (`light` | `dark` | `system`, persisted at `localStorage["smartplant_theme"]`) with a blocking inline `<head>` initializer in `frontend/index.html` to prevent FOUC:

| Token | Hex |
|---|---|
| Canvas | `#111D2D` |
| Panel | `#19283C` |
| Surface | `#203249` |
| Primary | `#5B9DF4` |
| Foreground | `#EDF4FF` |
| Muted Foreground | `#9BAFC8` |
| Border | `#2E435D` |

### Domain Identity Accents (Decorative Only)
- **Energy:** `#6952BA` (`bg-domain-energy`)
- **Utilities & Equipment:** `#216BD5` (`bg-domain-utilities`)
- **Workforce:** `#13785D` (`bg-domain-workforce`)
- **EHS & Safety:** `#925A0C` (`bg-domain-ehs`)
- **Production & Quality:** `#2877A8` (`bg-domain-production`)

Operational severity and safety states always pair color with explicit text labels and semantic Lucide icons (`SeverityBadge`, `StatusBadge`).

---

## 2. Typography, Spacing & Elevation
- **Font Family:** `Plus Jakarta Sans` (`400`, `500`, `600`, `700`) with `.tabular-nums-data` (`font-variant-numeric: tabular-nums`) on KPI figures, timestamps, and numeric table columns.
- **Scale:** Page title `28–30px`, Section headings `18–20px`, Card headings `15px`, KPI values `26–28px`, Body `13–14px`, Table rows `13px`, Metadata `11–12px`.
- **Spacing & Radii:** 4px base grid; shell/card radius `16px` (`rounded-card`, `rounded-shell`), interactive controls `10px` (`rounded-[10px]`), subtle card shadow `0 4px 12px rgba(119, 150, 185, 0.12)`.

---

## 3. Reusable Component Architecture
- `frontend/src/components/ui/`: `Button`, `IconButton`, `Badge`, `Card`, `SearchInput`, `FilterBar`, `Select`, `Tabs`, `DateRangePicker`, `Drawer`, `Dialog`, `Tooltip`, `DropdownMenu`, `Pagination`.
- `frontend/src/components/layout/`: `Layout` (floating 224px/72px sidebar + compact header + mobile drawer), `PageContainer`, `PageHeader`, `SectionHeader`, `ResponsiveGrid`.
- `frontend/src/components/data/`: `MetricCard`, `MetricGrid`, `StatusBadge`, `SeverityBadge`, `DomainIndicator`, `DataTable`, `DataSourceIndicator`, `LastUpdatedIndicator`, `EvidenceReference`, `LoadingSkeleton`, `EmptyState`, `ErrorState`, `PermissionDenied`, `UnavailableData`, `StaleDataIndicator`, `ConnectionStatus`.
- `frontend/src/components/manufacturing/`: `PriorityIncidentTable`, `OperationalCaseRow`, `DecisionQueue`, `EnergyDemandChart`, `DomainHealthPanel`, `DataQualityBanner`, `ApprovalStatus`, `RecoveryStatus`, `AIRecommendationCard`.

---

## 4. API & Backend Alignment Notes
- **Overview Metrics:** Backed by `/api/v1/operations/board`, `/api/v1/production/daily-report`, `/api/v1/energy/overview`, `/api/v1/workforce/overview`, `/api/v1/actions/queue`, `/api/v1/ehs/incidents`, `/api/v1/ehs/permits`, `/api/v1/config`, and `/api/v1/data-readiness`.
- **Honest Unavailable & Gap States:** Cumulative order totals are never masqueraded as daily shift attainment (`UnavailableData` renders when interval unit counters are missing). `EnergyDemandChart` displays line power snapshots with explicit missing/stale gaps and plots the configured demand cap only when `optimization_demand_limit_kw` exists in `/api/v1/config`.
- **Open Backend Integration Opportunity (Left untouched per backend boundary):** A dedicated 15-minute historical plant kW interval endpoint (`/api/v1/energy/demand-series`) would allow plotting multi-hour rolling demand curves alongside the live line snapshot.
