# Live plant provisioning

Use a private JSON file that has this shape. The values below illustrate the format. Use site-approved values and the actual identity provider. This command is an administrative database operation. The operator identity must come from the authorized operator running it.

```json
{
  "id": "EXAMPLE-PLANT",
  "name": "Example Assembly Plant",
  "short_name": "Assembly",
  "manufacturing_type": "Discrete assembly",
  "timezone": "Etc/UTC",
  "currency_code": "EUR",
  "currency_symbol": "€",
  "unit_system": "metric",
  "overtime_hourly_rate": 35,
  "priority_weights": {
    "safety": 0.25, "production_impact": 0.25, "order_urgency": 0.18,
    "downtime": 0.14, "cost": 0.10, "confidence": 0.08
  },
  "operator": {"issuer": "https://identity.example.invalid", "subject": "example-operator"},
  "manager": {"issuer": "https://identity.example.invalid", "subject": "example-manager"},
  "role_permissions": [
    {"role": "Plant Manager", "approval_level": 0, "can_approve": false, "can_execute_actions": false}
  ],
  "thresholds": {}
}
```

1. Run the command as the migration login after applying Alembic. The transaction creates the plant, the manager entitlement, explicitly provided settings and permissions, and an audit entry. A plant ID already in use is rejected.
2. Sign in as the provisioned manager using OIDC. Load the site master data, configure the site action policies, and provision other entitled identities through the organization's documented identity provisioning process.
3. Inspect `GET /api/v1/data-readiness` and fill the reported numeric settings through `PUT /api/v1/config/thresholds`. Import configured production, workforce and meter sources, then reevaluate readiness.

The initial permission example allows plant configuration. A site supplies explicit approval and execution capabilities and action policies if required. The provision command creates a live plant and never loads synthetic fixtures.

For workforce coverage, configure the eligibility thresholds and ranking values reported in readiness, including `workforce_roster_max_age_seconds` and `workforce_overtime_multiplier`. Add skill definitions and asset requirements before assigning maintenance actions. Use matching skill codes in roster uploads. Existing open staffing actions that lack a recorded requirement need reassessment before authorization.
### MES downtime attribution

Live plants must configure `downtime_attribution_lead_s` between 1 and 86,400 seconds. SmartPlant uses this window to attribute MES line observations to a case without linking the source event or changing case activity timestamps.
Live plants must configure `recovery_min_output_factor`, `recovery_min_rate_fraction`, `run_state_min_value`, and `avoidable_standby_fraction`; missing values block the affected evaluation instead of using code literals.
Live intake also requires `ingest_max_future_skew_s`, `ingest_max_backfill_s`, and the utilities, energy, and panel backfill overrides. These settings control server-clock freshness checks.
Live plants must declare `production_source_mode` as `mes`, `counter`, or `manual`. The mode describes the authoritative production evidence path and does not by itself create evidence or close a recovery case.
Every live utility tag must reference an enabled, plant-approved rule definition. A missing rule definition blocks evaluation and produces a readiness gap; seeded R1–R7 behavior remains synthetic-only.
