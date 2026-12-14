# Backend API changes

This log tracks changes to the SmartPlant backend API after commit `5d7ceb9`. WP-00 establishes the log. Clients can continue using the API at that baseline.

Add an entry in the same pull request that changes a request or response. Put the newest entry first and identify the work package, HTTP method, and route in the heading. Use the following fields for each entry.

| Field | What to record |
| --- | --- |
| Previous contract | The affected request or response fields, types, required values, or status codes before the change. |
| New contract | The replacement shape or behavior. Include an example when the difference is easier to see in JSON. |
| Compatibility | State whether the change is breaking and which existing callers it affects. |
| Client migration | Give the steps callers need to take and any transition deadline. If callers need no changes, say so. |

## WP-01 · GET /api/v1/ready

Previously the probe returned a numeric `seeded_plants` count and HTTP 503 when the count was zero. Under the API login an unauthenticated probe has no plant scope. The probe now checks connectivity and schema access, and returns `null` for `seeded_plants`. This is a breaking change for clients that require a number. Use the HTTP status for readiness and the authenticated plants endpoint for the caller's visible plants.
