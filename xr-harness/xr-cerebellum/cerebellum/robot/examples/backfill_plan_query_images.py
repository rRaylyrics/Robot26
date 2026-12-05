#!/usr/bin/env python3
"""Attach historical Plan input images to the append-only MCP audit log."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from cerebellum_robot.audit import ToolAuditLogger


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", type=Path)
    parser.add_argument(
        "--log-path",
        type=Path,
        default=Path("/tmp/cerebellum_robot/mcp_calls.jsonl"),
    )
    parser.add_argument(
        "--image-dir",
        type=Path,
        default=Path("/tmp/cerebellum_robot/plan_query_inputs"),
    )
    parser.add_argument(
        "--allowed-root",
        action="append",
        type=Path,
        default=[],
    )
    args = parser.parse_args()

    document = json.loads(args.manifest.read_text(encoding="utf-8"))
    queries = document.get("queries")
    if not isinstance(queries, list) or not queries:
        raise ValueError("manifest queries must be a non-empty list")
    allowed_roots = args.allowed_root or [Path("/tmp/cerebellum_robot")]
    audit = ToolAuditLogger(
        args.log_path,
        plan_image_dir=args.image_dir,
        plan_allowed_image_roots=allowed_roots,
    )
    source = f"experiment_backfill:{document.get('experiment_id', 'unknown')}"
    copied = 0
    call_ids = []
    for query in queries:
        call_id = str(query["call_id"])
        observations = query["observations"]
        attachments = audit.log_plan_image_backfill(
            call_id,
            observations,
            source=source,
        )
        failures = [item for item in attachments if "attachment_error" in item]
        if failures:
            raise RuntimeError(
                f"failed to attach images for {call_id}: {failures}"
            )
        copied += len(attachments)
        call_ids.append(call_id)

    print(
        json.dumps(
            {
                "ok": True,
                "experiment_id": document.get("experiment_id"),
                "query_count": len(call_ids),
                "image_count": copied,
                "call_ids": call_ids,
                "log_path": str(args.log_path.resolve()),
                "image_dir": str(args.image_dir.resolve()),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
