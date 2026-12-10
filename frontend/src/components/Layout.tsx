import React, { useState } from "react";
import { NavLink, Outlet } from "react-router-dom";
import {
  Activity,
  Bot,
  CheckSquare,
  ClipboardList,
  Cpu,
  Flame,
  LayoutDashboard,
  Pause,
  Play,
  Radio,
  RotateCcw,
  ShieldCheck,
  Sliders,
  StepForward,
  Users,
  Zap,
} from "lucide-react";
import { motion, AnimatePresence } from "framer-motion";
import { usePlant } from "@/context/PlantContext";
import { api, VALID_ROLES, DemoRole } from "@/lib/api";
import { fmtLocalTime } from "@/lib/utils";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { CopilotDrawer } from "@/components/CopilotDrawer";

const NAV_ITEMS = [
  { to: "/", label: "Operations Board", icon: LayoutDashboard },
  { to: "/incidents", label: "Incident Workspace", icon: ClipboardList },
  { to: "/actions", label: "Action Queue", icon: CheckSquare },
  { to: "/recovery", label: "Recovery Check", icon: Activity },
  { to: "/energy", label: "Energy Follow-up", icon: Zap },
  { to: "/workforce", label: "Workforce", icon: Users },
  { to: "/ehs", label: "EHS", icon: Flame },
  { to: "/handover", label: "Shift Handover", icon: Cpu },
  { to: "/replay", label: "Replay & Config", icon: Sliders },
];

export function Layout() {
  const { role, setRole, plantId, setPlantId, plants, board, sseConnected, refresh, toast, showToast } = usePlant();
  const [copilotOpen, setCopilotOpen] = useState(false);
  const [busy, setBusy] = useState(false);

  const sim = board?.simulation;
  const kpis = board?.kpis;
  const openCases = kpis?.open_cases ?? 0;
  const tzLabel = board?.plant?.timezone || "Asia/Kolkata";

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

  return (
    <div className="min-h-screen flex flex-col bg-background text-foreground">
      {/* Top Operator Bar */}
      <header className="sticky top-0 z-30 border-b border-border bg-card/95 backdrop-blur px-4 py-2.5 flex flex-wrap items-center gap-2.5">
        <div className="flex items-center gap-2.5 mr-2">
          <div className="h-8 w-8 rounded-lg bg-primary text-primary-foreground flex items-center justify-center font-bold text-sm shadow">
            SP
          </div>
          <div>
            <div className="flex items-center gap-2">
              <span className="font-semibold text-sm tracking-tight">SmartPlant AI</span>
              <Badge variant="purple">Synthetic Demo</Badge>
              <Badge variant="info">
                <ShieldCheck className="w-3 h-3 mr-1" />
                Advisory Only · No PLC Writes
              </Badge>
            </div>
            <p className="text-[11px] text-muted-foreground">
              {board?.plant?.name || "Nexus Precision Manufacturing — Plant 01"} ({tzLabel} · {board?.plant?.currency_code || "INR"})
            </p>
          </div>
        </div>

        <div className="flex items-center gap-2 text-xs bg-secondary/70 border border-border rounded-md px-2.5 py-1">
          <span className="text-muted-foreground">Sim Time ({tzLabel.split("/").pop()}):</span>
          <span className="font-mono font-semibold text-foreground">
            {fmtLocalTime(sim?.sim_time_local)}
          </span>
          <span className={`h-2 w-2 rounded-full ${sseConnected ? "bg-emerald-400" : "bg-amber-400"}`} title={sseConnected ? "SSE live connected" : "SSE reconnecting"} />
        </div>

        {/* Quick Replay Controls */}
        <div className="flex items-center gap-1 bg-secondary/40 border border-border rounded-md px-1.5 py-1">
          <span className="text-[11px] text-muted-foreground px-1">
            {sim?.scenario_key || "normal_operation"} ({sim?.status || "idle"})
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
            title="Start Primary Compressed-Air Scenario"
          >
            <Play className="w-3 h-3" /> Run AC-01
          </Button>
          <Button
            size="sm"
            disabled={busy}
            onClick={() =>
              handleReplayAction(() => api.replayStep(role, plantId), "Advanced replay step")
            }
            title="Step replay"
          >
            <StepForward className="w-3 h-3" /> Step
          </Button>
          <Button
            size="sm"
            disabled={busy}
            onClick={() =>
              handleReplayAction(
                () => (sim?.status === "paused" ? api.replayResume(role, plantId) : api.replayPause(role, plantId)),
                sim?.status === "paused" ? "Replay resumed" : "Replay paused"
              )
            }
          >
            <Pause className="w-3 h-3" /> {sim?.status === "paused" ? "Resume" : "Pause"}
          </Button>
          <Button
            size="sm"
            disabled={busy}
            onClick={() => handleReplayAction(() => api.replayReset(role, plantId), "Reset synthetic plant to baseline")}
            title="Reset baseline"
          >
            <RotateCcw className="w-3 h-3" /> Reset
          </Button>
          <Button
            size="sm"
            variant={sim?.live_stream_active ? "success" : "outline"}
            disabled={busy}
            onClick={() =>
              handleReplayAction(
                () => api.toggleLiveStream(!sim?.live_stream_active, role, plantId),
                sim?.live_stream_active ? "Live telemetry stream paused" : "Continuous synthetic telemetry stream active"
              )
            }
            title="Toggle continuous synthetic telemetry ticker"
          >
            <Radio className="w-3 h-3" /> {sim?.live_stream_active ? "Live On" : "Live Off"}
          </Button>
        </div>

        <div className="flex-1" />

        {/* Plant Profile Switch */}
        {plants.length > 0 && (
          <div className="flex items-center gap-1.5 bg-sky-950/30 border border-sky-700/40 rounded-md px-2 py-1">
            <span className="text-[11px] font-medium text-sky-300">Plant:</span>
            <select
              aria-label="Plant Profile Switch"
              value={plantId}
              onChange={(e) => setPlantId(e.target.value)}
              className="bg-background border border-border rounded px-2 py-0.5 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary"
            >
              {plants.map((p: any) => (
                <option key={p.id} value={p.id}>
                  {p.id} · {p.short_name} ({p.currency_code})
                </option>
              ))}
            </select>
          </div>
        )}

        {/* Synthetic Role Switch */}
        <div className="flex items-center gap-1.5 bg-amber-950/30 border border-amber-700/40 rounded-md px-2 py-1">
          <span className="text-[11px] font-medium text-amber-300">Synthetic Role Switch:</span>
          <select
            aria-label="Synthetic Role Switch"
            value={role}
            onChange={(e) => setRole(e.target.value as DemoRole)}
            className="bg-background border border-border rounded px-2 py-0.5 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary"
          >
            {VALID_ROLES.map((r) => (
              <option key={r} value={r}>
                {r}
              </option>
            ))}
          </select>
        </div>

        <Button size="sm" variant="outline" onClick={() => setCopilotOpen(true)}>
          <Bot className="w-3.5 h-3.5 text-primary" /> Advisory Copilot
        </Button>
      </header>

      {/* Main Body */}
      <div className="flex-1 flex min-h-0">
        <aside className="w-52 shrink-0 border-r border-border bg-card/50 p-2.5 hidden md:flex flex-col gap-1">
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            return (
              <NavLink
                key={item.to}
                to={item.to}
                end={item.to === "/"}
                className={({ isActive }) =>
                  `flex items-center gap-2.5 px-3 py-2 rounded-md text-xs font-medium transition-colors ${
                    isActive
                      ? "bg-primary/15 text-primary border border-primary/30"
                      : "text-muted-foreground hover:bg-accent hover:text-foreground"
                  }`
                }
              >
                <Icon className="w-4 h-4 shrink-0" />
                <span className="truncate">{item.label}</span>
                {item.to === "/incidents" && openCases > 0 && (
                  <span className="ml-auto rounded-full bg-rose-600 text-white px-1.5 py-0.2 text-[10px]">
                    {openCases}
                  </span>
                )}
              </NavLink>
            );
          })}
          <div className="mt-auto pt-3 border-t border-border text-[11px] text-muted-foreground px-2 space-y-1">
            <div>All telemetry, orders, rosters & savings are synthetic demo data.</div>
            <div>Config v{board?.plant?.config_version ?? 1} · UTC DB / {tzLabel.split("/").pop()} UI</div>
          </div>
        </aside>

        {/* Mobile Nav */}
        <div className="md:hidden fixed bottom-0 left-0 right-0 z-30 border-t border-border bg-card flex overflow-x-auto px-2 py-1.5 gap-1">
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            return (
              <NavLink
                key={item.to}
                to={item.to}
                end={item.to === "/"}
                className={({ isActive }) =>
                  `flex items-center gap-1 px-2.5 py-1.5 rounded text-[11px] whitespace-nowrap ${
                    isActive ? "bg-primary/20 text-primary" : "text-muted-foreground"
                  }`
                }
              >
                <Icon className="w-3.5 h-3.5" />
                <span>{item.label}</span>
              </NavLink>
            );
          })}
        </div>

        <main className="flex-1 overflow-auto p-4 md:p-6 pb-20 md:pb-6">
          <AnimatePresence mode="wait">
            <motion.div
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
        <div className="fixed bottom-4 right-4 z-50 bg-card border border-primary/50 text-foreground px-3.5 py-2 rounded-lg shadow-lg text-xs">
          {toast}
        </div>
      )}

      {copilotOpen && <CopilotDrawer onClose={() => setCopilotOpen(false)} />}
    </div>
  );
}
