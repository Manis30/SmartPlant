import React, { useEffect, useMemo, useState } from "react";
import { NavLink, Outlet, useNavigate } from "react-router-dom";
import {
  Activity,
  Bell,
  Building2,
  CheckSquare,
  ClipboardList,
  Cpu,
  Flame,
  LayoutDashboard,
  Menu,
  Monitor,
  Moon,
  PanelLeftClose,
  PanelLeftOpen,
  Pause,
  Play,
  Radio,
  RotateCcw,
  ShieldCheck,
  Sliders,
  Sparkles,
  StepForward,
  Sun,
  UserCheck,
  Users,
  Zap,
} from "lucide-react";
import { AnimatePresence, motion } from "framer-motion";
import { usePlant } from "@/context/PlantContext";
import { ThemePreference, useTheme } from "@/context/ThemeContext";
import { api, DemoRole, VALID_ROLES } from "@/lib/api";
import { cn } from "@/lib/utils";
import { Badge, severityVariant } from "@/components/ui/badge";
import { Button, IconButton } from "@/components/ui/button";
import { Drawer, DropdownMenu, SearchInput } from "@/components/ui/primitives";
import { CopilotDrawer } from "@/components/CopilotDrawer";
import {
  DataSourceIndicator,
  LastUpdatedIndicator,
} from "@/components/data/DataDisplay";
import { ConnectionStatus } from "@/components/data/States";

interface NavItem {
  to: string;
  label: string;
  icon: React.ComponentType<{ className?: string }>;
}

interface NavGroup {
  group: string;
  items: NavItem[];
}

const NAV_GROUPS: NavGroup[] = [
  {
    group: "Workspace",
    items: [
      { to: "/", label: "Overview", icon: LayoutDashboard },
      { to: "/incidents", label: "Incidents", icon: ClipboardList },
      { to: "/actions", label: "Action Queue", icon: CheckSquare },
    ],
  },
  {
    group: "Plant Intelligence",
    items: [
      { to: "/energy", label: "Energy", icon: Zap },
      { to: "/recovery", label: "Utilities & Recovery", icon: Activity },
      { to: "/workforce", label: "Workforce", icon: Users },
      { to: "/ehs", label: "EHS & Safety", icon: Flame },
    ],
  },
  {
    group: "Knowledge & Planning",
    items: [{ to: "/handover", label: "Shift Handover", icon: Cpu }],
  },
  {
    group: "Administration",
    items: [{ to: "/replay", label: "Replay & Config", icon: Sliders }],
  },
];

const ROLE_DISPLAY_LABEL: Record<DemoRole, string> = {
  "Plant Manager": "Plant Admin / Technical Manager",
  "Workforce Coordinator": "HR / Workforce Coordinator",
  "Production Line Supervisor": "Plant / Line Supervisor",
};

function SidebarContent({
  collapsed,
  idPrefix,
  onToggleCollapse,
  onNavigateItem,
}: {
  collapsed: boolean;
  idPrefix: string;
  onToggleCollapse?: () => void;
  onNavigateItem?: () => void;
}) {
  const { role, setRole, plantId, setPlantId, plants, board } = usePlant();
  const openCases = board?.kpis?.open_cases ?? 0;
  const activeAlarms = board?.kpis?.active_alarms ?? 0;
  const tzLabel = board?.plant?.timezone || "Asia/Kolkata";
  const plantSelectId = `${idPrefix}-plant-select`;
  const roleSelectId = `${idPrefix}-role-select`;

  return (
    <div className="flex flex-col h-full">
      {/* Brand & Collapse Toggle */}
      <div className={cn("flex items-center gap-2 px-3 pt-3.5 pb-3", collapsed && "justify-center px-2")}>
        <div className="h-8 w-8 shrink-0 rounded-xl bg-primary text-primary-foreground flex items-center justify-center font-bold text-xs shadow-sm">
          SP
        </div>
        {!collapsed && (
          <div className="min-w-0 flex-1">
            <div className="text-[13.5px] font-bold tracking-tight text-foreground truncate">
              SmartPlant AI
            </div>
            <div className="text-[10.5px] text-muted-foreground whitespace-nowrap">
              Operations Platform
            </div>
          </div>
        )}
        {onToggleCollapse && !collapsed && (
          <IconButton
            label="Collapse sidebar"
            variant="ghost"
            size="icon-sm"
            onClick={onToggleCollapse}
            className="hidden md:inline-flex"
          >
            <PanelLeftClose className="w-4 h-4" />
          </IconButton>
        )}
      </div>

      {onToggleCollapse && collapsed && (
        <div className="px-2 pb-2 hidden md:flex justify-center">
          <IconButton
            label="Expand sidebar"
            variant="ghost"
            size="icon-sm"
            onClick={onToggleCollapse}
          >
            <PanelLeftOpen className="w-4 h-4" />
          </IconButton>
        </div>
      )}

      {/* Plant Selector */}
      {!collapsed && plants.length > 0 && (
        <div className="px-3 pb-3">
          <label
            htmlFor={plantSelectId}
            className="flex items-center gap-1.5 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground mb-1"
          >
            <Building2 className="w-3 h-3" aria-hidden="true" />
            <span>Active Plant</span>
          </label>
          <select
            id={plantSelectId}
            name={plantSelectId}
            aria-label="Plant Profile Switch"
            value={plantId}
            onChange={(e) => setPlantId(e.target.value)}
            className="w-full h-9 rounded-[10px] border border-border bg-surface px-2.5 text-xs font-semibold text-foreground focus:outline-none focus:ring-2 focus:ring-ring"
          >
            {plants.map((p: any) => (
              <option key={p.id} value={p.id}>
                {p.id} · {p.short_name} ({p.currency_code})
              </option>
            ))}
          </select>
        </div>
      )}

      {collapsed && plants.length > 0 && (
        <div className="px-2 pb-3 flex justify-center">
          <button
            type="button"
            onClick={onToggleCollapse}
            title={`Active Plant: ${plantId}`}
            className="h-9 w-11 rounded-[10px] border border-border bg-surface text-[11px] font-bold text-primary hover:bg-selected transition-colors"
          >
            {plantId}
          </button>
        </div>
      )}

      {/* Grouped Navigation */}
      <nav aria-label="Primary navigation" className="flex-1 overflow-y-auto px-2.5 space-y-4 py-1">
        {NAV_GROUPS.map((group) => (
          <div key={group.group} className="space-y-1">
            {!collapsed && (
              <div className="px-2.5 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">
                {group.group}
              </div>
            )}
            <div className="space-y-0.5">
              {group.items.map((item) => {
                const Icon = item.icon;
                return (
                  <NavLink
                    key={item.to}
                    to={item.to}
                    end={item.to === "/"}
                    onClick={onNavigateItem}
                    title={collapsed ? item.label : undefined}
                    className={({ isActive }) =>
                      cn(
                        "flex items-center gap-2.5 rounded-[10px] px-2.5 py-2 text-[13px] transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                        collapsed && "justify-center px-2",
                        isActive
                          ? "bg-selected text-primary font-semibold"
                          : "font-medium text-muted-foreground hover:bg-hover hover:text-foreground"
                      )
                    }
                  >
                    <Icon className="w-4 h-4 shrink-0" aria-hidden="true" />
                    {!collapsed && <span className="truncate">{item.label}</span>}
                    {!collapsed && item.to === "/incidents" && openCases > 0 && (
                      <span className="ml-auto rounded-full bg-critical text-white px-1.5 py-0.2 text-[10px] font-bold tabular-nums-data">
                        {openCases}
                      </span>
                    )}
                    {!collapsed && item.to === "/actions" && activeAlarms > 0 && (
                      <span className="ml-auto rounded-full bg-warning-bg text-warning border border-warning/25 px-1.5 py-0.2 text-[10px] font-bold tabular-nums-data">
                        {activeAlarms}
                      </span>
                    )}
                  </NavLink>
                );
              })}
            </div>
          </div>
        ))}
      </nav>

      {/* Bottom Profile & Demo Role Switcher */}
      <div className="mt-auto border-t border-border p-3 space-y-2.5">
        {!collapsed ? (
          <>
            <div className="rounded-xl border border-border bg-surface p-2.5 space-y-1.5">
              <div className="flex items-center justify-between gap-1">
                <label
                  htmlFor={roleSelectId}
                  className="inline-flex items-center gap-1 text-[9.5px] font-semibold uppercase tracking-wider text-warning whitespace-nowrap"
                >
                  <UserCheck className="w-3 h-3 shrink-0" aria-hidden="true" />
                  Role Switch
                </label>
                <Badge variant="default" className="text-[10px] px-1.5 py-0">
                  Demo Only
                </Badge>
              </div>
              <select
                id={roleSelectId}
                name={roleSelectId}
                aria-label="Synthetic Role Switch"
                value={role}
                onChange={(e) => setRole(e.target.value as DemoRole)}
                className="w-full h-8 rounded-lg border border-border bg-panel px-2 text-xs font-medium text-foreground focus:outline-none focus:ring-2 focus:ring-ring"
              >
                {VALID_ROLES.map((r) => (
                  <option key={r} value={r}>
                    {ROLE_DISPLAY_LABEL[r]}
                  </option>
                ))}
              </select>
            </div>
            <div className="text-[11px] text-muted-foreground space-y-0.5 px-0.5">
              <div className="flex items-center gap-1 font-medium text-foreground">
                <ShieldCheck className="w-3.5 h-3.5 text-success shrink-0" aria-hidden="true" />
                <span>Advisory Only · No PLC Writes</span>
              </div>
              <div className="truncate">
                Config v{board?.plant?.config_version ?? 1} · {tzLabel}
              </div>
            </div>
          </>
        ) : (
          <div className="flex flex-col items-center gap-2">
            <span
              title={`Role: ${ROLE_DISPLAY_LABEL[role]} (Synthetic Demo Switch)`}
              className="h-8 w-8 rounded-lg border border-border bg-surface flex items-center justify-center text-primary"
            >
              <UserCheck className="w-4 h-4" />
            </span>
          </div>
        )}
      </div>
    </div>
  );
}

export function Layout() {
  const { role, plantId, board, sseConnected, refresh, toast, showToast } = usePlant();
  const { preference, resolvedTheme, setPreference } = useTheme();
  const navigate = useNavigate();

  const [sidebarCollapsed, setSidebarCollapsed] = useState<boolean>(() =>
    typeof window !== "undefined" ? window.innerWidth >= 768 && window.innerWidth < 1024 : false
  );
  const [mobileNavOpen, setMobileNavOpen] = useState(false);

  useEffect(() => {
    if (typeof window === "undefined" || !window.matchMedia) return;
    const desktopMq = window.matchMedia("(min-width: 1024px)");
    const syncResponsiveSidebar = () => {
      if (window.innerWidth >= 1024) {
        setSidebarCollapsed(false);
        setMobileNavOpen(false);
      } else if (window.innerWidth >= 768) {
        setSidebarCollapsed(true);
        setMobileNavOpen(false);
      }
    };
    desktopMq.addEventListener("change", syncResponsiveSidebar);
    window.addEventListener("resize", syncResponsiveSidebar);
    return () => {
      desktopMq.removeEventListener("change", syncResponsiveSidebar);
      window.removeEventListener("resize", syncResponsiveSidebar);
    };
  }, []);
  const [copilotOpen, setCopilotOpen] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const [searchFocused, setSearchFocused] = useState(false);
  const [busy, setBusy] = useState(false);

  const sim = board?.simulation;
  const tzLabel = board?.plant?.timezone || "Asia/Kolkata";
  const notifications = board?.notifications || [];

  const handleReplayAction = async (fn: () => Promise<any>, label: string) => {
    setBusy(true);
    try {
      await fn();
      await refresh();
      showToast(label);
    } catch (e: any) {
      showToast(`Error: ${e.message}`);
    } finally {
      setBusy(false);
    }
  };

  // Client-side quick search over live loaded board entities (cases + lines)
  const searchResults = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return [];
    const caseMatches = (board?.cases || [])
      .filter(
        (c: any) =>
          c.case_code?.toLowerCase().includes(q) ||
          c.title?.toLowerCase().includes(q) ||
          c.primary_domain?.toLowerCase().includes(q)
      )
      .slice(0, 4)
      .map((c: any) => ({
        id: `case-${c.id}`,
        title: `${c.case_code} · ${c.title}`,
        meta: `${c.severity} · ${c.status}`,
        to: `/incidents/${c.id}`,
      }));
    const lineMatches = (board?.lines || [])
      .filter(
        (l: any) =>
          l.name?.toLowerCase().includes(q) ||
          l.short_code?.toLowerCase().includes(q) ||
          l.id?.toLowerCase().includes(q)
      )
      .slice(0, 3)
      .map((l: any) => ({
        id: `line-${l.id}`,
        title: `${l.name} (${l.short_code || l.id})`,
        meta: `${l.status} · ${l.units_per_hour_actual}/${l.rated_uph} u/h`,
        to: "/",
      }));
    return [...caseMatches, ...lineMatches];
  }, [searchQuery, board]);

  const themeMenuItems = [
    {
      id: "light",
      label: "Arctic Precision (Light)",
      description: "Approved primary light theme",
      icon: <Sun className="w-3.5 h-3.5 text-warning" />,
      active: preference === "light",
      onSelect: () => setPreference("light" as ThemePreference),
    },
    {
      id: "dark",
      label: "Midnight Frost (Dark)",
      description: "Secondary dark adaptation",
      icon: <Moon className="w-3.5 h-3.5 text-primary" />,
      active: preference === "dark",
      onSelect: () => setPreference("dark" as ThemePreference),
    },
    {
      id: "system",
      label: "System Preference",
      description: `Currently ${resolvedTheme === "dark" ? "Dark" : "Light"}`,
      icon: <Monitor className="w-3.5 h-3.5 text-muted-foreground" />,
      active: preference === "system",
      onSelect: () => setPreference("system" as ThemePreference),
    },
  ];

  const notificationItems =
    notifications.length > 0
      ? notifications.slice(0, 5).map((n: any) => ({
          id: n.id,
          label: n.subject,
          description: `${n.severity} · ${n.created_at_local ? n.created_at_local.slice(11, 19) : "recent"}`,
          icon: (
            <Badge variant={severityVariant(n.severity)} className="px-1.5 py-0 text-[10px]">
              {n.severity[0]}
            </Badge>
          ),
          onSelect: () => {
            if (n.case_id) navigate(`/incidents/${n.case_id}`);
          },
        }))
      : [
          {
            id: "empty-notif",
            label: "No recent plant notifications",
            description: "Operational alerts appear here.",
            disabled: true,
            onSelect: () => {},
          },
        ];

  return (
    <div className="min-h-screen w-full flex bg-canvas text-foreground p-3 md:p-5 gap-3 md:gap-5">
      {/* Desktop / Tablet Floating Sidebar (224px expanded / 72px collapsed) */}
      <aside
        className={cn(
          "hidden md:flex flex-col shrink-0 rounded-shell border border-border bg-panel/90 backdrop-blur-md shadow-card sticky top-5 h-[calc(100vh-2.5rem)] transition-[width] duration-200 overflow-hidden",
          sidebarCollapsed ? "w-[72px]" : "w-[224px]"
        )}
      >
        <SidebarContent
          collapsed={sidebarCollapsed}
          idPrefix="desktop-sidebar"
          onToggleCollapse={() => setSidebarCollapsed((c) => !c)}
        />
      </aside>

      {/* Mobile Slide-over Navigation Drawer (<768px) */}
      <Drawer
        open={mobileNavOpen}
        onClose={() => setMobileNavOpen(false)}
        side="left"
        title="SmartPlant Navigation"
        description={`${board?.plant?.short_name || plantId} · ${ROLE_DISPLAY_LABEL[role]}`}
      >
        <SidebarContent
          collapsed={false}
          idPrefix="mobile-drawer"
          onNavigateItem={() => setMobileNavOpen(false)}
        />
      </Drawer>

      {/* Right Main Column */}
      <div className="flex-1 min-w-0 w-full flex flex-col gap-4 md:gap-5">
        {/* Full-Width Compact Global Header */}
        <header className="w-full sticky top-0 md:top-5 z-30 rounded-shell border border-border bg-surface/95 backdrop-blur-md shadow-card px-4 py-2.5 flex flex-wrap items-center gap-2.5">
          <div className="flex items-center gap-2 flex-1 sm:flex-none min-w-0">
            <IconButton
              label="Open navigation menu"
              variant="outline"
              size="icon-sm"
              className="md:hidden shrink-0"
              onClick={() => setMobileNavOpen(true)}
            >
              <Menu className="w-4 h-4" />
            </IconButton>

            {/* Quick Case / Line Jump Search */}
            <div className="relative flex-1 min-w-[140px] sm:w-60 sm:flex-none">
              <SearchInput
                id="header-search-jump"
                name="header-search-jump"
                value={searchQuery}
                onChange={setSearchQuery}
                onFocus={() => setSearchFocused(true)}
                onBlur={() => setTimeout(() => setSearchFocused(false), 160)}
                placeholder="Search cases or lines…"
                aria-label="Jump to case or line"
              />
              {searchFocused && searchQuery.trim().length > 0 && (
                <div className="absolute left-0 right-0 top-full mt-1.5 z-50 rounded-xl border border-border bg-popover p-1.5 shadow-elevated">
                  {searchResults.length === 0 ? (
                    <div className="px-2.5 py-2 text-xs text-muted-foreground">
                      No loaded cases or lines match “{searchQuery}”.
                    </div>
                  ) : (
                    searchResults.map((res: any) => (
                      <button
                        key={res.id}
                        type="button"
                        onMouseDown={() => {
                          setSearchQuery("");
                          navigate(res.to);
                        }}
                        className="w-full text-left rounded-lg px-2.5 py-2 hover:bg-hover transition-colors"
                      >
                        <div className="text-xs font-semibold text-foreground truncate">{res.title}</div>
                        <div className="text-[11px] text-muted-foreground">{res.meta}</div>
                      </button>
                    ))
                  )}
                </div>
              )}
            </div>
          </div>

          {/* Plant Provenance, Clock & SSE Status */}
          <div className="hidden sm:flex items-center gap-2 flex-wrap">
            <DataSourceIndicator kind={board?.plant?.is_synthetic === false ? "live" : "synthetic"} />
            <LastUpdatedIndicator timestamp={sim?.sim_time_local} timezone={tzLabel} />
            <ConnectionStatus
              connected={sseConnected}
              lastUpdated={sim?.sim_time_local}
              isSynthetic={board?.plant?.is_synthetic !== false}
            />
          </div>

          <div className="flex-1" />

          {/* Compact Replay Controls Pill */}
          <div
            className="hidden xl:flex items-center gap-1 rounded-xl border border-border bg-panel px-1.5 py-1"
            aria-label="Synthetic scenario replay controls"
          >
            <span className="text-[11px] font-medium text-muted-foreground px-1.5 max-w-[130px] truncate">
              {sim?.scenario_key || "normal"}
            </span>
            <Button
              size="sm"
              variant="default"
              disabled={busy}
              onClick={() =>
                handleReplayAction(
                  () => api.replayStart("compressor_full_recovery", false, role, plantId),
                  `Started compressed-air disruption on ${plantId}`
                )
              }
              title="Run primary compressed-air scenario"
            >
              <Play className="w-3 h-3" /> Run AC-01
            </Button>
            <Button
              size="sm"
              variant="ghost"
              disabled={busy}
              onClick={() => handleReplayAction(() => api.replayStep(role, plantId), "Advanced replay step")}
              title="Step replay clock"
            >
              <StepForward className="w-3 h-3" /> Step
            </Button>
            <Button
              size="sm"
              variant="ghost"
              disabled={busy}
              onClick={() =>
                handleReplayAction(
                  () => (sim?.status === "paused" ? api.replayResume(role, plantId) : api.replayPause(role, plantId)),
                  sim?.status === "paused" ? "Replay resumed" : "Replay paused"
                )
              }
              title="Pause or resume replay"
            >
              <Pause className="w-3 h-3" /> {sim?.status === "paused" ? "Resume" : "Pause"}
            </Button>
            <Button
              size="sm"
              variant="ghost"
              disabled={busy}
              onClick={() => handleReplayAction(() => api.replayReset(role, plantId), "Reset synthetic plant to baseline")}
              title="Reset baseline"
            >
              <RotateCcw className="w-3 h-3" />
            </Button>
            <Button
              size="sm"
              variant={sim?.live_stream_active ? "success" : "outline"}
              disabled={busy}
              onClick={() =>
                handleReplayAction(
                  () => api.toggleLiveStream(!sim?.live_stream_active, role, plantId),
                  sim?.live_stream_active ? "Live telemetry stream paused" : "Continuous synthetic telemetry active"
                )
              }
              title="Toggle continuous synthetic ticker"
            >
              <Radio className="w-3 h-3" /> {sim?.live_stream_active ? "Live" : "Off"}
            </Button>
          </div>

          {/* Right Action Cluster: Notifications, Theme Switcher, Ask SmartPlant */}
          <div className="flex items-center gap-1.5">
            <DropdownMenu
              header={
                <div className="flex items-center justify-between text-xs font-semibold text-foreground">
                  <span>Plant Notifications</span>
                  <span className="text-[11px] text-muted-foreground tabular-nums-data">
                    {notifications.length} recent
                  </span>
                </div>
              }
              items={notificationItems}
              trigger={
                <Button variant="outline" size="icon-sm" aria-label="Notifications" className="relative">
                  <Bell className="w-4 h-4" />
                  {notifications.length > 0 && (
                    <span className="absolute -top-1 -right-1 h-4 min-w-[16px] rounded-full bg-critical text-white text-[10px] font-bold flex items-center justify-center px-1 tabular-nums-data">
                      {Math.min(9, notifications.length)}
                    </span>
                  )}
                </Button>
              }
            />

            <DropdownMenu
              header={
                <div className="text-[11px] font-semibold text-muted-foreground uppercase tracking-wider">
                  Appearance Theme
                </div>
              }
              items={themeMenuItems}
              trigger={
                <Button
                  variant="outline"
                  size="icon-sm"
                  aria-label="Switch color theme"
                  title={`Theme: ${resolvedTheme === "dark" ? "Midnight Frost" : "Arctic Precision"}`}
                >
                  {resolvedTheme === "dark" ? (
                    <Moon className="w-4 h-4 text-primary" />
                  ) : (
                    <Sun className="w-4 h-4 text-warning" />
                  )}
                </Button>
              }
            />

            <Button size="sm" variant="ai" onClick={() => setCopilotOpen(true)}>
              <Sparkles className="w-3.5 h-3.5" />
              <span className="hidden sm:inline">Ask SmartPlant</span>
            </Button>
          </div>
        </header>

        {/* Main Workspace Content */}
        <main className="flex-1 min-w-0 w-full pb-6">
          <AnimatePresence mode="wait">
            <motion.div
              className="w-full"
              initial={{ opacity: 0, y: 6 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ duration: 0.16 }}
            >
              <Outlet />
            </motion.div>
          </AnimatePresence>
        </main>
      </div>

      {toast && (
        <div
          role="status"
          aria-live="polite"
          className="fixed bottom-4 right-4 z-50 rounded-xl border border-primary/40 bg-surface px-4 py-2.5 text-xs font-medium text-foreground shadow-elevated"
        >
          {toast}
        </div>
      )}

      {copilotOpen && <CopilotDrawer onClose={() => setCopilotOpen(false)} />}
    </div>
  );
}
