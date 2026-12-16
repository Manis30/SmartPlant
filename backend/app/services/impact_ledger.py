from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.time_utils import ensure_utc, to_plant_local_iso
from app.models import (
    ApprovalRecord,
    CaseImpactEntry,
    EhsIncident,
    Employee,
    EnergyBaselineMv,
    EvidenceRef,
    IncidentCase,
    LineBaselineSec,
    ProductionLine,
    ProductionOrder,
    PayrollSettlement,
    SourceEvent,
    TariffSchedule,
    VerificationRecord,
    WorkAction,
    WorkforceCandidateEval,
)
from app.services.agents.energy_agent import assess_idle_load_with_boundary
from app.services.agents.workforce_agent import verify_workforce_coverage_recovery
from app.services.config_service import get_plant
from app.services.plant_clock import plant_now_utc
from app.services.production_attribution import attribute_line_observations


def _acquire_impact_lock(db: Session, plant_id: str, case_id: str) -> None:
    from app.services.recovery_coordinator import _acquire_xact_lock

    _acquire_xact_lock(db, "impact_ledger", f"{plant_id}:{case_id}")


def _parse_iso_utc(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return ensure_utc(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                return ensure_utc(dt)
        except ValueError:
            return None
    return None


def recalculate_case_impact_ledger(
    db: Session,
    *,
    case: IncidentCase,
    now_utc: datetime | None = None,
) -> list[CaseImpactEntry]:
    """
    Idempotently calculate and upsert per-case operational impact ledger entries.

    Strict classification invariants:
    - Downtime: never treats case lifecycle (opened_at_utc -> closed_at_utc) as verified machine downtime;
      requires actual production_stop_ts_utc and production_resume_ts_utc from good-quality source evidence.
    - Production loss: capacity/rated_uph calculations are always 'estimated'; 'measured' requires interval
      production counters; 'verified' requires both defensible baseline and passing recovery counter evidence.
    - Workforce cost: superseded drafts are never claimed as verified zero-spend savings; proposed OT/vendor
      costs remain 'estimated' until supported by completed hours and actual payroll/vendor settlement data,
      otherwise reported 'unavailable'.
    - EHS: separates immutable incident occurrence ('ehs_incidents_reported') from 'ehs_hazard_clearance'.
    """
    _acquire_impact_lock(db, case.plant_id, case.id)
    plant = get_plant(db, case.plant_id)
    ref_utc = ensure_utc(now_utc or plant_now_utc(db, case.plant_id))
    opened_utc = ensure_utc(case.opened_at_utc)
    closed_utc = ensure_utc(case.closed_at_utc) if case.closed_at_utc else None

    src_events = db.scalars(select(SourceEvent).where(SourceEvent.case_id == case.id)).all()
    attributed_transitions = attribute_line_observations(db, case=case, now_utc=ref_utc)
    line_transitions = [row for rows in attributed_transitions.values() for row in rows]
    evidences = db.scalars(select(EvidenceRef).where(EvidenceRef.case_id == case.id)).all()
    verifs = db.scalars(
        select(VerificationRecord).where(VerificationRecord.case_id == case.id).order_by(VerificationRecord.attempt.desc())
    ).all()
    actions = db.scalars(select(WorkAction).where(WorkAction.case_id == case.id)).all()
    approvals = db.scalars(select(ApprovalRecord).where(ApprovalRecord.case_id == case.id)).all()
    mvs = db.scalars(select(EnergyBaselineMv).where(EnergyBaselineMv.case_id == case.id)).all()
    wf_evals = db.scalars(select(WorkforceCandidateEval).where(WorkforceCandidateEval.case_id == case.id)).all()
    payroll_settlements = db.scalars(
        select(PayrollSettlement).where(
            PayrollSettlement.case_id == case.id,
            PayrollSettlement.plant_id == case.plant_id,
            PayrollSettlement.is_synthetic.is_(False),
        )
    ).all()
    ehs_incs = db.scalars(select(EhsIncident).where(EhsIncident.case_id == case.id)).all()

    affected_line_ids = list(case.affected_lines or [])
    lines = (
        db.scalars(
            select(ProductionLine).where(
                ProductionLine.plant_id == case.plant_id,
                ProductionLine.id.in_(affected_line_ids),
                *([] if plant.is_synthetic else [ProductionLine.is_synthetic.is_(False)]),
            )
        ).all()
        if affected_line_ids
        else []
    )
    orders = (
        db.scalars(
            select(ProductionOrder).where(
                ProductionOrder.plant_id == case.plant_id,
                ProductionOrder.line_id.in_(affected_line_ids),
                *([] if plant.is_synthetic else [ProductionOrder.is_synthetic.is_(False)]),
            )
        ).all()
        if affected_line_ids
        else []
    )
    baselines = (
        db.scalars(
            select(LineBaselineSec).where(LineBaselineSec.plant_id == case.plant_id, LineBaselineSec.line_id.in_(affected_line_ids))
        ).all()
        if affected_line_ids
        else []
    )
    has_tariff = bool(db.scalar(select(TariffSchedule.id).where(TariffSchedule.plant_id == case.plant_id)))

    desired: dict[str, dict[str, Any]] = {}
    bi = case.business_impact or {}

    # Inspect actual stop/resume timestamps and interval counters from good-quality source records
    stop_ts: datetime | None = None
    resume_ts: datetime | None = None
    stop_resume_src_ids: list[str] = []

    counter_units_lost: float | None = None
    counter_win_start: datetime | None = None
    counter_win_end: datetime | None = None
    counter_baseline_units: float | None = None
    counter_recovery_units: float | None = None
    counter_src_ids: list[str] = []

    for ev in evidences:
        if ev.quality_flag != "good" or not isinstance(ev.payload, dict):
            continue
        p = ev.payload
        s_t = _parse_iso_utc(p.get("production_stop_ts_utc"))
        r_t = _parse_iso_utc(p.get("production_resume_ts_utc"))
        if s_t and (stop_ts is None or s_t < stop_ts):
            stop_ts = s_t
            stop_resume_src_ids.append(ev.evidence_code)
        if r_t and (resume_ts is None or r_t > resume_ts):
            resume_ts = r_t
            if ev.evidence_code not in stop_resume_src_ids:
                stop_resume_src_ids.append(ev.evidence_code)

        if p.get("interval_counter_units_lost") is not None or (
            p.get("baseline_interval_units") is not None and p.get("actual_interval_units") is not None
        ):
            c_start = _parse_iso_utc(p.get("counter_window_start_utc") or p.get("window_start_utc"))
            c_end = _parse_iso_utc(p.get("counter_window_end_utc") or p.get("window_end_utc"))
            if c_start and c_end and c_end >= c_start:
                if p.get("interval_counter_units_lost") is not None:
                    counter_units_lost = float(p["interval_counter_units_lost"])
                else:
                    b_u = float(p["baseline_interval_units"])
                    a_u = float(p["actual_interval_units"])
                    counter_baseline_units = b_u
                    counter_units_lost = max(0.0, b_u - a_u)
                if p.get("recovery_interval_units") is not None:
                    counter_recovery_units = float(p["recovery_interval_units"])
                counter_win_start = c_start
                counter_win_end = c_end
                counter_src_ids.append(ev.evidence_code)

    for se in src_events:
        if se.quality_status != "good" or se.dedupe_status != "accepted" or not isinstance(se.payload, dict):
            continue
        p = se.payload
        s_t = _parse_iso_utc(p.get("production_stop_ts_utc"))
        r_t = _parse_iso_utc(p.get("production_resume_ts_utc"))
        if s_t and (stop_ts is None or s_t < stop_ts):
            stop_ts = s_t
            stop_resume_src_ids.append(se.id)
        if r_t and (resume_ts is None or r_t > resume_ts):
            resume_ts = r_t
            if se.id not in stop_resume_src_ids:
                stop_resume_src_ids.append(se.id)

    # Prefer attributable MES transitions over inferred case timestamps. A stopped
    # interval is measured only when the same line reports an unplanned stop and a
    # later running observation, with monotonic source evidence.
    for line_id in {t.line_id for t in line_transitions}:
        observations = [t for t in line_transitions if t.line_id == line_id]
        for index, observation in enumerate(observations):
            if observation.status != "stopped" or observation.planned_stop is True:
                continue
            following = next((item for item in observations[index + 1:] if item.status == "running"), None)
            if following is None:
                continue
            candidate_stop = ensure_utc(observation.observed_at_utc)
            candidate_resume = ensure_utc(following.observed_at_utc)
            if candidate_resume < candidate_stop:
                continue
            if stop_ts is None or candidate_stop < stop_ts:
                stop_ts = candidate_stop
            if resume_ts is None or candidate_resume > resume_ts:
                resume_ts = candidate_resume
            stop_resume_src_ids.extend([observation.source_event_id, following.source_event_id])
            break

    # 1. Downtime duration: NEVER claim case lifecycle (opened_at_utc -> closed_at_utc) as verified machine downtime
    has_line_or_asset = bool(affected_line_ids or (case.affected_assets or []))
    est_downtime_min = float(bi.get("estimated_downtime_min") or 0.0)
    passed_prod_verif = next((v for v in verifs if v.check_category == "production_recovery" and v.status == "Passed"), None)

    effective_downtime_min = 0.0
    if has_line_or_asset or est_downtime_min > 0 or (stop_ts and resume_ts):
        dt_sources = sorted(set(stop_resume_src_ids + [s.id for s in src_events[:5]] + [e.evidence_code for e in evidences[:5]]))
        dt_timestamps: dict[str, Any] = {
            "production_stop_ts_utc": stop_ts.isoformat() if stop_ts else None,
            "production_resume_ts_utc": resume_ts.isoformat() if resume_ts else None,
            "case_opened_at_utc": opened_utc.isoformat(),
            "case_closed_at_utc": closed_utc.isoformat() if closed_utc else None,
            "reference_now_utc": ref_utc.isoformat(),
        }
        if stop_ts is not None and resume_ts is not None and resume_ts >= stop_ts:
            dt_val = round((resume_ts - stop_ts).total_seconds() / 60.0, 2)
            effective_downtime_min = dt_val
            has_verified_pair = passed_prod_verif is not None and bool(stop_resume_src_ids)
            stage = "verified" if has_verified_pair else "measured"
            desired["downtime_duration"] = {
                "domain": "production" if affected_line_ids else "utilities",
                "label": "Machine Production Downtime Duration",
                "value_stage": stage,
                "status": stage,
                "value_num": dt_val,
                "unit": "minutes",
                "financial_value": None,
                "currency_code": None,
                "cost_basis": None,
                "calculation_method": "(production_resume_ts_utc - production_stop_ts_utc) / 60 from good-quality source evidence",
                "window_start_utc": stop_ts,
                "window_end_utc": resume_ts,
                "source_timestamps": dt_timestamps,
                "source_record_ids": dt_sources + ([passed_prod_verif.id] if passed_prod_verif else []),
                "unavailable_reason": "Contribution margin loss is tracked separately; revenue is not a loss proxy.",
            }
        elif est_downtime_min > 0:
            effective_downtime_min = est_downtime_min
            desired["downtime_duration"] = {
                "domain": "production" if affected_line_ids else case.primary_domain,
                "label": "Estimated Machine Downtime Duration",
                "value_stage": "estimated",
                "status": "estimated",
                "value_num": round(est_downtime_min, 1),
                "unit": "minutes",
                "financial_value": None,
                "currency_code": None,
                "cost_basis": None,
                "calculation_method": (
                    "Initial domain outage estimate (actual production_stop_ts_utc and production_resume_ts_utc unavailable; "
                    "case lifecycle timestamps are not treated as verified machine downtime)"
                ),
                "window_start_utc": stop_ts,
                "window_end_utc": None,
                "source_timestamps": dt_timestamps,
                "source_record_ids": dt_sources,
                "unavailable_reason": "Missing actual production-stop and production-resume timestamps in source evidence; value remains estimated.",
            }
        else:
            desired["downtime_duration"] = {
                "domain": "production" if affected_line_ids else "utilities",
                "label": "Machine Downtime Duration",
                "value_stage": "unavailable",
                "status": "unavailable",
                "value_num": None,
                "unit": "minutes",
                "financial_value": None,
                "currency_code": None,
                "cost_basis": None,
                "calculation_method": "Requires both actual production_stop_ts_utc and production_resume_ts_utc from source evidence",
                "window_start_utc": stop_ts,
                "window_end_utc": resume_ts,
                "source_timestamps": dt_timestamps,
                "source_record_ids": dt_sources,
                "unavailable_reason": "Actual production-stop and production-resume timestamps are unavailable from source evidence.",
            }

    # 2. Affected production units:
    #    - 'estimated' when using rated_uph / hourly output capacity * duration
    #    - 'measured' ONLY with actual interval production counters
    #    - 'verified' ONLY with defensible baseline + interval counter + recovery measurement
    if lines:
        order_by_line = {o.line_id: o for o in orders}
        live_loss_uph = round(sum(max(0.0, line.rated_uph - line.units_per_hour_actual) for line in lines), 2)
        bi_loss_uph = float(bi.get("output_loss_uph") or 0.0)
        line_ids_used = [line.id for line in lines]

        # Preserve measured MES output separately from estimated lost capacity.
        # Counters are usable only when each line is monotonic and the observations
        # belong to this case. A reset or decrease makes the measurement unavailable.
        measured_good = 0
        measured_scrap = 0
        measured_sources: list[str] = []
        measured_valid = True
        for line_id in line_ids_used:
            rows = [t for t in line_transitions if t.line_id == line_id]
            good_values = [t.good_units_total for t in rows if t.good_units_total is not None]
            scrap_values = [t.scrap_units_total for t in rows if t.scrap_units_total is not None]
            if len(good_values) >= 2:
                if any(b < a for a, b in zip(good_values, good_values[1:], strict=False)):
                    measured_valid = False
                else:
                    measured_good += good_values[-1] - good_values[0]
            if len(scrap_values) >= 2:
                if any(b < a for a, b in zip(scrap_values, scrap_values[1:], strict=False)):
                    measured_valid = False
                else:
                    measured_scrap += scrap_values[-1] - scrap_values[0]
            measured_sources.extend(t.source_event_id for t in rows)
        if measured_valid and measured_good + measured_scrap > 0:
            desired["production_output_observed"] = {
                "domain": "production",
                "label": "Observed MES Production Output",
                "value_stage": "measured",
                "status": "measured",
                "value_num": float(measured_good),
                "unit": "good_units",
                "financial_value": None,
                "currency_code": None,
                "cost_basis": None,
                "calculation_method": "Monotonic MES good-unit counter delta across case-linked line observations",
                "window_start_utc": min((t.observed_at_utc for t in line_transitions), default=None),
                "window_end_utc": max((t.observed_at_utc for t in line_transitions), default=None),
                "source_timestamps": {"scrap_units_observed": measured_scrap},
                "source_record_ids": sorted(set(measured_sources)),
                "unavailable_reason": None,
            }

        prod_timestamps: dict[str, Any] = {
            "production_stop_ts_utc": stop_ts.isoformat() if stop_ts else None,
            "production_resume_ts_utc": resume_ts.isoformat() if resume_ts else None,
            "counter_window_start_utc": counter_win_start.isoformat() if counter_win_start else None,
            "counter_window_end_utc": counter_win_end.isoformat() if counter_win_end else None,
            "case_opened_at_utc": opened_utc.isoformat(),
            "case_closed_at_utc": closed_utc.isoformat() if closed_utc else None,
        }

        dur_h = 0.0
        units_lost: float | None = None
        prod_stage = "unavailable"
        prod_win_start: datetime | None = None
        prod_win_end: datetime | None = None
        prod_method = "Requires interval MES production counters or affected line capacity estimate"

        if counter_units_lost is not None and counter_win_start and counter_win_end:
            dur_h = max(0.0, (counter_win_end - counter_win_start).total_seconds() / 3600.0)
            units_lost = round(counter_units_lost, 2)
            prod_win_start = counter_win_start
            prod_win_end = counter_win_end
            has_defensible_baseline = (counter_baseline_units is not None and counter_baseline_units > 0) or bool(baselines)
            has_recovery_meas = (
                passed_prod_verif is not None
                and counter_recovery_units is not None
                and counter_baseline_units is not None
                and counter_recovery_units >= counter_baseline_units * 0.85
            )
            prod_stage = "verified" if (has_defensible_baseline and has_recovery_meas) else "measured"
            prod_method = (
                "Verified against baseline & recovery interval counters"
                if prod_stage == "verified"
                else "Actual interval MES production counter delta over [counter_window_start_utc, counter_window_end_utc]"
            )
        elif stop_ts is not None and resume_ts is not None and resume_ts > stop_ts and (bi_loss_uph > 0 or live_loss_uph > 0):
            dur_h = (resume_ts - stop_ts).total_seconds() / 3600.0
            eff_uph = bi_loss_uph if bi_loss_uph > 0 else live_loss_uph
            units_lost = round(eff_uph * dur_h, 2)
            prod_stage = "estimated"
            prod_win_start = stop_ts
            prod_win_end = resume_ts
            prod_method = "Estimated from line rated capacity/output-per-hour x actual stop-to-resume hours (no interval production counters)"
        elif ref_utc > opened_utc and (live_loss_uph > 0 or (bi_loss_uph > 0 and closed_utc and closed_utc > opened_utc)):
            if closed_utc and closed_utc > opened_utc:
                dur_h = (closed_utc - opened_utc).total_seconds() / 3600.0
                prod_win_end = closed_utc
            else:
                dur_h = (ref_utc - opened_utc).total_seconds() / 3600.0
                prod_win_end = ref_utc
            eff_uph = live_loss_uph if live_loss_uph > 0 else bi_loss_uph
            units_lost = round(eff_uph * dur_h, 2)
            prod_stage = "estimated"
            prod_win_start = opened_utc
            prod_method = "Estimated from line rated_uph/hourly capacity x elapsed outage hours (actual interval production counters unavailable)"
        elif (bi_loss_uph > 0 or live_loss_uph > 0) and est_downtime_min > 0:
            dur_h = est_downtime_min / 60.0
            eff_uph = bi_loss_uph if bi_loss_uph > 0 else live_loss_uph
            units_lost = round(eff_uph * dur_h, 2)
            prod_stage = "estimated"
            prod_win_start = opened_utc
            prod_win_end = None
            prod_method = "Estimated from line rated_uph/hourly capacity x estimated outage duration (no interval production counters)"

        prod_unavail_reason = None if units_lost is not None else "Production loss is unavailable without an evidenced counter deficit or defensible capacity estimate."

        desired["affected_production_units"] = {
            "domain": "production",
            "label": "Affected Production Units",
            "value_stage": prod_stage,
            "status": prod_stage,
            "value_num": units_lost,
            "unit": "units",
            "financial_value": None,
            "currency_code": None,
            "cost_basis": None,
            "calculation_method": prod_method,
            "window_start_utc": prod_win_start,
            "window_end_utc": prod_win_end,
            "source_timestamps": prod_timestamps,
            "source_record_ids": sorted(set(line_ids_used + [o.order_code for o in orders] + counter_src_ids + [s.id for s in src_events[:3]])),
            "unavailable_reason": prod_unavail_reason,
        }

        # Revenue per hour is sales throughput, not contribution margin. Only
        # customer-provided margin with an explicit basis can support a loss value.
        margin_per_hr = 0.0
        margin_order_refs: list[str] = []
        margin_order_codes: list[str] = []
        for line in lines:
            order = order_by_line.get(line.id)
            if not order or order.contribution_margin_per_hour is None or not order.margin_basis_reference:
                continue
            if line.status == "stopped":
                factor = 1.0
            elif line.output_factor < 1.0:
                factor = max(0.0, 1.0 - line.output_factor)
            elif bi_loss_uph > 0 and line.rated_uph > 0:
                factor = min(1.0, max(0.0, bi_loss_uph / max(1.0, sum(x.rated_uph for x in lines))))
            else:
                factor = 0.0
            if factor > 0:
                margin_per_hr += order.contribution_margin_per_hour * factor
                margin_order_refs.append(f"{order.order_code} ({order.margin_basis_reference})")
                margin_order_codes.append(order.order_code)
        margin_amount = round(margin_per_hr * dur_h, 2) if margin_order_refs and units_lost is not None and dur_h > 0 else None
        margin_stage = prod_stage if margin_amount is not None else "unavailable"
        desired["contribution_margin_loss"] = {
            "domain": "production",
            "label": "Estimated Contribution Margin Loss" if margin_amount is not None else "Contribution Margin Loss",
            "value_stage": margin_stage,
            "status": margin_stage,
            "value_num": margin_amount,
            "unit": plant.currency_code,
            "financial_value": margin_amount,
            "currency_code": plant.currency_code if margin_amount is not None else None,
            "cost_basis": f"Customer-provided contribution margin rates on {', '.join(margin_order_refs)} x loss factor x {dur_h:.2f}h"
                if margin_amount is not None else None,
            "calculation_method": "Contribution margin per hour x evidenced line loss factor x production loss duration; stage follows production loss evidence",
            "window_start_utc": prod_win_start,
            "window_end_utc": prod_win_end,
            "source_timestamps": prod_timestamps,
            "source_record_ids": sorted(set(line_ids_used + margin_order_codes + counter_src_ids)),
            "unavailable_reason": None if margin_amount is not None else (
                "No customer-provided contribution margin rate with a basis reference is linked to the affected orders; revenue is not used as a loss proxy."
                if units_lost is not None else "Production loss duration or quantity is unavailable, so margin loss cannot be calculated."
            ),
        }

    # 3. Workforce staffing coverage & mitigation cost
    #    - Never mark superseded draft actions as verified zero-spend savings
    #    - Keep OT/vendor estimates 'estimated' until completed hours & actual payroll/vendor cost exist
    is_wf_case = (
        case.primary_domain == "workforce"
        or any(action.domain == "workforce" for action in actions)
        or any(s.source_domain == "workforce" and s.dedupe_status == "accepted" for s in src_events)
    )
    if is_wf_case:
        wf_ok, wf_checks, wf_expl = verify_workforce_coverage_recovery(db, case=case, now_utc=ref_utc)
        wf_verif = next((v for v in verifs if v.domain == "workforce" and v.check_category == "workforce_coverage"), None)
        emp_ids = sorted({s.employee_id for s in src_events if s.employee_id})
        emps = (
            db.scalars(
                select(Employee).where(
                    Employee.plant_id == case.plant_id,
                    Employee.id.in_(emp_ids),
                    *([] if plant.is_synthetic else [Employee.is_synthetic.is_(False)]),
                )
            ).all()
            if emp_ids
            else []
        )
        total_gap = 0.0
        for chk in wf_checks:
            detail_str = str(chk.get("detail") or "")
            if "/" in detail_str and "available" in detail_str:
                try:
                    ratio_part = detail_str.split(" ")[0]
                    avail_n, req_n = ratio_part.split("/")
                    total_gap += max(0.0, float(req_n) - float(avail_n))
                except (ValueError, IndexError):
                    if not chk.get("ok"):
                        total_gap += 1.0
            elif not chk.get("ok"):
                total_gap += 1.0

        wf_stage = "verified" if (wf_verif and wf_verif.status == "Passed" and case.status == "Closed" and wf_ok) else "measured"
        wf_end = ensure_utc(wf_verif.verified_at_utc) if (wf_verif and wf_verif.verified_at_utc) else ref_utc
        desired["staffing_coverage_gap"] = {
            "domain": "workforce",
            "label": "Affected Shift/Line Staffing Coverage Gap",
            "value_stage": wf_stage,
            "status": wf_stage,
            "value_num": round(total_gap, 1),
            "unit": "headcount",
            "financial_value": None,
            "currency_code": None,
            "cost_basis": None,
            "calculation_method": "Sum(max(0, required_crew - active_available_employees)) across affected shifts/lines",
            "window_start_utc": opened_utc,
            "window_end_utc": wf_end,
            "source_timestamps": {
                "opened_at_utc": opened_utc.isoformat(),
                "evaluated_at_utc": wf_end.isoformat(),
            },
            "source_record_ids": [e.id for e in emps] + ([wf_verif.id] if wf_verif else []) + [s.id for s in src_events if s.source_domain == "workforce"],
            "unavailable_reason": None if wf_ok else wf_expl,
        }

        wf_actions = [a for a in actions if a.domain == "workforce" and a.action_kind in {"wf_replace", "wf_repair"}]
        sel_eval = next((w for w in wf_evals if w.selected_for_action), None)
        approved_rec = next((ap for ap in approvals if ap.status == "Approved"), None)

        # Human work logs can support measured amounts, but only the authenticated
        # payroll settlement integration is allowed to advance the amount to verified.
        actual_wf_cost: float | None = None
        actual_wf_hours: float | None = None
        payroll_verified = False
        actual_cost_ev_ids: list[str] = []
        for ev in evidences:
            if ev.evidence_type == "WORK_LOG" and ev.quality_flag == "good" and isinstance(ev.payload, dict):
                p = ev.payload
                hrs = p.get("actual_hours")
                amt = p.get("actual_payroll_cost") if p.get("actual_payroll_cost") is not None else p.get("vendor_invoice_cost")
                if hrs is not None and amt is not None and float(hrs) >= 0 and float(amt) >= 0:
                    actual_wf_hours = float(hrs)
                    actual_wf_cost = float(amt)
                    actual_cost_ev_ids.append(ev.evidence_code)

        approved_action_ids = {ap.action_id for ap in approvals if ap.status == "Approved" and ap.action_id}
        completed_approved_codes = {
            a.action_code for a in actions
            if a.domain == "workforce" and a.status == "Completed" and a.id in approved_action_ids
        }
        settled_rows = [s for s in payroll_settlements if s.action_code in completed_approved_codes]
        if settled_rows:
            actual_wf_hours = sum(s.settled_hours for s in settled_rows)
            actual_wf_cost = sum(s.settled_cost for s in settled_rows)
            payroll_verified = True
            actual_cost_ev_ids.extend(s.settlement_id for s in settled_rows)

        if wf_actions or sel_eval:
            all_superseded = bool(wf_actions) and all(a.status == "Superseded" for a in wf_actions)
            any_completed = any(a.status == "Completed" for a in wf_actions)
            ot_rate = float(plant.overtime_hourly_rate or 0.0)
            wf_act_timestamps = {
                "started_at_utc": next((ensure_utc(a.started_at_utc).isoformat() for a in wf_actions if a.started_at_utc), None),
                "completed_at_utc": next((ensure_utc(a.completed_at_utc).isoformat() for a in wf_actions if a.completed_at_utc), None),
                "opened_at_utc": opened_utc.isoformat(),
            }

            if any_completed and approved_rec and actual_wf_cost is not None and actual_wf_hours is not None:
                cost_stage = "verified" if payroll_verified else "measured"
                desired["staffing_mitigation_cost"] = {
                    "domain": "workforce",
                    "label": "Workforce Cover Mitigation Cost",
                    "value_stage": cost_stage,
                    "status": cost_stage,
                    "value_num": round(actual_wf_cost, 2),
                    "unit": plant.currency_code,
                    "financial_value": round(actual_wf_cost, 2),
                    "currency_code": plant.currency_code,
                    "cost_basis": f"Authenticated payroll settlement over {actual_wf_hours:.2f} completed hours",
                    "calculation_method": "Payroll connector settlement amount and hours, linked to completed approved workforce action",
                    "window_start_utc": opened_utc,
                    "window_end_utc": next((ensure_utc(a.completed_at_utc) for a in wf_actions if a.completed_at_utc), ref_utc),
                    "source_timestamps": wf_act_timestamps,
                    "source_record_ids": [a.action_code for a in wf_actions] + [approved_rec.id] + actual_cost_ev_ids,
                    "unavailable_reason": None,
                }
            elif all_superseded:
                desired["staffing_mitigation_cost"] = {
                    "domain": "workforce",
                    "label": "Workforce Cover Mitigation Cost",
                    "value_stage": "unavailable",
                    "status": "unavailable",
                    "value_num": None,
                    "unit": plant.currency_code,
                    "financial_value": None,
                    "currency_code": None,
                    "cost_basis": None,
                    "calculation_method": "Requires completed hours and actual payroll/vendor cost data (superseded drafts yield no spend or saving claim)",
                    "window_start_utc": opened_utc,
                    "window_end_utc": closed_utc,
                    "source_timestamps": wf_act_timestamps,
                    "source_record_ids": [a.action_code for a in wf_actions],
                    "unavailable_reason": "Unused draft workforce action was superseded; no actual payroll/vendor hours or financial spend/saving data exists.",
                }
            elif sel_eval and ot_rate > 0:
                est_ot = float(sel_eval.est_ot_cost or 0.0)
                desired["staffing_mitigation_cost"] = {
                    "domain": "workforce",
                    "label": "Estimated Workforce Cover Cost",
                    "value_stage": "estimated",
                    "status": "estimated",
                    "value_num": round(est_ot, 2),
                    "unit": plant.currency_code,
                    "financial_value": round(est_ot, 2),
                    "currency_code": plant.currency_code,
                    "cost_basis": f"Proposed estimate from Plant.overtime_hourly_rate ({ot_rate} {plant.currency_code}/h); awaiting completed hours & payroll/vendor data",
                    "calculation_method": "Estimated cover cost from candidate shift rule (kept estimated until completed hours and payroll/vendor data are recorded)",
                    "window_start_utc": opened_utc,
                    "window_end_utc": None,
                    "source_timestamps": wf_act_timestamps,
                    "source_record_ids": [sel_eval.id] + [a.action_code for a in wf_actions],
                    "unavailable_reason": "Proposed cost estimate only; actual completed hours and payroll/vendor cost settlement not yet recorded.",
                }
            else:
                desired["staffing_mitigation_cost"] = {
                    "domain": "workforce",
                    "label": "Workforce Cover Mitigation Cost",
                    "value_stage": "unavailable",
                    "status": "unavailable",
                    "value_num": None,
                    "unit": plant.currency_code,
                    "financial_value": None,
                    "currency_code": None,
                    "cost_basis": None,
                    "calculation_method": "Requires completed hours and actual payroll/vendor cost data or OT rate basis",
                    "window_start_utc": opened_utc,
                    "window_end_utc": None,
                    "source_timestamps": wf_act_timestamps,
                    "source_record_ids": [a.action_code for a in wf_actions],
                    "unavailable_reason": "No actual payroll/vendor cost data or candidate overtime rate basis available.",
                }

    # 4. Energy idle load waste & Energy M&V savings
    if case.primary_domain == "utilities" and affected_line_ids:
        idle_mins = effective_downtime_min if effective_downtime_min > 0 else 30.0
        idle = assess_idle_load_with_boundary(
            db,
            affected_line_ids,
            idle_minutes=max(30.0, idle_mins),
            now_utc=opened_utc,
            plant_id=case.plant_id,
        )
        if idle.supported:
            has_cost = has_tariff and idle.tariff_rate is not None and idle.tariff_rate > 0
            desired["energy_idle_waste"] = {
                "domain": "energy",
                "label": "Boundary-Supported Idle Energy Waste",
                "value_stage": "estimated",
                "status": "estimated",
                "value_num": idle.est_kwh,
                "unit": "kWh",
                "financial_value": idle.est_cost if has_cost else None,
                "currency_code": plant.currency_code if has_cost else None,
                "cost_basis": (
                    f"TariffSchedule '{idle.tariff_name}' @ {idle.tariff_rate} {plant.currency_code}/kWh on {', '.join(idle.meter_boundaries_used)}"
                    if has_cost
                    else None
                ),
                "calculation_method": f"avoidable_kw ({idle.avoidable_kw} kW) x {max(30.0, idle_mins):.1f}m / 60 across {', '.join(idle.meter_boundaries_used)}",
                "window_start_utc": stop_ts or opened_utc,
                "window_end_utc": resume_ts,
                "source_timestamps": {
                    "opened_at_utc": opened_utc.isoformat(),
                    "production_stop_ts_utc": stop_ts.isoformat() if stop_ts else None,
                    "production_resume_ts_utc": resume_ts.isoformat() if resume_ts else None,
                },
                "source_record_ids": idle.meter_boundaries_used + [line.id for line in lines],
                "unavailable_reason": None if has_cost else "Active tariff rate unavailable; energy cost omitted.",
            }
        else:
            desired["energy_idle_waste"] = {
                "domain": "energy",
                "label": "Idle Energy Waste",
                "value_stage": "unavailable",
                "status": "unavailable",
                "value_num": None,
                "unit": "kWh",
                "financial_value": None,
                "currency_code": None,
                "cost_basis": None,
                "calculation_method": "Requires MeterBoundary(supports_idle_calc=True) and good-quality meter telemetry",
                "window_start_utc": opened_utc,
                "window_end_utc": None,
                "source_timestamps": {"opened_at_utc": opened_utc.isoformat()},
                "source_record_ids": affected_line_ids,
                "unavailable_reason": idle.reason,
            }

    for mv in mvs:
        m_key = f"energy_mv:{mv.mv_code}"
        src_ids = [mv.id, mv.mv_code] + ([mv.meter_boundary_id] if mv.meter_boundary_id else []) + list(mv.evidence_ids or [])
        mv_timestamps = {
            "window_start_utc": ensure_utc(mv.window_start_utc).isoformat() if mv.window_start_utc else None,
            "window_end_utc": ensure_utc(mv.window_end_utc).isoformat() if mv.window_end_utc else None,
            "evaluated_at_utc": ensure_utc(mv.evaluated_at_utc).isoformat() if mv.evaluated_at_utc else None,
        }
        has_cost = has_tariff and mv.status == "Verified" and mv.measured_savings is not None
        mv_cost = float(mv.measured_savings) if has_cost and mv.measured_savings is not None else None
        if mv.status == "Verified" and mv.quality_passed and mv.boundary_supported and mv.measured_savings_kwh is not None:
            desired[m_key] = {
                "domain": "energy",
                "label": f"Verified Energy M&V Savings ({mv.mv_code})",
                "value_stage": "verified",
                "status": "verified",
                "value_num": float(mv.measured_savings_kwh),
                "unit": "kWh",
                "financial_value": mv_cost,
                "currency_code": plant.currency_code if mv_cost is not None else None,
                "cost_basis": "TariffSchedule active rate x verified post-action kWh savings" if mv_cost is not None else None,
                "calculation_method": mv.methodology,
                "window_start_utc": ensure_utc(mv.window_start_utc) if mv.window_start_utc else opened_utc,
                "window_end_utc": ensure_utc(mv.window_end_utc) if mv.window_end_utc else ensure_utc(mv.evaluated_at_utc or ref_utc),
                "source_timestamps": mv_timestamps,
                "source_record_ids": src_ids,
                "unavailable_reason": None if mv_cost is not None else "Tariff basis unavailable for verified kWh.",
            }
        elif mv.status == "Rejected":
            desired[m_key] = {
                "domain": "energy",
                "label": f"Energy M&V Savings ({mv.mv_code})",
                "value_stage": "unavailable",
                "status": "rejected",
                "value_num": None,
                "unit": "kWh",
                "financial_value": None,
                "currency_code": None,
                "cost_basis": None,
                "calculation_method": mv.methodology,
                "window_start_utc": ensure_utc(mv.window_start_utc) if mv.window_start_utc else opened_utc,
                "window_end_utc": ensure_utc(mv.evaluated_at_utc) if mv.evaluated_at_utc else None,
                "source_timestamps": mv_timestamps,
                "source_record_ids": src_ids,
                "unavailable_reason": mv.rejection_reason or "M&V quality or meter boundary check failed.",
            }
        else:
            est_cost_val = float(mv.est_cost) if has_tariff and mv.est_cost is not None and mv.est_cost > 0 else None
            has_cost = est_cost_val is not None
            has_estimate = mv.est_kwh is not None or has_cost
            desired[m_key] = {
                "domain": "energy",
                "label": f"Estimated Pending M&V Savings ({mv.mv_code})",
                "value_stage": "estimated" if has_estimate else "unavailable",
                "status": "pending",
                "value_num": mv.est_kwh,
                "unit": "kWh",
                "financial_value": est_cost_val,
                "currency_code": plant.currency_code if has_cost else None,
                "cost_basis": "Preliminary tariff-based estimate; excluded from verified savings until M&V passes" if has_cost else None,
                "calculation_method": mv.methodology,
                "window_start_utc": ensure_utc(mv.window_start_utc) if mv.window_start_utc else opened_utc,
                "window_end_utc": None,
                "source_timestamps": mv_timestamps,
                "source_record_ids": src_ids,
                "unavailable_reason": mv.rejection_reason or "Pending comparable post-action window & quality check.",
            }

    # 5. EHS: keep incident occurrence immutable ('measured'/'recorded') and separate from hazard clearance
    if ehs_incs:
        reported_times = sorted(ensure_utc(e.reported_at_utc) for e in ehs_incs if e.reported_at_utc)
        cleared_times = sorted(ensure_utc(e.cleared_at_utc) for e in ehs_incs if e.cleared_at_utc)
        ehs_verif = next((v for v in verifs if v.domain == "ehs" and v.check_category == "ehs_clearance"), None)

        desired["ehs_incidents_reported"] = {
            "domain": "ehs",
            "label": "Reported EHS Incidents",
            "value_stage": "measured",
            "status": "recorded",
            "value_num": float(len(ehs_incs)),
            "unit": "incidents",
            "financial_value": None,
            "currency_code": None,
            "cost_basis": None,
            "calculation_method": "Immutable count of human-reported EhsIncident occurrences linked to case",
            "window_start_utc": reported_times[0] if reported_times else opened_utc,
            "window_end_utc": reported_times[-1] if reported_times else opened_utc,
            "source_timestamps": {"reported_at_utc": [t.isoformat() for t in reported_times]},
            "source_record_ids": [e.ehs_code for e in ehs_incs],
            "unavailable_reason": "Incident occurrence record is independent of hazard clearance and excludes synthetic monetary values.",
        }

        cleared_count = sum(1 for e in ehs_incs if e.hazard_cleared)
        all_cleared = cleared_count == len(ehs_incs)
        clearance_verified = bool(all_cleared and ehs_verif and ehs_verif.status == "Passed")
        desired["ehs_hazard_clearance"] = {
            "domain": "ehs",
            "label": "EHS Hazard Clearances Verified",
            "value_stage": "verified" if clearance_verified else "measured",
            "status": "verified" if clearance_verified else ("awaiting_verification" if all_cleared else "open"),
            "value_num": float(cleared_count),
            "unit": "clearances",
            "financial_value": None,
            "currency_code": None,
            "cost_basis": None,
            "calculation_method": f"Count of hazard_cleared EhsIncident records ({cleared_count}/{len(ehs_incs)}) with separate EHS verification check",
            "window_start_utc": reported_times[0] if reported_times else opened_utc,
            "window_end_utc": ensure_utc(ehs_verif.verified_at_utc) if (clearance_verified and ehs_verif and ehs_verif.verified_at_utc) else (cleared_times[-1] if cleared_times else None),
            "source_timestamps": {
                "reported_at_utc": [t.isoformat() for t in reported_times],
                "cleared_at_utc": [t.isoformat() for t in cleared_times],
                "verified_at_utc": ensure_utc(ehs_verif.verified_at_utc).isoformat() if (ehs_verif and ehs_verif.verified_at_utc) else None,
            },
            "source_record_ids": [e.ehs_code for e in ehs_incs] + ([ehs_verif.id] if ehs_verif else []),
            "unavailable_reason": "Hazard clearance is tracked strictly as a safety outcome without synthetic financial conversion.",
        }

    # Upsert idempotently into case_impact_ledger
    existing_rows = {
        row.measure_key: row
        for row in db.scalars(
            select(CaseImpactEntry).where(CaseImpactEntry.plant_id == case.plant_id, CaseImpactEntry.case_id == case.id)
        ).all()
    }

    for key, ex_row in list(existing_rows.items()):
        if key not in desired:
            db.delete(ex_row)

    result_rows: list[CaseImpactEntry] = []
    for key, spec in sorted(desired.items()):
        row = existing_rows.get(key)
        if not row:
            row = CaseImpactEntry(
                id=str(uuid.uuid4()),
                plant_id=case.plant_id,
                case_id=case.id,
                measure_key=key,
                domain=spec["domain"],
                label=spec["label"],
                value_stage=spec["value_stage"],
                status=spec["status"],
                value_num=spec["value_num"],
                unit=spec["unit"],
                financial_value=spec["financial_value"],
                currency_code=spec["currency_code"],
                cost_basis=spec["cost_basis"],
                calculation_method=spec["calculation_method"],
                window_start_utc=spec["window_start_utc"],
                window_end_utc=spec["window_end_utc"],
                source_timestamps=spec["source_timestamps"],
                source_record_ids=spec["source_record_ids"],
                unavailable_reason=spec["unavailable_reason"],
                double_count_key=f"{spec['domain']}:{key}:{(spec.get('window_start_utc') or ref_utc).date().isoformat()}",
                baseline_reference=(spec.get("source_record_ids") or [None])[0],
                confidence_basis=spec["value_stage"],
                recalculated_at_utc=ref_utc,
                is_synthetic=case.is_synthetic,
            )
            db.add(row)
        else:
            row.domain = spec["domain"]
            row.label = spec["label"]
            row.value_stage = spec["value_stage"]
            row.status = spec["status"]
            row.value_num = spec["value_num"]
            row.unit = spec["unit"]
            row.financial_value = spec["financial_value"]
            row.currency_code = spec["currency_code"]
            row.cost_basis = spec["cost_basis"]
            row.calculation_method = spec["calculation_method"]
            row.window_start_utc = spec["window_start_utc"]
            row.window_end_utc = spec["window_end_utc"]
            row.source_timestamps = spec["source_timestamps"]
            row.source_record_ids = spec["source_record_ids"]
            row.unavailable_reason = spec["unavailable_reason"]
            row.double_count_key = f"{spec['domain']}:{key}:{(spec.get('window_start_utc') or ref_utc).date().isoformat()}"
            row.baseline_reference = (spec.get("source_record_ids") or [None])[0]
            row.confidence_basis = spec["value_stage"]
            row.recalculated_at_utc = ref_utc
            row.is_synthetic = case.is_synthetic
        result_rows.append(row)

    db.flush()
    return result_rows


def serialize_case_impact_ledger(entries: list[CaseImpactEntry], tz: str, currency_code: str) -> dict[str, Any]:
    items = [
        {
            "id": e.id,
            "measure_key": e.measure_key,
            "domain": e.domain,
            "label": e.label,
            "value_stage": e.value_stage,
            "status": e.status,
            "value_num": e.value_num,
            "unit": e.unit,
            "financial_value": e.financial_value,
            "currency_code": e.currency_code,
            "cost_basis": e.cost_basis,
            "calculation_method": e.calculation_method,
            "baseline_reference": e.baseline_reference,
            "confidence_basis": e.confidence_basis,
            "counterfactual_tier": {
                "estimated": "estimated_opportunity",
                "measured": "measured_operational",
                "verified": "verified_realized",
                "unavailable": "unavailable",
            }.get(e.value_stage, "estimated_opportunity"),
            "double_count_key": e.double_count_key or f"{e.case_id}:{e.measure_key}",
            "window_start_utc": e.window_start_utc.isoformat() if e.window_start_utc else None,
            "window_end_utc": e.window_end_utc.isoformat() if e.window_end_utc else None,
            "window_start_local": to_plant_local_iso(e.window_start_utc, tz),
            "window_end_local": to_plant_local_iso(e.window_end_utc, tz),
            "source_timestamps": e.source_timestamps or {},
            "source_record_ids": e.source_record_ids or [],
            "unavailable_reason": e.unavailable_reason,
            "recalculated_at_utc": e.recalculated_at_utc.isoformat() if e.recalculated_at_utc else None,
            "is_synthetic": e.is_synthetic,
        }
        for e in sorted(entries, key=lambda r: r.measure_key)
    ]
    by_stage = {
        stage: [item for item in items if item["value_stage"] == stage]
        for stage in ("estimated", "measured", "verified", "unavailable")
    }
    exposure_keys = {"contribution_margin_loss", "staffing_mitigation_cost", "energy_idle_waste"}
    financial_exposure = {
        stage: round(
            sum(
                float(fv)
                for i in by_stage[stage]
                if isinstance((fv := i["financial_value"]), (int, float)) and i["measure_key"] in exposure_keys
            ),
            2,
        )
        for stage in ("estimated", "measured", "verified")
    }
    financial_savings = {
        stage: round(
            sum(
                float(fv)
                for i in by_stage[stage]
                if isinstance((fv := i["financial_value"]), (int, float)) and isinstance((mk := i["measure_key"]), str) and mk.startswith("energy_mv:")
            ),
            2,
        )
        for stage in ("estimated", "measured", "verified")
    }
    return {
        "currency_code": currency_code,
        "counts_by_stage": {stage: len(vals) for stage, vals in by_stage.items()},
        "financial_exposure_by_stage": financial_exposure,
        "financial_savings_by_stage": financial_savings,
        "items": items,
    }


def export_plant_impact_ledger(
    db: Session,
    *,
    plant_id: str,
    fmt: str = "json",
) -> tuple[str, dict[str, Any] | str]:
    """Export plant-scoped impact ledger deduplicating overlapping cases by double_count_key."""
    import csv
    import io

    plant = get_plant(db, plant_id)
    rows = db.scalars(
        select(CaseImpactEntry)
        .where(CaseImpactEntry.plant_id == plant_id, CaseImpactEntry.is_synthetic.is_(plant.is_synthetic))
        .order_by(CaseImpactEntry.recalculated_at_utc.desc(), CaseImpactEntry.id)
        .limit(500)
    ).all()
    seen_keys: set[str] = set()
    deduped: list[dict[str, Any]] = []
    skipped_duplicates = 0
    for e in rows:
        dc_key = e.double_count_key or f"{e.case_id}:{e.measure_key}"
        if dc_key in seen_keys:
            skipped_duplicates += 1
            continue
        seen_keys.add(dc_key)
        deduped.append({
            "id": e.id,
            "case_id": e.case_id,
            "measure_key": e.measure_key,
            "domain": e.domain,
            "value_stage": e.value_stage,
            "status": e.status,
            "value_num": e.value_num,
            "unit": e.unit,
            "financial_value": e.financial_value,
            "currency_code": e.currency_code,
            "method": e.calculation_method,
            "baseline_reference": e.baseline_reference,
            "confidence_basis": e.confidence_basis,
            "double_count_key": dc_key,
            "source_record_ids": e.source_record_ids or [],
            "window_start_utc": e.window_start_utc.isoformat() if e.window_start_utc else None,
            "window_end_utc": e.window_end_utc.isoformat() if e.window_end_utc else None,
            "is_synthetic": e.is_synthetic,
        })

    if fmt.lower() == "csv":
        buf = io.StringIO()
        fieldnames = [
            "id", "case_id", "measure_key", "domain", "value_stage", "status",
            "value_num", "unit", "financial_value", "currency_code", "method",
            "baseline_reference", "confidence_basis", "double_count_key",
            "window_start_utc", "window_end_utc", "is_synthetic",
        ]
        writer = csv.DictWriter(buf, fieldnames=fieldnames)
        writer.writeheader()
        for row in deduped:
            writer.writerow({k: row.get(k) for k in fieldnames})
        return "text/csv", buf.getvalue()

    return "application/json", {
        "plant_id": plant_id,
        "currency_code": plant.currency_code,
        "is_synthetic": plant.is_synthetic,
        "entries_count": len(deduped),
        "double_count_suppressed_count": skipped_duplicates,
        "items": deduped,
    }
