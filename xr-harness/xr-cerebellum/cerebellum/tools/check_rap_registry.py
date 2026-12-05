#!/usr/bin/env python3
"""Validate a multi-endpoint RAP candidate list without touching production.

Input (JSON)::

    {"schema": 1, "endpoints": [
      "198.51.100.64:50120",
      {"id": "x2real-lab", "address": "198.51.100.64:50120",
       "label": "X2Real lab", "role": "executor"},
      {"id": "desktop2", "motion_addr": "192.0.2.132:50055",
       "media_stream_base": "http://192.0.2.132:25938"}
    ]}

A bare string is accepted as an endpoint address and receives a stable
``rap-<sha12>`` id.  The command only validates the declarative connection and
prints a sanitized diagnostics report.  It never installs, selects, probes a
robot, or writes into the platform data root.  Pass ``--output-dir`` to write
provider manifests explicitly (one ``<id>.json`` per accepted endpoint); those
files still require the normal extension profile + System0 activation.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "cerebellum"), str(ROOT / "cerebellum/platform"),
                str(ROOT / "cerebellum/robot/src")]

from data_sources.system0_registry import Registry  # noqa: E402
from plugins.device_providers import DeviceProviderError  # noqa: E402


def _load(path: Path):
    value = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(value, list):
        return value
    if isinstance(value, dict) and isinstance(value.get("endpoints"), list):
        return value["endpoints"]
    raise ValueError("registry JSON must be a list or {endpoints: [...]}")


def _candidate(item):
    if isinstance(item, str):
        item = {"address": item}
    if not isinstance(item, dict):
        raise ValueError("endpoint must be a string or object")
    address = item.get("address") or item.get("motion_addr") or item.get("url")
    if not isinstance(address, str) or not address.strip():
        raise ValueError("endpoint needs address/motion_addr")
    address = address.strip()
    endpoint_id = str(item.get("id") or "").strip()
    if not endpoint_id:
        endpoint_id = "rap-" + hashlib.sha256(address.encode()).hexdigest()[:12]
    target = {"id": endpoint_id, "motion_addr": address}
    for key in ("label", "media_stream_base", "role", "input_targets",
                "input_rate_hz"):
        if key in item and item[key] not in (None, ""):
            target[key] = item[key]
    connection = Registry.validate_connection(target)
    return endpoint_id, connection


def _manifest(endpoint_id, connection, backend=""):
    detail = f"{backend}: RAP v3 endpoint" if backend else "RAP v3 endpoint"
    return {
        "schema": 1, "kind": "rap", "id": endpoint_id, "version": "1",
        "protocol": "rap-connection-v1", "detail": detail,
        "target": connection,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True,
                        help="multi-endpoint JSON candidate list")
    parser.add_argument("--output-dir", type=Path,
                        help="explicit directory for accepted provider manifests")
    args = parser.parse_args(argv)
    try:
        items = _load(args.input)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    results, manifests, seen = [], {}, set()
    for index, item in enumerate(items):
        try:
            endpoint_id, connection = _candidate(item)
            if endpoint_id in seen:
                raise ValueError(f"duplicate endpoint id {endpoint_id!r}")
            seen.add(endpoint_id)
            backend = str((item or {}).get("backend") or "") if isinstance(item, dict) else ""
            manifests[endpoint_id] = _manifest(endpoint_id, connection, backend)
            results.append({"index": index, "id": endpoint_id,
                            "address": connection["motion_addr"],
                            "accepted": True})
        except (ValueError, TypeError, DeviceProviderError) as exc:
            results.append({"index": index, "accepted": False,
                            "error": str(exc)})
    if args.output_dir is not None:
        args.output_dir.mkdir(parents=True, exist_ok=True)
        for endpoint_id, manifest in manifests.items():
            path = args.output_dir / f"{endpoint_id}.json"
            with path.open("x", encoding="utf-8") as stream:
                json.dump(manifest, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
    report = {"ok": all(row["accepted"] for row in results),
              "accepted": sum(row["accepted"] for row in results),
              "rejected": sum(not row["accepted"] for row in results),
              "endpoints": results,
              "manifests_written": sorted(manifests) if args.output_dir else []}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
