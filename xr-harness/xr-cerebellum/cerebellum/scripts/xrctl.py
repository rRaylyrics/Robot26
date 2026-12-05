"""Command-line client for the XR control plane."""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
import ssl
from urllib.parse import quote, urlencode


def request(path: str, method: str = "GET", body: dict | None = None, *, timeout: float = 45) -> dict:
    base = os.environ.get("XR_CONTROL_URL", os.environ.get("CEREBELLUM_URL", "https://127.0.0.1:5006")).rstrip("/")
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json"}
    token = os.environ.get("XR_CONTROL_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    context = None
    if base.startswith("https://") and os.environ.get("XR_CONTROL_INSECURE", "").lower() in {"1", "true", "yes"}:
        context = ssl._create_unverified_context()
    with urllib.request.urlopen(req, timeout=timeout, context=context) as response:
        return json.loads(response.read().decode() or "{}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="xrctl")
    parser.add_argument("--json", action="store_true", dest="json_output")
    parser.add_argument("--insecure", action="store_true", help="跳过自签 HTTPS 证书校验")
    sub = parser.add_subparsers(dest="resource", required=True)
    sub.add_parser("capabilities").add_argument("action", choices=["list"])
    config = sub.add_parser("config")
    config.add_argument("action", choices=["get", "patch"])
    config.add_argument("--file", help="JSON request body")
    sub.add_parser("vla").add_argument("action", choices=["list"])
    sub.add_parser("watcher").add_argument("action", choices=["list"])
    sub.add_parser("system0").add_argument("action", choices=["status"])
    # 抓夹零点校准（独立维护操作；厂商 auto-zero ~20-30s，同步等结果）。
    # 触发前确认两侧夹爪内没有物体——例程会把双侧压上硬止点。
    gripper_zero = sub.add_parser("gripper-zero", help="抓夹零点校准（夹爪内不得有物体）")
    gripper_zero.add_argument("action", choices=["calibrate"])
    sub.add_parser("mail").add_argument("action", choices=["list"])
    card = sub.add_parser("card")
    card.add_argument("action", choices=["list", "search", "resolve", "validate", "create", "update"])
    card.add_argument("card_id", nargs="?")
    card.add_argument("--file", help="JSON request body")
    card.add_argument("--query")
    card.add_argument("--tag", action="append", dest="tags")
    card.add_argument("--card-type", dest="card_type")
    card.add_argument("--purpose")
    card.add_argument("--match", choices=["all", "any"], default="all")
    card.add_argument("--limit", type=int, default=20)
    dispatch = sub.add_parser("card-dispatch", help="数采任务卡片下发（默认等待数采员确认）")
    dispatch.add_argument("action", choices=["dispatch", "list", "get", "execute", "cancel"])
    dispatch.add_argument("dispatch_id", nargs="?")
    dispatch.add_argument("--card-id")
    dispatch.add_argument("--operator-id")
    dispatch.add_argument("--collector-id")
    dispatch.add_argument("--auto-execute", action="store_true")
    dispatch.add_argument("--reason")
    dispatch.add_argument("--file", help="JSON request body")
    run = sub.add_parser("run")
    run.add_argument("action", choices=[
        "create", "get", "events", "patch", "observe", "action", "watcher",
        "correction", "correction-complete", "takeover", "release",
        "pause", "resume", "stop", "terminate",
    ])
    run.add_argument("run_id", nargs="?")
    run.add_argument("--file", help="JSON request body")
    args = parser.parse_args(argv)
    if args.insecure:
        os.environ["XR_CONTROL_INSECURE"] = "1"
    try:
        body_path = getattr(args, "file", None)
        if body_path:
            with open(body_path, encoding="utf-8") as handle:
                body = json.load(handle)
        else:
            body = None
        if args.resource == "capabilities": result = request("/api/v1/capabilities")
        elif args.resource == "config": result = request("/api/v1/config") if args.action == "get" else request("/api/v1/config", "PATCH", body or {})
        elif args.resource == "vla": result = request("/api/v1/vla-models")
        elif args.resource == "watcher": result = request("/api/v1/watchers")
        elif args.resource == "system0": result = request("/api/v1/system0")
        elif args.resource == "gripper-zero":
            # 平台侧同步阻塞 ~25-35s（最坏 ~60s+），HTTP 读超时给足余量。
            result = request("/gripper-zero/calibrate", "POST", body or {}, timeout=90)
        elif args.resource == "mail": result = request("/api/v1/mail")
        elif args.resource == "card":
            if args.action in {"list", "search"}:
                query = {k: v for k, v in {"query": args.query, "card_type": args.card_type,
                                            "purpose": args.purpose, "match": args.match,
                                            "limit": args.limit}.items() if v not in (None, "")}
                if args.tags: query["tags"] = ",".join(args.tags)
                suffix = "?" + urlencode(query) if query else ""
                result = request("/api/v1/cards" + suffix)
            elif args.action == "resolve":
                payload = body or {}
                if args.card_id: payload.setdefault("card_id", args.card_id)
                result = request("/api/v1/cards/resolve", "POST", payload)
            elif args.action == "validate": result = request("/api/v1/cards/validate", "POST", body or {})
            elif args.action == "create": result = request("/api/v1/cards", "POST", body or {})
            else:
                if not args.card_id: parser.error("card_id is required for update")
                result = request(f"/api/v1/cards/{quote(args.card_id, safe='')}", "PATCH", body or {})
        elif args.resource == "card-dispatch":
            if args.action == "list":
                result = request("/api/v1/cards/dispatches")
            elif args.action == "dispatch":
                payload = dict(body or {})
                if args.card_id: payload.setdefault("card_id", args.card_id)
                if args.operator_id: payload.setdefault("operator_id", args.operator_id)
                if args.collector_id: payload.setdefault("collector_id", args.collector_id)
                if args.auto_execute: payload["auto_execute"] = True
                result = request("/api/v1/cards/dispatch", "POST", payload)
            else:
                if not args.dispatch_id: parser.error("dispatch_id is required")
                suffix = quote(args.dispatch_id, safe="")
                if args.action == "get": result = request(f"/api/v1/cards/dispatches/{suffix}")
                else:
                    payload = dict(body or {})
                    if args.collector_id: payload.setdefault("collector_id", args.collector_id)
                    if args.operator_id: payload.setdefault("operator_id", args.operator_id)
                    if args.reason: payload.setdefault("reason", args.reason)
                    result = request(f"/api/v1/cards/dispatches/{suffix}/{args.action}", "POST", payload)
        else:
            if args.action == "create": result = request("/api/v1/runs", "POST", body or {})
            elif not args.run_id: parser.error("run_id is required")
            elif args.action == "get": result = request(f"/api/v1/runs/{quote(args.run_id, safe='')}")
            elif args.action == "events": result = request(f"/api/v1/runs/{quote(args.run_id, safe='')}/events")
            elif args.action == "patch": result = request(f"/api/v1/runs/{quote(args.run_id, safe='')}/patch", "POST", body or {})
            elif args.action == "observe": result = request(f"/api/v1/runs/{quote(args.run_id, safe='')}/observe", "POST", body or {})
            else: result = request(f"/api/v1/runs/{quote(args.run_id, safe='')}/{args.action}", "POST", body or {})
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"xrctl: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
