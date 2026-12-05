#!/usr/bin/env python3
"""Measure end-to-end latency of every platform interaction surface.

Prints a p50/p95 table. Read-only by default: no motion, no config writes.
`--include-infer` additionally runs ONE VLA inference round (no execution).

Usage:
  python cerebellum/scripts/bench_platform_latency.py [--host 127.0.0.1:5006] [--n 7]
                                          [--include-infer] [--json out.json]
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:5006"


def _http(method: str, path: str, body=None, timeout=60.0):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            code = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        code = exc.code
    except Exception as exc:  # timeout / conn refused
        return {"dt_ms": (time.perf_counter() - t0) * 1000, "code": 0,
                "error": f"{type(exc).__name__}: {exc}", "body": None}
    dt = (time.perf_counter() - t0) * 1000
    try:
        payload = json.loads(raw.decode() or "null")
    except Exception:
        payload = None
    return {"dt_ms": dt, "code": code, "error": None, "body": payload,
            "bytes": len(raw)}


def _mcp(tool: str, args: dict, timeout=180.0):
    """Call one MCP tool over the streamable-HTTP endpoint."""
    body = {
        "jsonrpc": "2.0", "id": int(time.time() * 1000) % 100000,
        "method": "tools/call",
        "params": {"name": tool, "arguments": args},
    }
    req = urllib.request.Request(
        BASE + "/mcp", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "Accept": "application/json, text/event-stream"},
        method="POST")
    t0 = time.perf_counter()
    session = {}
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            for k, v in resp.headers.items():
                if k.lower() == "mcp-session-id":
                    session["id"] = v
    except urllib.error.HTTPError as exc:
        raw, code = exc.read(), exc.code
        return {"dt_ms": (time.perf_counter() - t0) * 1000, "code": code,
                "error": f"HTTP {code}: {raw[:200]!r}", "body": None}
    except Exception as exc:
        return {"dt_ms": (time.perf_counter() - t0) * 1000, "code": 0,
                "error": f"{type(exc).__name__}: {exc}", "body": None}
    dt = (time.perf_counter() - t0) * 1000
    text = raw.decode("utf-8", "replace")
    # streamable HTTP may answer as SSE: take the last `data:` line.
    payload = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            line = line[5:].strip()
        if line.startswith("{"):
            try:
                payload = json.loads(line)
            except Exception:
                continue
    if payload is None:
        try:
            payload = json.loads(text)
        except Exception:
            payload = None
    err = None
    if isinstance(payload, dict) and payload.get("error"):
        err = str(payload["error"])[:300]
    # MCP wraps the real answer in result.content[0].text as a JSON string.
    inner = None
    if isinstance(payload, dict):
        res = payload.get("result") or {}
        content = res.get("content") or []
        if content and isinstance(content[0], dict) and content[0].get("text"):
            try:
                inner = json.loads(content[0]["text"])
            except Exception:
                inner = {"_text": content[0]["text"][:200]}
        if res.get("isError"):
            err = err or "tool reported isError"
    return {"dt_ms": dt, "code": 200, "error": err, "body": payload, "inner": inner}


def _stat(name, samples, note=""):
    vals = [s["dt_ms"] for s in samples if s.get("error") is None]
    errs = [s for s in samples if s.get("error") is not None]
    if not vals:
        return {"op": name, "n": 0, "p50": None, "p95": None,
                "min": None, "max": None, "errors": len(errs), "note": note,
                "err_sample": (errs[0]["error"][:160] if errs else None)}
    vals_sorted = sorted(vals)
    return {
        "op": name, "n": len(vals),
        "p50": round(statistics.median(vals), 1),
        "p95": round(vals_sorted[min(len(vals_sorted) - 1, int(len(vals_sorted) * 0.95))], 1),
        "min": round(min(vals), 1), "max": round(max(vals), 1),
        "errors": len(errs), "note": note,
        "err_sample": (errs[0]["error"][:160] if errs else None),
    }


def run(n=7, include_infer=False):
    rows = []

    def sample(fn, name, note="", cases=None):
        out = []
        for _ in range(cases or n):
            out.append(fn())
            time.sleep(0.05)
        rows.append(_stat(name, out, note))
        return out

    # ---- pure HTTP round-trips (platform overhead only) -------------------
    sample(lambda: _http("GET", "/status"), "HTTP GET /status", "平台自身开销基线")
    sample(lambda: _http("GET", "/api/v1/config"), "HTTP GET /api/v1/config", "读全部配置")
    sample(lambda: _http("GET", "/api/v1/system0"), "HTTP GET /api/v1/system0", "System0 快照")
    sample(lambda: _http("GET", "/api/v1/robots/default/observe?include_images=0"),
           "HTTP GET /api/v1/robots/observe (元数据)", "不取像素")
    sample(lambda: _http("GET", "/api/v1/robots/default/observe?include_images=1"),
           "HTTP GET /api/v1/robots/observe (含像素)", "三路 JPEG")
    sample(lambda: _http("GET", "/obs"), "HTTP GET /obs", "旧观测面")
    sample(lambda: _http("GET", "/api/v1/cards"), "HTTP GET /api/v1/cards", "卡片列表")
    sample(lambda: _http("GET", "/api/v1/events?limit=50"), "HTTP GET /api/v1/events", "事件流")
    sample(lambda: _http("GET", "/api/v1/tasks?limit=20"), "HTTP GET /api/v1/tasks", "任务台账")
    sample(lambda: _http("GET", "/api/v1/rap/state"), "HTTP GET /api/v1/rap/state", "RAP 位姿")

    # ---- MCP read tools --------------------------------------------------
    sample(lambda: _mcp("platform_read", {"sections": "overview", "include_frames": "none"}),
           "MCP platform_read(overview, none)", "读面：无帧", cases=5)
    sample(lambda: _mcp("platform_read", {"sections": "overview", "include_frames": "refs"}),
           "MCP platform_read(overview, refs)", "读面：帧引用", cases=5)
    sample(lambda: _mcp("platform_read", {"sections": "overview", "include_frames": "inline"}),
           "MCP platform_read(overview, inline)", "读面：内联像素", cases=4)
    sample(lambda: _mcp("platform_read", {"sections": "settings", "include_frames": "none"}),
           "MCP platform_read(settings)", "140 参数全量", cases=3)
    sample(lambda: _mcp("platform_read", {"sections": "all", "include_frames": "none"}),
           "MCP platform_read(all, none)", "18 分区全量", cases=3)
    sample(lambda: _mcp("platform_read", {"sections": "rap", "include_frames": "none"}),
           "MCP platform_read(rap)", "RAP 能力目录", cases=3)
    sample(lambda: _mcp("rap", {"op": "state", "params": {"targets": [
        {"instance_id": "master_left", "capability": "state"}]}}),
           "MCP rap(state)", "单臂位姿", cases=3)
    sample(lambda: _mcp("rap", {"op": "status"}), "MCP rap(status)", "runtime 健康", cases=3)
    sample(lambda: _mcp("rap", {"op": "profiles"}), "MCP rap(profiles)", "能力 profile", cases=3)
    sample(lambda: _mcp("platform_control", {"domain": "lock", "operation": "get"}),
           "MCP platform_control(lock get)", "租约状态", cases=3)
    # motion_action needs a real action_id; the validation-path cost is what we
    # can measure statelessly (no action is created or executed).
    sample(lambda: _mcp("motion_action", {"action": "home", "dry_run": True,
                                          "confirm": False}),
           "MCP motion_action(home, dry_run)", "回零：仅预览", cases=3)

    # ---- motion: dry-run only (never executes) ---------------------------
    sample(lambda: _mcp("motion_run", {
        "mode": "execute", "dry_run": True, "confirm": False,
        "chunks": [[0.0] * 14] * 4, "control_dt_s": 0.05,
    }), "MCP motion_run(execute, dry_run)", "仅校验，不动机械臂", cases=3)

    # ---- VLA inference (opt-in) -----------------------------------------
    if include_infer:
        sample(lambda: _mcp("motion_run", {
            "mode": "infer", "rounds": 1, "execute": False,
            "instruction": "把紫色餐巾纸放到桌面左侧",
            "collect": ["timing"], "return_images": "refs",
        }, timeout=240), "MCP motion_run(infer)", "VLA 推理一轮（不动）", cases=1)

    # ---- observation cache internals ------------------------------------
    st = _http("GET", "/status").get("body") or {}
    cache = st.get("observation_cache") or {}

    return {"rows": rows, "observation_cache": cache,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}


def main():
    global BASE
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1:5006")
    ap.add_argument("--n", type=int, default=7)
    ap.add_argument("--include-infer", action="store_true")
    ap.add_argument("--json", default="")
    args = ap.parse_args()
    BASE = f"http://{args.host}"

    result = run(n=args.n, include_infer=args.include_infer)

    print(f"\n{'操作':<42}{'n':>3}{'p50':>9}{'p95':>9}{'min':>9}{'max':>9}{'err':>5}  说明")
    print("-" * 116)
    for r in result["rows"]:
        if r["p50"] is None:
            print(f"{r['op']:<42}{r['n']:>3}{'—':>9}{'—':>9}{'—':>9}{'—':>9}"
                  f"{r['errors']:>5}  {r['note']}  ⚠ {r['err_sample']}")
            continue
        print(f"{r['op']:<42}{r['n']:>3}{r['p50']:>9}{r['p95']:>9}"
              f"{r['min']:>9}{r['max']:>9}{r['errors']:>5}  {r['note']}")
    c = result["observation_cache"]
    if c:
        print(f"\nobservation_cache: running={c.get('running')} hits={c.get('hits')} "
              f"misses={c.get('misses')} last_capture_ms={c.get('last_capture_ms')} "
              f"max_age_ms={c.get('max_age_ms')} hz={c.get('hz')}")
    if args.json:
        with open(args.json, "w") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=1)
        print(f"\nJSON → {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
