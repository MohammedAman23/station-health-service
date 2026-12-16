# Station Health

Tracks how well each EV charging station stays connected to the network, so a network operations centre (NOC) can see which stations need attention.

## Language

**Station**:
A charging station that is provisioned in this service with a region and a **Station Key**, and sends **Health Reports** about itself.
_Avoid_: Charger, device, EVSE

**Station Key**:
The secret a **Station** presents to prove a **Health Report** came from it. It is issued once, when the Station is provisioned.
_Avoid_: API key, token, password

**Region**:
The area a **Station** belongs to, recorded when it is provisioned. It is never taken from a **Health Report**.
_Avoid_: Zone, location, site

**Health Report**:
One observation a **Station** sends about itself at a point in time: whether it is online, its latency, its error count and its firmware version.
_Avoid_: Heartbeat, ping, status update, telemetry event

**Hygiene Score**:
A number from 0 to 100 that judges a **Station's** network health from its most recent **Health Reports**. Health is the raw observation; hygiene is the judgement on it.
_Avoid_: Health score, network score, rating

**Poor Hygiene**:
The condition of a **Station** whose **Hygiene Score** is below the threshold, or which is **Stale**.
_Avoid_: Unhealthy, bad station, failing

**Stale**:
The condition of a **Station** that has made no authenticated request (no **Health Report**, accepted or rejected) for longer than the allowed silence, so its last **Hygiene Score** can no longer be trusted.
_Avoid_: Dead, offline (offline is a value a Station reports; Stale is what we infer when it reports nothing)

**Quarantined Report**:
A **Health Report** from an authenticated **Station** that is kept for investigation but never counts toward a **Hygiene Score**. It always records why it was quarantined: an exact duplicate, a conflicting duplicate, invalid content, a future timestamp, an implausibly old timestamp (a reset clock), or a report for a different Station.
_Avoid_: Rejected report, dead letter, bad report
