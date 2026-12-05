"""Local read-only inventory and RAP observation resource accounting."""
from collections import defaultdict

import cache_hub
from cerebellum_robot.platform_observations import local_service


def _source_summary(row):
    return {key: row.get(key) for key in (
        "instance", "capability", "variant", "samples", "bytes", "derived_bytes",
        "dropped", "transport", "age_ms", "error_code", "received_hz", "subscription_hz",
        "retained_ms",
    )}


def snapshot(server, observation):
    # System0 discovery already owns remote probes. Opening this dashboard
    # must not lease new connections, start cameras or send robot requests.
    selected = server._system0_execution_id()
    with server.SYSTEM0_LOCK:
        inventory = server._system0_machines_payload()["machines"]
        kinds = {row["id"]: (server.SYSTEM0_BY_ID.get(row["id"]) or {}).get("kind")
                 for row in inventory}

    service = local_service()
    pool = service.resource_snapshot() if service is not None else None
    sources = defaultdict(list)
    queues = (pool or {}).get("queues") or {}
    conversion = (pool or {}).get("conversion") or {}
    admissions = (pool or {}).get("admission") or {}
    history = (pool or {}).get("history") or {}
    for row in (pool or {}).get("sources", []):
        sources[row["connection"]].append(_source_summary(row))

    info = []
    for item in inventory:
        address = item["address"]
        info.append({
            **{name: item[name] for name in ("id", "label", "online", "error",
                                            "runtime_id", "protocol_version", "capabilities_count")},
            "kind": kinds[item["id"]],
            "execution": item["id"] == selected,
            "admission": admissions.get(address),
            "sources": sources[address],
            "video_history": history.get(address),
            "queue_bytes": queues.get("devices", {}).get(address, 0) if pool else None,
            "conversion_slots": conversion.get("device_active", {}).get(address, 0) if pool else None,
            "conversion_waiters": conversion.get("device_waiters", {}).get(address, 0) if pool else None,
        })

    cache = None
    if pool is not None:
        rows = pool["sources"]
        cache = {
            "sources": len(rows), "source_limit": pool["source_limit"],
            "samples": sum(row["samples"] for row in rows),
            "source_bytes": sum(row["bytes"] for row in rows),
            "derived_bytes": sum(row["derived_bytes"] for row in rows),
            "limit_bytes": pool["store_limit_bytes"],
            "device_limit_bytes": pool["device_limit_bytes"],
            "source_window_s": pool["source_window_s"],
            "queue_bytes": queues["used_bytes"],
            "queue_limit_bytes": queues["max_bytes"],
            "conversion_slots": conversion["active"],
            "conversion_limit": conversion["slots"],
            "conversion_waiters": conversion["waiters"],
            "fallbacks": pool["fallbacks"], "quota_exhausted": pool["quota_exhausted"],
        }

    capture = {
        key: (observation or {}).get(key)
        for key in ("running", "hits", "misses", "age_ms", "last_capture_ms")
    }
    return {"environments": info, "execution": selected, "cache": cache,
            "timelines": cache_hub.timeline_stats(), "capture": capture}
