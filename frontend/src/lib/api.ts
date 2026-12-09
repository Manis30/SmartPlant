export const VALID_ROLES = [
  "Shift Lead",
  "Maintenance Lead",
  "Energy Manager",
  "Workforce Manager",
  "EHS Officer",
  "Department Manager",
  "Plant Head",
  "System Administrator",
] as const;

export type DemoRole = (typeof VALID_ROLES)[number];

const API_BASE = "/api/v1";

async function request<T>(
  path: string,
  options: RequestInit = {},
  role: string = "Shift Lead"
): Promise<T> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    "X-Demo-Role": role,
    "X-Demo-Actor": role,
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
  health: () => request<any>("/health"),
  operationsBoard: (role: string) => request<any>("/operations/board", {}, role),
  listCases: (role: string) => request<any[]>("/cases", {}, role),
  getCase: (id: string, role: string) => request<any>(`/cases/${encodeURIComponent(id)}`, {}, role),
  ackCase: (id: string, role: string) =>
    request<any>(`/cases/${encodeURIComponent(id)}/ack`, { method: "POST" }, role),
  approveCase: (id: string, decision: string, comment: string, role: string) =>
    request<any>(
      `/cases/${encodeURIComponent(id)}/approve`,
      { method: "POST", body: JSON.stringify({ decision, comment }) },
      role
    ),
  updateAction: (
    caseId: string,
    actionId: string,
    operation: string,
    note: string,
    role: string,
    evidenceDesc?: string
  ) =>
    request<any>(
      `/cases/${encodeURIComponent(caseId)}/actions/${encodeURIComponent(actionId)}`,
      {
        method: "POST",
        body: JSON.stringify({ operation, note, evidence_desc: evidenceDesc }),
      },
      role
    ),
  verifyCase: (id: string, role: string) =>
    request<any>(`/cases/${encodeURIComponent(id)}/verify`, { method: "POST" }, role),
  actionQueue: (role: string) => request<any>("/actions/queue", {}, role),
  checkSlas: (role: string) => request<any>("/slas/check", { method: "POST" }, role),

  injectUtility: (payload: any, role: string) =>
    request<any>("/events/utility", { method: "POST", body: JSON.stringify(payload) }, role),

  energyOverview: (role: string) => request<any>("/energy/overview", {}, role),
  evaluateMv: (mvId: string, forceInsufficient: boolean, role: string) =>
    request<any>(
      `/energy/mv/${encodeURIComponent(mvId)}/evaluate?force_insufficient_window=${forceInsufficient}`,
      { method: "POST" },
      role
    ),
  triggerEnergy: (payload: any, role: string) =>
    request<any>("/energy/trigger", { method: "POST", body: JSON.stringify(payload) }, role),

  workforceOverview: (shiftId: string | null, role: string) =>
    request<any>(`/workforce/overview${shiftId ? `?shift_id=${shiftId}` : ""}`, {}, role),
  searchCandidates: (skill: string, shiftId: string, lineId: string, needLoto: boolean, role: string) =>
    request<any>(
      `/workforce/candidates?skill=${encodeURIComponent(skill)}&shift_id=${encodeURIComponent(shiftId)}&line_id=${encodeURIComponent(lineId)}&need_loto=${needLoto}`,
      {},
      role
    ),
  reportAbsence: (employeeId: string, reason: string, role: string) =>
    request<any>(
      "/workforce/absence",
      { method: "POST", body: JSON.stringify({ employee_id: employeeId, reason }) },
      role
    ),

  ehsIncidents: (role: string) => request<any>("/ehs/incidents", {}, role),
  reportEhs: (payload: any, role: string) =>
    request<any>("/ehs/incidents", { method: "POST", body: JSON.stringify(payload) }, role),
  clearEhs: (ehsId: string, role: string) =>
    request<any>(`/ehs/incidents/${encodeURIComponent(ehsId)}/clear`, { method: "POST" }, role),

  listHandovers: (role: string) => request<any[]>("/handovers", {}, role),
  createHandover: (role: string) => request<any>("/handovers", { method: "POST" }, role),

  scenarios: (role: string) => request<any[]>("/replay/scenarios", {}, role),
  replayState: (role: string) => request<any>("/replay/state", {}, role),
  replayStart: (scenarioKey: string, autoComplete: boolean, role: string) =>
    request<any>(
      "/replay/start",
      { method: "POST", body: JSON.stringify({ scenario_key: scenarioKey, auto_complete: autoComplete }) },
      role
    ),
  replayStep: (role: string) => request<any>("/replay/step", { method: "POST" }, role),
  replayPause: (role: string) => request<any>("/replay/pause", { method: "POST" }, role),
  replayResume: (role: string) => request<any>("/replay/resume", { method: "POST" }, role),
  replayReset: (role: string) => request<any>("/replay/reset", { method: "POST" }, role),

  getConfig: (role: string) => request<any>("/config", {}, role),
  updateThreshold: (key: string, valueNum: number | null, valueText: string | null, role: string) =>
    request<any>(
      "/config/thresholds",
      { method: "PUT", body: JSON.stringify({ key, value_num: valueNum, value_text: valueText }) },
      role
    ),
  updatePriorityWeights: (weights: any, role: string) =>
    request<any>("/config/priority-weights", { method: "PUT", body: JSON.stringify(weights) }, role),
  updateMeterBoundary: (id: string, supportsIdle: boolean, supportsMv: boolean, role: string) =>
    request<any>(
      `/config/meter-boundaries/${encodeURIComponent(id)}`,
      { method: "PUT", body: JSON.stringify({ supports_idle_calc: supportsIdle, supports_mv: supportsMv }) },
      role
    ),

  copilotChat: (message: string, caseId: string | null, sessionId: string | null, role: string) =>
    request<any>(
      "/copilot/chat",
      { method: "POST", body: JSON.stringify({ message, case_id: caseId, session_id: sessionId }) },
      role
    ),
};
