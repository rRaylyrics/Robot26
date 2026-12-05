"""Save a complete Describe for offline inspection; never calls Read or Write.

The destination must not exist.  The archive is a directory containing the
protobuf JSON and a SHA256 manifest, so contract checks consume the canonical
original bytes rather than a reserialized variant.
"""
import argparse
import asyncio
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from rap.client import Client
from rap.model import dictionary


async def capture(args):
    async with Client(args.address) as client:
        description = await client.describe(timeout=args.timeout)
    version = str(description.protocol_version)
    runtime_id = description.runtime_id
    if version != args.expected_protocol_version:
        raise ValueError(f"expected RAP protocol {args.expected_protocol_version}, got {version}")
    if args.expected_runtime_id is not None and runtime_id != args.expected_runtime_id:
        raise ValueError(f"expected runtime_id {args.expected_runtime_id!r}, got {runtime_id!r}")
    if args.expected_adapter:
        backends = {d.semantics.fields["backend"].string_value
                    for d in description.devices if "backend" in d.semantics.fields}
        if backends != {args.expected_adapter}:
            raise ValueError(f"expected backend {args.expected_adapter!r}, got {sorted(backends)!r}")
    document = dictionary(description)
    payload = (json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()
    try:
        args.output.mkdir(parents=True)
    except FileExistsError:
        raise ValueError(f"archive destination already exists: {args.output}") from None
    (args.output / "describe.json").write_bytes(payload)
    manifest = {
        "format": "rap-describe-archive/v1",
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "source": {"address": args.address, "transport": "RAP.Describe only"},
        "protocol_version": version,
        "runtime_id": runtime_id,
        "devices": len(description.devices),
        "capabilities": len(description.capabilities),
        "healthy": description.status.healthy,
        "files": {"describe.json": {"sha256": hashlib.sha256(payload).hexdigest(), "bytes": len(payload)}},
        "scope": "Complete declaration at one RPC. No device Read, physical conformance, certificate or credential.",
    }
    (args.output / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--address", required=True, help="Exact intended RAP v3 gRPC endpoint")
    parser.add_argument("--expected-runtime-id", help="Reject a description of any other instance")
    parser.add_argument("--expected-protocol-version", default="3", choices=["3"])
    parser.add_argument("--expected-adapter", choices=["robodojo", "x2real", "desktop", "ex002"],
                        help="Optional; valid only when Describe explicitly declares environment semantics.backend. Do not infer it from a platform name")
    parser.add_argument("--output", required=True, type=Path, help="NEW archive directory; refuses to replace")
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args()
    if not args.timeout > 0:
        parser.error("--timeout must be positive")
    manifest = asyncio.run(capture(args))
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
