"""Seed demo data through the public API: provision Stations, then send realistic traffic.

    docker compose run --rm api python scripts/seed.py          # inside the compose network
    python scripts/seed.py --base-url http://127.0.0.1:8000     # from the host

(127.0.0.1, not localhost: on Windows, Python tries IPv6 ::1 first and adds ~2 s per request.)

It uses only the standard library (urllib), so it runs inside the production image with no
extra dependencies. Everything goes through the HTTP API, exactly as a real Station would,
so the seed is also a smoke test of the deployed service.

Demo fleet (12 Stations across 3 Regions):
  * healthy:   online, ~100-250 ms, rare errors
  * degraded:  online but slow (~900 ms) with errors   -> Poor Hygiene (low_score)
  * flapping:  frequently offline                       -> Poor Hygiene (low_score)
  * silent:    provisioned but never reports            -> Stale after STALE_AFTER_SECONDS
plus one Station that retries a report (duplicates) and sends one with a future timestamp,
so the anomaly counts in /metrics have something to show.
"""

import argparse
import json
import os
import random
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta

PROFILES = {
    "healthy": dict(p_offline=0.0, latency=(100, 250), errors=(0, 1)),
    "degraded": dict(p_offline=0.05, latency=(800, 1100), errors=(3, 8)),
    "flapping": dict(p_offline=0.6, latency=(150, 400), errors=(0, 2)),
}

FLEET = [
    ("BLR-001", "south", "healthy"),
    ("BLR-002", "south", "healthy"),
    ("BLR-003", "south", "degraded"),
    ("CHN-001", "south", "healthy"),
    ("DEL-001", "north", "healthy"),
    ("DEL-002", "north", "flapping"),
    ("DEL-003", "north", "healthy"),
    ("JAI-001", "north", "degraded"),
    ("MUM-001", "west", "healthy"),
    ("MUM-002", "west", "healthy"),
    ("PUN-001", "west", "healthy"),
    ("PUN-002", "west", "silent"),
]


def call(base: str, method: str, path: str, body=None, headers=None) -> tuple[int, dict]:
    req = urllib.request.Request(  # noqa: S310  (URL comes from the operator's own flag/env)
        base + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as err:  # 4xx/5xx still carry a JSON body worth printing
        return err.code, json.loads(err.read() or b"{}")


def make_report(station_id: str, ts: datetime, profile: dict, rng: random.Random) -> dict:
    offline = rng.random() < profile["p_offline"]
    return {
        "station_id": station_id,
        "timestamp": ts.isoformat(),
        "connectivity_status": "offline" if offline else "online",
        "latency_ms": 0 if offline else rng.randint(*profile["latency"]),
        "error_count": rng.randint(*profile["errors"]),
        "firmware_version": rng.choice(["2.3.1", "2.3.1", "2.4.0"]),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--base-url", default=os.environ.get("API_BASE_URL", "http://127.0.0.1:8000")
    )
    parser.add_argument("--admin-key", default=os.environ.get("ADMIN_API_KEY"))
    parser.add_argument("--reports", type=int, default=30, help="reports per Station")
    args = parser.parse_args()
    if not args.admin_key:
        parser.error("set ADMIN_API_KEY or pass --admin-key")

    rng = random.Random(7)  # noqa: S311  (demo data, not security)
    now = datetime.now(UTC)
    keys: dict[str, str] = {}

    for station_id, region, _ in FLEET:
        status, body = call(
            args.base_url,
            "POST",
            "/api/v1/stations",
            {"station_id": station_id, "region": region},
            {"X-Admin-Key": args.admin_key},
        )
        if status == 201:
            keys[station_id] = body["station_key"]
            print(f"provisioned {station_id} ({region})")
        else:
            print(f"skip {station_id}: {status} {body.get('detail')} (already seeded?)")

    for station_id, _, profile_name in FLEET:
        if station_id not in keys or profile_name == "silent":
            continue
        # One report a minute for the last N minutes, sent as a single backlog batch.
        reports = [
            make_report(station_id, now - timedelta(minutes=m), PROFILES[profile_name], rng)
            for m in range(args.reports, 0, -1)
        ]
        status, body = call(
            args.base_url,
            "POST",
            "/api/v1/health-reports/batch",
            {"reports": reports},
            {"X-Station-Key": keys[station_id]},
        )
        print(f"{station_id:8} {profile_name:9} batch -> {status} accepted={body.get('accepted')}")

    # Anomalies for the demo: a retried report (duplicate) and a fast clock (future timestamp).
    if "MUM-001" in keys:
        key = {"X-Station-Key": keys["MUM-001"]}
        retry = make_report("MUM-001", now - timedelta(seconds=5), PROFILES["healthy"], rng)
        for _ in range(3):
            print("retry     ->", call(args.base_url, "POST", "/api/v1/health-reports", retry, key))
        future = make_report("MUM-001", now + timedelta(minutes=2), PROFILES["healthy"], rng)
        print("future ts ->", call(args.base_url, "POST", "/api/v1/health-reports", future, key))

    print(
        "\nTry:  GET /api/v1/stations/poor-hygiene   GET /api/v1/metrics   "
        "GET /api/v1/stations/BLR-003/health"
    )


if __name__ == "__main__":
    main()
