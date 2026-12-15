# SmartPlant AI v2 Threat Model & Tenant Isolation Controls

## 1. Tenancy & Database Isolation Boundary
- **Current Isolation Model**: Plant-level tenancy (`plant_id`) enforced transaction-locally via `SET LOCAL smartplant.plant_id = ...` across all tables with `FORCE ROW LEVEL SECURITY` (`app/db/rls.py`).
- **Role Segregation**: `smartplant_api` and `smartplant_worker` have `rolsuper=false` and `rolbypassrls=false`; schema changes run exclusively under `smartplant_migrator` when `MIGRATION_MODE=true`.
- **Service Accounts & OIDC**: External integration connectors authenticate via scoped, expiring hashed tokens (`IntegrationServiceAccount` bound to `plant_id` and domain). Human portal sessions use OIDC JWT validation (`AUTH_MODE=oidc`, demo headers prohibited in `APP_ENV=production`).

## 2. LLM & Prompt-Injection Mitigations
- **Untrusted Data Framing**: Knowledge chunks (`knowledge_chunks.untrusted_data=true`), incident descriptions, and operator comments are strictly framed as untrusted data and never executed as instructions.
- **Allow-Listed Read-Only Tools**: Investigator tools (`app/agentic/tools.py`) reject any `plant_id` mismatch (`CrossPlantToolAccessError`) and audit every denial.
- **PII & Secret Redaction**: `llm/redaction.py` strips non-allow-listed keys before any prompt leaves the backend; Domo developer tokens never appear in logs, DB rows, or HTTP errors.

## 3. OT/IT Boundary
- **No Control Writes**: Neither backend services nor `edge/collector/` expose write/actuate methods for PLC, SCADA, interlocks, or fire panels. All outbound collector connections use TLS HTTPS `POST` with `idempotency_key`s.
