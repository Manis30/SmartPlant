# SmartPlant AI Shadow-Mode Pilot Onboarding Checklist

## 1. Read-Only Pre-Pilot Verification
- [ ] Confirm `APP_ENV=production`, `AUTH_MODE=oidc`, `ALLOW_DEMO_AUTH=false`, and customer OIDC issuer/audience/JWKS configured.
- [ ] Provision `smartplant_migrator`, `smartplant_api`, and `smartplant_worker` PostgreSQL roles (`scripts/postgres/provision_runtime_roles.sql`) and verify forced RLS (`GET /api/v1/ready`).
- [ ] Confirm site compliance pack (`india` or `eu`) installed as `draft` and each required rule reviewed by an authorized Plant Manager with explicit `source_ref`.
- [ ] Configure plant tariffs (`TariffSchedule`), meter boundaries (`MeterBoundary`), fit initial `EnergyBaselineModel` ($R^2 \ge 0.55$), and confirm all `PlantActionPolicy` entries begin in `autonomy_mode="shadow"` or `"supervised"`.

## 2. Customer Data Mapping Template
| SmartPlant Concept | Customer Source System | Required Fields |
| --- | --- | --- |
| Telemetry & Meters | Historian / OPC UA / MQTT via `edge/collector` | `sensor_id`, `value`, `unit`, `quality_flag`, `ts_utc`, `idempotency_key` |
| Production Orders & States | MES / Counter | `line_id`, `status`, `good_units_total`, `due_utc` |
| Workforce & Certs | HRMS CSV / Integration (pseudonymous IDs) | `employee_id`, `skills`, `certifications`, `ot_week_as_of_utc`, `rest_hours_as_of_utc` |
| Permits & LOTO | PTW / EHS System | `permit_id`, `zone_id`, `asset_id`, `loto_state`, `expires_at_utc` |

## 3. 30-Day Shadow Evaluation Criteria
- Use `GET /api/v1/pilot/report-30d` to separate `observed_outcomes`, `shadow_recommendations`, `estimated_opportunities`, and `verified_results` before requesting Plant Manager sign-off to move eligible T1/T2 policies out of shadow mode.
