# Score on write, with each Station's scoring window stored on its state row

The Hygiene Score is recomputed whenever a Station's reports are accepted. The last 20 observations live as a small ordered JSON array on the Station's `station_state` row, so each ingest costs one insert into `health_reports` plus one single-row update. Scoring never reads `health_reports`, so the per-report cost stays constant however large the history grows. A batch is merged into the window and scored once per Station, not once per report. A late or backlog report older than the oldest entry in a full window is stored without rescoring, because it cannot change the score. "List Poor Hygiene Stations" is therefore a read of `station_state` only, never of history.

## Considered Options

- **Score on read.** Rejected: every poor-list query would have to score every Station (about 2M report rows at 100K Stations), and the cost would grow with the fleet on every dashboard refresh.
- **A periodic scoring job every 30 to 60 minutes.** Rejected for the score itself. It delays detecting a degrading Station by up to the job interval. It also does all the work in one spike per run: at 100K Stations it rescores the whole fleet each time, needs a lock so runs don't overlap, and runs pile up as the fleet grows. Silent Stations are caught by Stale detection at read time either way, so the job would only delay degradation alerts. Periodic jobs remain the right home for fleet-wide analysis that needs history: threshold calibration, per-Station baselines, anomaly detection.
- **Re-read the last 20 reports from `health_reports` on every write.** Simpler, and the starting point, but it puts a range read on every ingest.
- **An exponentially weighted moving average.** Truly O(1) with no stored window, but it changes the score's meaning, handles out-of-order reports badly, and is harder for an operator to read than "the last 20 reports".

## Consequences

- The window is stored twice. `health_reports` stays the source of truth, and `rebuild_state(station_id)` regenerates a Station's state from it. It is tested against the incremental path. It is a function, not yet a fleet-wide command: after a formula change, each Station picks up the new settings at its next accepted report, and a fleet rescore would loop `rebuild_state()` over Stations.
- Concurrent writes for the same Station serialize on its `station_state` row lock. This is harmless because a Station reports rarely compared with the fleet total.
- At scale the same function runs inside SQS consumers, once per consumed batch. Scoring then scales horizontally with consumer count. A FIFO queue grouped by `station_id` would keep each Station's reports in order if needed.
- Scores are stored unrounded. The API returns them to 2 decimals. The poor flag compares the unrounded value, so 59.996 is poor even though it displays as 60.00.
- Re-checked during testing: the stored window stayed, and the parity test (`tests/integration/test_rebuild_parity.py`) guards it against a plain re-read.
