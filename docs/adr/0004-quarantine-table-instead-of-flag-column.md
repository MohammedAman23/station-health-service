# Rejected reports go to a separate quarantine table, not a flag on the reports table

Every report from an authenticated Station that is not accepted (an exact duplicate, a conflicting duplicate, invalid content, a future timestamp, an implausibly old timestamp, or a station mismatch) is stored in `quarantined_reports` with its reason and raw payload. The `health_reports` table holds only accepted reports, with a plain unique constraint on `(station_id, timestamp)`. Repeated duplicates and conflicts are worth keeping because they are anomaly signals (firmware bugs, retry storms, spoofing, clock drift). They are kept apart so no scoring or metrics query can count them by accident.

## Considered Options

- **An `is_duplicate` flag column on `health_reports`.** This was the first idea. Rejected because every scoring and metrics query would need `WHERE NOT is_duplicate`, and forgetting it once would silently skew scores. The unique constraint would also have to become a partial index.
- **Drop duplicates silently (plain idempotent insert).** Rejected because it throws away the anomaly signal.

## Consequences

- Duplicate handling: the first write wins. An exact repeat returns 200 `duplicate`, because a retry is a success. A conflicting payload for the same `(station_id, timestamp)` returns 409, because it is contradictory data and retrying will not fix it.
- Only authenticated Stations reach quarantine. Unauthenticated requests get 401 and nothing is stored, so quarantine cannot be used to fill the disk. (Counting them belongs at the gateway or in access logs.)
- Quarantine can have a shorter retention period than `health_reports`.
- Strict rule: no future timestamps, with no tolerance. A Station with a fast clock lands in quarantine as `future_timestamp` rather than vanishing. Accurate Station clocks (NTP) are a documented operational dependency.
