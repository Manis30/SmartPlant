# SmartPlant Edge Collector (Read-Only, Outbound-Only)

Lightweight site-side collector package (`edge/collector/`) supporting OPC UA and MQTT read-only acquisition with a local SQLite WAL buffer (`OfflineTelemetryBuffer`, sized for >= 1 hour disconnect recovery) and outbound-only HTTPS delivery to `POST /api/v1/events/utility` using `X-Service-Token` and `idempotency_key`. Never opens inbound ports or writes to plant PLC/SCADA systems.
