"""HTTP + real database: station health, the Poor Hygiene list, metrics, Stale detection."""

from tests.integration.conftest import make_report

POOR = "/api/v1/stations/poor-hygiene"


def send(client, key, report):
    resp = client.post("/api/v1/health-reports", json=report, headers={"X-Station-Key": key})
    assert resp.status_code == 201, resp.text


def make_poor(client, clock, provision, station_id, region="south", latency=900):
    """Provision a Station and give it one bad report (offline -> score 20, or slow)."""
    key = provision(station_id, region)
    send(
        client,
        key,
        make_report(
            clock, station_id, connectivity_status="online", latency_ms=latency, error_count=10
        ),
    )
    return key


def test_unknown_station_health_is_404(client):
    assert client.get("/api/v1/stations/NOPE/health").status_code == 404


def test_a_healthy_station_is_not_on_the_poor_list(client, clock, provision):
    send(client, provision("ST-OK"), make_report(clock, "ST-OK"))
    assert client.get(POOR).json()["items"] == []


def test_a_low_score_station_is_listed_with_its_reason(client, clock, provision):
    make_poor(client, clock, provision, "ST-BAD")
    items = client.get(POOR).json()["items"]
    assert [(i["station_id"], i["reasons"]) for i in items] == [("ST-BAD", ["low_score"])]


def test_a_silent_station_becomes_stale_after_the_configured_time(client, clock, provision):
    send(client, provision("ST-1"), make_report(clock, "ST-1"))

    clock.advance(minutes=14)
    assert client.get("/api/v1/stations/ST-1/health").json()["is_stale"] is False

    clock.advance(minutes=2)  # 16 minutes of silence > 15 minute default
    assert client.get("/api/v1/stations/ST-1/health").json()["is_stale"] is True
    assert client.get(POOR).json()["items"][0]["reasons"] == ["stale"]


def test_a_provisioned_station_that_never_reports_goes_stale(client, clock, provision):
    provision("ST-NEVER")
    clock.advance(minutes=16)
    items = client.get(POOR).json()["items"]
    assert items[0]["station_id"] == "ST-NEVER"
    assert items[0]["hygiene_score"] is None


def test_stale_stations_come_first_then_worst_score_first(client, clock, provision):
    provision("ST-SILENT")
    clock.advance(minutes=16)
    make_poor(client, clock, provision, "ST-A", latency=900)  # a bit better
    make_poor(client, clock, provision, "ST-B", latency=5000)  # worst score

    order = [i["station_id"] for i in client.get(POOR).json()["items"]]
    assert order == ["ST-SILENT", "ST-B", "ST-A"]


def test_cursor_pages_cover_every_poor_station_exactly_once(client, clock, provision):
    ids = [f"ST-{n:02d}" for n in range(7)]
    for sid in ids:
        make_poor(client, clock, provision, sid)

    seen, cursor = [], None
    while True:
        params = {"limit": 3} | ({"cursor": cursor} if cursor else {})
        page = client.get(POOR, params=params).json()
        seen += [i["station_id"] for i in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break

    assert sorted(seen) == ids
    assert len(seen) == len(set(seen))


def test_a_tampered_cursor_is_422(client):
    assert client.get(POOR, params={"cursor": "garbage"}).status_code == 422


def test_metrics_group_by_region_and_count_poor_and_stale(client, clock, provision):
    send(client, provision("N-1", "north"), make_report(clock, "N-1", latency_ms=100))
    make_poor(client, clock, provision, "N-2", region="north", latency=900)
    send(client, provision("S-1", "south"), make_report(clock, "S-1", latency_ms=300))

    body = client.get("/api/v1/metrics").json()
    regions = {r["region"]: r for r in body["regions"]}

    assert body["overall"]["station_count"] == 3
    assert body["overall"]["poor_count"] == 1
    assert regions["north"]["station_count"] == 2
    assert regions["north"]["avg_latency_ms"] == 500.0  # (100 + 900) / 2, per-Station average
    assert regions["south"]["poor_count"] == 0
    assert body["overall"]["avg_latency_ms"] == 433.33  # (100 + 900 + 300) / 3


def test_metrics_list_the_stations_with_most_quarantined_reports(client, clock, provision):
    key = provision("ST-NOISY")
    report = make_report(clock, "ST-NOISY")
    send(client, key, report)
    for _ in range(3):  # the same report retried three times: three duplicates
        client.post("/api/v1/health-reports", json=report, headers={"X-Station-Key": key})

    top = client.get("/api/v1/metrics").json()["top_quarantined"]
    assert top == [{"station_id": "ST-NOISY", "quarantined": 3}]


def test_healthz_reports_ok_when_the_database_answers(client):
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_the_openapi_spec_documents_the_ingest_payload(client):
    spec = client.get("/openapi.json").json()
    body = spec["paths"]["/api/v1/health-reports"]["post"]["requestBody"]
    props = body["content"]["application/json"]["schema"]["properties"]
    assert {"station_id", "timestamp", "connectivity_status", "latency_ms"} <= set(props)


def test_swagger_offers_both_keys_and_each_route_asks_for_its_own(client):
    spec = client.get("/openapi.json").json()
    header_of = {name: s["name"] for name, s in spec["components"]["securitySchemes"].items()}
    assert sorted(header_of.values()) == ["X-Admin-Key", "X-Station-Key"]

    def headers_for(path):
        return {header_of[name] for req in spec["paths"][path]["post"]["security"] for name in req}

    assert headers_for("/api/v1/stations") == {"X-Admin-Key"}
    assert headers_for("/api/v1/health-reports") == {"X-Station-Key"}
    assert headers_for("/api/v1/health-reports/batch") == {"X-Station-Key"}
