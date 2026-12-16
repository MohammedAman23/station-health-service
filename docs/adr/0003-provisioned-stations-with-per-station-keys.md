# Stations are provisioned first, and each authenticates with its own key

A Station must be provisioned (`POST /stations`, admin-only) before it can report. Provisioning records its Region and returns a Station Key once. Only a SHA-256 hash of the key is stored. A slow password hash is unnecessary because the keys are 32 random bytes, not human-chosen passwords. Every ingest request must carry the key for the Station it reports on. Unknown Stations and wrong keys get 401, and nothing from them is stored. This stops one leaked or forged credential from writing reports for other Stations, and it makes Region master data that a report cannot change.

## Considered Options

- **Auto-create a Station on its first report, with one shared API key.** Simpler to run, but anyone holding the shared key can invent Stations or write reports for any Station, which would quietly corrupt both the poor list and the per-region metrics.
- **An optional `region` field on each report.** Rejected: a Station would be able to move itself between Regions, and the registry value would be pointless. Region belongs to the asset inventory, not to telemetry.

## Consequences

- Reports for a Station that is not provisioned are refused. In production the registry would be fed from the asset inventory, so this is the intended behaviour. For local runs, a seed script provisions demo Stations.
- A batch carries one Station's reports (a backlog flush). A site gateway reporting for many Stations would need a second kind of identity. That is noted as an extension.
- Production would replace the keys with mTLS device certificates (for example AWS IoT Core) or keys rotated by the asset platform. The authentication check is one dependency, so swapping it out does not touch ingest logic.
