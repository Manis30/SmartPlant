export const VALID_ROLES = [
  "Workforce Coordinator",
  "Production Line Supervisor",
  "Plant Manager",
] as const;

export type DemoRole = (typeof VALID_ROLES)[number];

const API_BASE = "/api/v1";

async function request<T>(
  path: string,
  options: RequestInit = {},
  role: string = "Production Line Supervisor",
  plantId: string = "PL-01"
): Promise<T> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    "X-Demo-Role": role,
    "X-Demo-Actor": role,
    "X-Plant-Id": plantId,
    ...(options.headers as Record<string, string> | undefined),
  };

  const resp = await fetch(`${API_BASE}${path}`, {
    ...options,
    headers,
  });

  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try {
      const errBody = await resp.json();
      if (errBody?.detail) detail = String(errBody.detail);
    } catch {
      // ignore json parse error
    }
    throw new Error(detail);
  }
  return (await resp.json()) as T;
}

export const api = {
  health: (plantId: string = "PL-01") => request<any>("/health", {}, "Production Line Supervisor", plantId),
  ready: () => request<any>("/ready"),
  listPlants: () => request<any[]>("/plants"),
  adapterContracts: (role: string, plantId: string = "PL-01") =>
    request<any>("/adapters/contracts", {}, role, plantId),
  valueSummary: (role: string, plantId: string = "PL-01") =>
    request<any>("/operations/value-summary", {}, role, plantId),
  dataReadiness: (role: string, plantId: string = "PL-01", signal?: AbortSignal) =>
    request<any>("/data-readiness", { signal }, role, plantId),

  operationsBoard: (role: string, plantId: string = "PL-01", signal?: AbortSignal) =>
    request<any>("/operations/board", { signal }, role, plantId),
  dailyProductionReport: (role: string, plantId: string = "PL-01", signal?: AbortSignal) =>
    request<any>("/production/daily-report", { signal }, role, plantId),
  listCases: (role: string, plantId: string = "PL-01") =>
    request<any[]>("/cases", {}, role, plantId),
  getCase: (id: string, role: string, plantId: string = "PL-01") =>
    request<any>(`/cases/${encodeURIComponent(id)}`, {}, role, plantId),
  ackCase: (id: string, role: string, plantId: string = "PL-01") =>
    request<any>(`/cases/${encodeURIComponent(id)}/ack`, { method: "POST" }, role, plantId),
  approveCase: (id: string, decision: string, comment: string, role: string, plantId: string = "PL-01", approvalId?: string) =>
    request<any>(
      `/cases/${encodeURIComponent(id)}/approve`,
      { method: "POST", body: JSON.stringify({ decision, comment, approval_id: approvalId }) },
      role,
      plantId
    ),
  updateAction: (
    caseId: string,
    actionId: string,
    operation: string,
    note: string,
    role: string,
    evidenceDesc?: string,
    plantId: string = "PL-01"
  ) =>
    request<any>(
      `/cases/${encodeURIComponent(caseId)}/actions/${encodeURIComponent(actionId)}`,
      {
        method: "POST",
        body: JSON.stringify({ operation, note, evidence_desc: evidenceDesc }),
      },
      role,
      plantId
    ),
  verifyCase: (id: string, role: string, plantId: string = "PL-01") =>
    request<any>(`/cases/${encodeURIComponent(id)}/verify`, { method: "POST" }, role, plantId),
  actionQueue: (role: string, plantId: string = "PL-01", signal?: AbortSignal) =>
    request<any>("/actions/queue", { signal }, role, plantId),
  checkSlas: (role: string, plantId: string = "PL-01") =>
    request<any>("/slas/check", { method: "POST" }, role, plantId),

  injectUtility: (payload: any, role: string, plantId: string = "PL-01") =>
    request<any>("/events/utility", { method: "POST", body: JSON.stringify(payload) }, role, plantId),

  energyOverview: (role: string, plantId: string = "PL-01", signal?: AbortSignal) =>
    request<any>("/energy/overview", { signal }, role, plantId),
  evaluateMv: (mvId: string, forceInsufficient: boolean, role: string, plantId: string = "PL-01") =>
    request<any>(
      `/energy/mv/${encodeURIComponent(mvId)}/evaluate?force_insufficient_window=${forceInsufficient}`,
      { method: "POST" },
      role,
      plantId
    ),
  triggerEnergy: (payload: any, role: string, plantId: string = "PL-01") =>
    request<any>("/energy/trigger", { method: "POST", body: JSON.stringify(payload) }, role, plantId),

  workforceOverview: (shiftId: string | null, role: string, plantId: string = "PL-01", signal?: AbortSignal) =>
    request<any>(`/workforce/overview${shiftId ? `?shift_id=${shiftId}` : ""}`, { signal }, role, plantId),
  workforceAnalytics: (role: string, plantId: string = "PL-01", signal?: AbortSignal) =>
    request<any>("/workforce/analytics", { signal }, role, plantId),
  searchCandidates: (
    skill: string,
    shiftId: string,
    lineId: string,
    needLoto: boolean,
    role: string,
    plantId: string = "PL-01"
  ) =>
    request<any>(
      `/workforce/candidates?skill=${encodeURIComponent(skill)}&shift_id=${encodeURIComponent(shiftId)}&line_id=${encodeURIComponent(lineId)}&need_loto=${needLoto}`,
      {},
      role,
      plantId
    ),
  reportAbsence: (employeeId: string, reason: string, role: string, plantId: string = "PL-01") =>
    request<any>(
      "/workforce/absence",
      { method: "POST", body: JSON.stringify({ employee_id: employeeId, reason }) },
      role,
      plantId
    ),

  ehsIncidents: (role: string, plantId: string = "PL-01", signal?: AbortSignal) =>
    request<any>("/ehs/incidents", { signal }, role, plantId),
  ehsPermits: (role: string, plantId: string = "PL-01", signal?: AbortSignal) =>
    request<any>("/ehs/permits", { signal }, role, plantId),
  reportEhs: (payload: any, role: string, plantId: string = "PL-01") =>
    request<any>("/ehs/incidents", { method: "POST", body: JSON.stringify(payload) }, role, plantId),
  clearEhs: (ehsId: string, role: string, plantId: string = "PL-01") =>
    request<any>(`/ehs/incidents/${encodeURIComponent(ehsId)}/clear`, { method: "POST" }, role, plantId),

  listHandovers: (role: string, plantId: string = "PL-01") =>
    request<any[]>("/handovers", {}, role, plantId),
  createHandover: (role: string, plantId: string = "PL-01") =>
    request<any>("/handovers", { method: "POST" }, role, plantId),

  scenarios: (role: string, plantId: string = "PL-01") =>
    request<any[]>("/replay/scenarios", {}, role, plantId),
  replayState: (role: string, plantId: string = "PL-01") =>
    request<any>("/replay/state", {}, role, plantId),
  replayStart: (scenarioKey: string, autoComplete: boolean, role: string, plantId: string = "PL-01") =>
    request<any>(
      "/replay/start",
      { method: "POST", body: JSON.stringify({ scenario_key: scenarioKey, auto_complete: autoComplete }) },
      role,
      plantId
    ),
  replayStep: (role: string, plantId: string = "PL-01") =>
    request<any>("/replay/step", { method: "POST" }, role, plantId),
  replayPause: (role: string, plantId: string = "PL-01") =>
    request<any>("/replay/pause", { method: "POST" }, role, plantId),
  replayResume: (role: string, plantId: string = "PL-01") =>
    request<any>("/replay/resume", { method: "POST" }, role, plantId),
  replayReset: (role: string, plantId: string = "PL-01") =>
    request<any>("/replay/reset", { method: "POST" }, role, plantId),
  toggleLiveStream: (active: boolean, role: string, plantId: string = "PL-01") =>
    request<any>("/replay/live", { method: "POST", body: JSON.stringify({ active }) }, role, plantId),

  getConfig: (role: string, plantId: string = "PL-01", signal?: AbortSignal) =>
    request<any>("/config", { signal }, role, plantId),
  updateThreshold: (
    key: string,
    valueNum: number | null,
    valueText: string | null,
    role: string,
    plantId: string = "PL-01"
  ) =>
    request<any>(
      "/config/thresholds",
      { method: "PUT", body: JSON.stringify({ key, value_num: valueNum, value_text: valueText }) },
      role,
      plantId
    ),
  updatePriorityWeights: (weights: any, role: string, plantId: string = "PL-01") =>
    request<any>("/config/priority-weights", { method: "PUT", body: JSON.stringify(weights) }, role, plantId),
  updateMeterBoundary: (
    id: string,
    supportsIdle: boolean,
    supportsMv: boolean,
    role: string,
    plantId: string = "PL-01"
  ) =>
    request<any>(
      `/config/meter-boundaries/${encodeURIComponent(id)}`,
      { method: "PUT", body: JSON.stringify({ supports_idle_calc: supportsIdle, supports_mv: supportsMv }) },
      role,
      plantId
    ),

  copilotChat: (
    message: string,
    caseId: string | null,
    sessionId: string | null,
    role: string,
    plantId: string = "PL-01"
  ) =>
    request<any>(
      "/copilot/chat",
      { method: "POST", body: JSON.stringify({ message, case_id: caseId, session_id: sessionId }) },
      role,
      plantId
    ),
};
