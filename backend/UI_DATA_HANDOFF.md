# SmartPlant Backend UI Data Handoff

> **Boundary Notice**: All workforce, vendor, absence, and attrition datasets returned by these endpoints are **synthetic demo data** stored in PostgreSQL. Production deployments require read-only/webhook integrations to customer HRMS (demographics, attendance, separations) and Vendor Management Systems (VMS/contractor rosters).

---

## 1. Workforce Analytics Endpoint

### `GET /api/v1/workforce/analytics`

Returns SQL-aggregated, plant-scoped synthetic workforce analytics using plant-local timezone boundaries (`Plant.timezone`) converted to UTC.

#### Headers
- `X-Plant-Id`: Plant identifier (e.g. `PL-01`, `PL-02`). Defaults to `PL-01` when omitted.
- `X-Demo-Role` / `X-Demo-Actor`: Demo role context headers.

#### Query Parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| `start_date` | `YYYY-MM-DD` (optional) | `end_date - 365 days` | Inclusive start date in plant-local timezone |
| `end_date` | `YYYY-MM-DD` (optional) | Current simulation local date | Inclusive end date in plant-local timezone |
| `interval` | `"day" \| "month" \| "year"` | `"month"` | SQL `date_trunc` bucket granularity for trend series |
| `shift_id` | `string` (optional) | `null` | Filter employees, absences, attritions, and shift/line coverage by shift |
| `line_id` | `string` (optional) | `null` | Filter employees, absences, attritions, and line coverage by production line |
| `vendor_id` | `string` (optional) | `null` | Filter by vendor ID (e.g. `PL01-VND-01`) |
| `employment_type` | `"direct" \| "contractor"` (optional) | `null` | Filter by employment type |
| `page` | `integer >= 1` | `1` | Stable 1-based page number for `employees.items` |
| `page_size` | `integer (1..100)` | `25` | Page size for `employees.items` (`ORDER BY id ASC`) |

#### Response Contract

```json
{
  "plant_id": "PL-01",
  "plant_name": "SmartPlant Pune Precision Machining (Synthetic)",
  "timezone": "Asia/Kolkata",
  "currency_code": "INR",
  "currency_symbol": "₹",
  "is_synthetic": true,
  "filters": {
    "start_date": "2025-12-09",
    "end_date": "2026-12-09",
    "window_start_utc": "2025-12-08T18:30:00+00:00",
    "window_end_exclusive_utc": "2026-12-09T18:30:00+00:00",
    "interval": "month",
    "shift_id": null,
    "line_id": null,
    "vendor_id": null,
    "employment_type": null
  },
  "headcount": {
    "total_employees": 150,
    "direct_employees": 113,
    "contractor_employees": 37,
    "available_now": 127,
    "on_leave": 5,
    "marked_absent": 0
  },
  "gender_breakdown": {
    "status": "available",
    "male": 103,
    "female": 38,
    "unknown": 9,
    "aggregate_only": true,
    "is_synthetic": true,
    "reason": "Aggregate demographic counts only (synthetic demo); gender is never exposed per employee or used in staffing eligibility, ranking, or recommendations."
  },
  "vendor_summary": {
    "total_vendors": 5,
    "total_vendor_workforce": 37,
    "vendors": [
      {
        "vendor_id": "PL01-VND-01",
        "vendor_code": "VND-PL01-01",
        "name": "Precision Pneumatics & Air Systems (Synthetic)",
        "specialty": "Compressed Air & Utility Maintenance",
        "active": true,
        "active_employees": 8,
        "contract_headcount_cap": 15,
        "utilization_pct": 53.3,
        "remaining_capacity": 7,
        "absences_in_window": 2,
        "attritions_in_window": 1,
        "hourly_rate": 480.0,
        "currency_code": "INR",
        "sla_response_hours": 2.0,
        "is_synthetic": true
      }
    ]
  },
  "absences": {
    "total_absences": 18,
    "planned_absences": 6,
    "unplanned_absences": 12,
    "unplanned_share_pct": 66.7,
    "by_category": [
      { "category": "sick_leave", "total": 6, "unplanned": 6 }
    ],
    "trend": [
      { "period": "2026-12", "total": 5, "planned": 1, "unplanned": 4 }
    ]
  },
  "attrition": {
    "total_separations": 7,
    "voluntary_separations": 6,
    "involuntary_or_contract_end": 1,
    "attrition_rate_pct": 4.75,
    "numerator": 7,
    "denominator": 147.5,
    "start_headcount": 145,
    "end_headcount": 150,
    "calculation_method": "(separations_in_window / average_headcount) * 100 where average_headcount = (matched_headcount_at_window_start + matched_headcount_at_window_end) / 2",
    "by_category": [
      { "category": "voluntary_resignation", "count": 4 },
      { "category": "contract_end", "count": 2 }
    ],
    "trend": [
      { "period": "2026-12", "total": 1, "voluntary": 1, "involuntary_or_contract_end": 0 }
    ]
  },
  "coverage": {
    "plant": {
      "active_employees": 150,
      "available_now": 127,
      "target_available": 108,
      "gap": 0,
      "coverage_pct": 100.0,
      "default_min_operators_per_line": 4
    },
    "by_shift": [
      {
        "shift_id": "SH-A",
        "shift_name": "Shift A (Morning)",
        "headcount": 50,
        "available": 42,
        "direct": 38,
        "contractor": 12,
        "target_available": 36,
        "gap": 0,
        "coverage_pct": 116.7
      }
    ],
    "by_line": [
      {
        "line_id": "LN-1",
        "line_name": "CNC Line 1",
        "shift_id": "SH-A",
        "headcount": 12,
        "available": 10,
        "direct": 9,
        "contractor": 3,
        "target_available": 10,
        "gap": 0,
        "status": "covered"
      }
    ]
  },
  "staffing_risk": {
    "plant_id": "PL-01",
    "evaluated_at_utc": "2026-12-09T04:15:00+00:00",
    "target_shift": "SH-A",
    "risk_level": "medium",
    "risk_score": 45,
    "evidence": [],
    "identified_gaps": [],
    "metrics_window": {
      "unplanned_absences_30d": 4,
      "separations_90d": 4,
      "eligible_internal_candidates": 8,
      "vendor_headroom_count": 5
    },
    "recommended_options": [
      {
        "option_type": "internal_candidate_coverage",
        "employee_id": "E041",
        "employee_name": "...",
        "kind": "on_shift",
        "reason": "...",
        "evidence": [],
        "confidence": 0.9,
        "expected_benefit": "...",
        "constraints_and_risks": "...",
        "owner": "HR / Shift Planner",
        "approval_required": true,
        "restricted_action_type": "reassignment",
        "advisory_only": true
      }
    ],
    "advisory_note": "Deterministic Workforce Agent assessment only (gender excluded); overtime, reassignment, and vendor/roster changes require human approval and no HRMS/vendor writes occur."
  },
  "employees": {
    "items": [],
    "pagination": {
      "page": 1,
      "page_size": 25,
      "total": 150,
      "total_pages": 6,
      "order_by": "id ASC"
    }
  },
  "integration_notice": "Synthetic analytics dataset only; production deployment requires customer HRMS attendance/attrition feeds and vendor VMS sync."
}
```

### Attrition Field Notes for UI Consumers
- **`attrition.attrition_rate_pct`**: Percentage rounded to 2 decimal places, or `null` when `denominator == 0` (never returns `0` or fabricated rates when headcount denominator is zero).
- **`attrition.denominator` & `calculation_method`**: Always surface both `numerator` (`total_separations`) and `denominator` (`average_headcount = (start_headcount + end_headcount) / 2`) in KPI tooltips so operators see how separations were normalized across the filtered window.
- **`gender_breakdown`**: When `Plant.workforce_demographics_approved` is `true` and non-null gender records exist for the selected filters, returns `status: "available"` with aggregate SQL counts (`male`, `female`, `unknown`, `aggregate_only: true`). When unapproved or no records exist, returns `status: "unavailable"` with `male: null`, `female: null`, `unknown: null` — UI should display `"Unavailable"` rather than `0`. Gender is **never** included in per-employee objects (`employees.items`, `employees_sample`, `/workforce/candidates`).

---

## 2. Additive Fields on Existing Workforce Endpoints

- **`GET /api/v1/workforce/overview`**:
  - Preserves all existing response keys (`plant_id`, `currency_code`, `currency_symbol`, `target_shift`, `shifts`, `staffing`, `candidate_evals`, `employees_sample`).
  - Now excludes inactive/separated historical employees (`Employee.is_active == True`) from active staffing and `employees_sample`.
  - Adds `employment_type` and `vendor_id` to each entry in `employees_sample`.
  - Adds top-level `workforce_risk` (`assess_workforce_staffing_risk(...)`).
- **`POST /api/v1/workforce/absence`**:
  - Preserves request and response contracts (`event_ts_utc`, `source_system`, `planned`, and `category` added as optional fields).
  - Now also idempotently persists a dated `WorkforceAbsenceRecord` linked to `case_id` and records staffing-risk/vendor metrics on the case `AgentFinding` and `options_compared`.

---

## 3. Unified Workforce Change Event Intake (`POST /api/v1/workforce/events`)

Accepts plant-scoped (`X-Plant-Id`), idempotent workforce operational events (`absence`, `separation`, `vendor_capacity_change`) with preserved `source_system` and `event_ts_utc`:

- **Request Body (`WorkforceChangeEventRequest`)**:
  - `event_type`: `"absence" | "separation" | "vendor_capacity_change"`
  - `idempotency_key`: required unique string
  - `source_system`: source system identifier (default `"hrms_synthetic_feed"`)
  - `event_ts_utc`: ISO-8601 UTC event timestamp (falls back to current plant sim clock if omitted)
  - `employee_id`: required for `absence` and `separation`
  - `vendor_id`, `new_contract_headcount_cap`, `new_active_status`: for `vendor_capacity_change`
  - `reason`, `category`, `planned` (`absence`), `voluntary` (`separation`)
- **Threshold-Gated Behavior**:
  - Replays with the same `idempotency_key` return `status: "suppressed_duplicate"` without duplicating absence/attrition rows or cases.
  - Recalculates staffing coverage strictly for affected shifts/lines. If no staffing threshold (`min_line_coverage_pct` / `vendor_buffer_min_slots`) is crossed, returns `status: "recorded_no_actionable_risk"` with `case_id: null`.
  - When a threshold is crossed, opens or correlates one unified `IncidentCase` with deterministic Workforce Agent recommendations (`overtime`, `reassignment`, `schedule_change`, or `vendor_dispatch`), all gated behind `approval_required: true` with `external_writes: false`.
