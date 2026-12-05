#!/usr/bin/env python3
"""VLA 链路延迟拆分探针：把「网络」和「服务端推理」分开量。

用法：
    python3 cerebellum/platform/tools/vla_latency_probe.py --backend default-vla
    python3 cerebellum/platform/tools/vla_latency_probe.py --uri ws://192.0.2.144:1145 --iters 8

输出四段：
  1. 网络基线   —— ICMP ping RTT、TCP connect、WS 握手+metadata（不含推理）
  2. 会话建立   —— 复用生产同款持久连接（warmup），单独计时
  3. 每拍拆分   —— 每拍：roundtrip（客户端全程）= server.infer_ms（纯推理）
                    + server.queue_ms（服务端排队）+ 网络开销（剩余部分）
  4. 归因结论   —— 按占比直接指出瓶颈在网络还是推理

注意：探针用合成图（每路 ~25KB）；真机三路相机 JPEG 通常更大，
真实运行的「网络开销」会比本探针量到的更高。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import statistics
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

# 复用仓库内 vendored cerebellum_robot（与生产运动环同一实现）。
_REPO_ROBOT_SRC = Path(__file__).resolve().parents[2] / "robot" / "src"
if str(_REPO_ROBOT_SRC) not in sys.path:
    sys.path.insert(0, str(_REPO_ROBOT_SRC))

DEFAULT_INSTRUCTION = "右臂把橙色方块放到白色篮筐里。"
DEFAULT_STATE = {
    "follow1_pos": [0.30, 0.15, 0.20, 0.0, 0.0, 0.0, 0.05],
    "follow2_pos": [0.30, -0.15, 0.20, 0.0, 0.0, 0.0, 0.05],
}


def _uri_from_registry(backend_id: str) -> str:
    path = os.environ.get("VLA_BACKENDS_PATH", "").strip()
    if not path:
        raise SystemExit("set VLA_BACKENDS_PATH for --backend, or specify --uri")
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    for entry in data.get("backends", []):
        if entry.get("id") == backend_id:
            return entry["uri"]
    known = [e.get("id") for e in data.get("backends", [])]
    raise SystemExit(f"registry {path} 里没有 id={backend_id}（现有：{known}）")


def _synth_view(width: int, height: int, seed: int):
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (width, height))
    draw = ImageDraw.Draw(img)
    for y in range(height):
        draw.line([(0, y), (width, y)],
                  fill=(30 + y // 4 % 200, 60 + y // 6 % 150, 90))
    for i in range(40):
        x = (i * 97 + seed * 13) % width
        y = (i * 57 + seed * 29) % height
        draw.rectangle([x, y, x + 40, y + 30],
                       fill=((i * 37) % 255, (i * 91) % 255, (i * 53) % 255))
    return img


def _ping_baseline(host: str, count: int = 8) -> dict | None:
    try:
        proc = subprocess.run(
            ["ping", "-c", str(count), "-i", "0.25", "-W", "2", host],
            capture_output=True, text=True, timeout=count + 20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(
        r"(?:rtt|round-trip).*?=?\s*([\d.]+)/([\d.]+)/([\d.]+)(?:/([\d.]+))?\s*ms",
        proc.stdout)
    loss = re.search(r"([\d.]+)% packet loss", proc.stdout)
    if not match:
        return None
    return {
        "min": float(match.group(1)), "avg": float(match.group(2)),
        "max": float(match.group(3)),
        "mdev": float(match.group(4) or 0.0),
        "loss_pct": float(loss.group(1)) if loss else None,
    }


def _tcp_connect_samples(host: str, port: int, count: int = 5) -> list[float]:
    samples = []
    for _ in range(count):
        t0 = time.perf_counter()
        try:
            sock = socket.create_connection((host, port), timeout=5)
            sock.close()
            samples.append((time.perf_counter() - t0) * 1000.0)
        except OSError:
            pass
        time.sleep(0.05)
    return samples


def _ws_handshake_ms(uri: str, count: int = 2) -> tuple[list[float], dict]:
    """新建连接 → 收到服务端 metadata 的耗时采样；返回 metadata 供展示。"""
    import asyncio

    import msgpack
    import websockets

    async def once() -> tuple[float, dict]:
        t0 = time.perf_counter()
        ws = await websockets.connect(
            uri, compression=None, max_size=None, ping_interval=None,
            open_timeout=10)
        raw = await asyncio.wait_for(ws.recv(), timeout=10)
        elapsed = (time.perf_counter() - t0) * 1000.0
        await ws.close()
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        return elapsed, msgpack.unpackb(raw, raw=False)

    samples, metadata = [], {}
    for _ in range(count):
        elapsed, metadata = asyncio.run(once())
        samples.append(elapsed)
        time.sleep(0.1)
    return samples, metadata


def _fmt(samples_ms: list[float]) -> str:
    if not samples_ms:
        return "全部失败"
    if len(samples_ms) == 1:
        return f"{samples_ms[0]:.1f}ms"
    return (f"min {min(samples_ms):.1f} / avg {statistics.mean(samples_ms):.1f}"
            f" / max {max(samples_ms):.1f} ms")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--backend", help="vla_backends.json 里的条目 id（如 alternate-vla）")
    parser.add_argument("--uri", help="直接指定 ws:// 推理地址（优先于 --backend）")
    parser.add_argument("--iters", type=int, default=5, help="推理拍数（默认 5）")
    parser.add_argument("--width", type=int, default=640)
    parser.add_argument("--height", type=int, default=480)
    parser.add_argument("--image-quality", type=int, default=90)
    parser.add_argument("--instruction", default=DEFAULT_INSTRUCTION)
    args = parser.parse_args()

    if not (args.uri or args.backend):
        parser.error("specify --uri or --backend")
    uri = args.uri or _uri_from_registry(args.backend)
    host = urlparse(uri).hostname
    port = urlparse(uri).port

    print(f"目标: {uri}\n")

    print("── ① 网络基线（不含任何推理）" + "─" * 40)
    ping = _ping_baseline(host)
    if ping:
        loss = f"，丢包 {ping['loss_pct']}%" if ping["loss_pct"] is not None else ""
        print(f"  ICMP ping RTT : min {ping['min']:.1f} / avg {ping['avg']:.1f}"
              f" / max {ping['max']:.1f} ms，抖动 ±{ping['mdev']:.1f}{loss}")
    else:
        print("  ICMP ping RTT : 测量失败（可能被禁 ping）")
    print(f"  TCP connect   : {_fmt(_tcp_connect_samples(host, port))}")
    try:
        hs_samples, metadata = _ws_handshake_ms(uri)
        print(f"  WS 握手+metadata: {_fmt(hs_samples)}")
        print(f"  服务端 metadata : {json.dumps(metadata, ensure_ascii=False)}")
    except Exception as exc:
        print(f"  WS 握手+metadata: 失败（{type(exc).__name__}: {exc}）")
        return 1

    print("\n── ② 会话建立（生产同款持久连接 warmup）" + "─" * 28)
    from cerebellum_robot.vla import infer_action_chunk, warmup_vla_connection

    t0 = time.perf_counter()
    warmup_vla_connection(uri, timeout_s=30.0)
    print(f"  warmup: {(time.perf_counter() - t0) * 1000.0:.1f} ms（含首连握手）")

    print(f"\n── ③ 逐拍拆分（{args.iters} 拍，持久连接上的一问一答）"
          + "─" * (34 - len(str(args.iters))))
    views = {name: _synth_view(args.width, args.height, seed=i)
             for i, name in enumerate(
                 ("camera_front", "camera_left", "camera_right"))}
    header = (f"  {'拍':>2} {'roundtrip':>10} {'推理infer':>10} {'排队queue':>10}"
              f" {'网络开销':>10} {'请求负载':>8}")
    print(header)
    print("  " + "-" * (len(header) - 2))
    rows = []
    for i in range(args.iters):
        result = infer_action_chunk(
            instruction=args.instruction,
            views=views, state=DEFAULT_STATE,
            uri=uri, timeout_s=120,
            image_quality=args.image_quality)
        timing = result.get("server_timing") or {}
        infer_ms = float(timing.get("infer_ms", 0.0))
        queue_ms = float(timing.get("queue_ms", 0.0))
        roundtrip = float(result["roundtrip_ms"])
        network = max(0.0, roundtrip - infer_ms - queue_ms)
        payload_kb = sum(v["encoded_bytes"] for v in result["views"].values()) \
            * 4 / 3 / 1024  # base64 膨胀后大致为原字节 ×4/3
        rows.append({"roundtrip": roundtrip, "infer": infer_ms,
                     "queue": queue_ms, "network": network,
                     "actions": result["action_count"]})
        print(f"  {i + 1:>2} {roundtrip:>9.1f}ms {infer_ms:>9.1f}ms"
              f" {queue_ms:>9.2f}ms {network:>9.1f}ms {payload_kb:>7.0f}KB")

    print("\n── ④ 归因" + "─" * 58)
    avg = {key: statistics.mean(row[key] for row in rows) for key in
           ("roundtrip", "infer", "queue", "network")}
    total = avg["roundtrip"] or 1.0
    for label, key in (("服务端推理 infer", "infer"),
                       ("服务端排队 queue", "queue"),
                       ("网络开销（上行+下行+框架）", "network")):
        pct = avg[key] / total * 100
        bar = "█" * max(1, round(pct / 2.5))
        print(f"  {label:<24} avg {avg[key]:>8.1f}ms  {pct:>5.1f}%  {bar}")
    print(f"  {'整拍 roundtrip':<24} avg {avg['roundtrip']:>8.1f}ms  100.0%")
    if ping:
        print(f"\n  参照：ping RTT avg {ping['avg']:.1f}ms ≈ 纯链路往返底价；"
              f"网络开销高于它说明大头在数据搬运（{rows and '负载见上'}）。")
    bottleneck = "网络" if avg["network"] >= avg["infer"] else "服务端推理"
    print(f"  结论：瓶颈在【{bottleneck}】"
          f"（推理 {avg['infer']:.0f}ms vs 网络 {avg['network']:.0f}ms）。")
    last_views = rows and result["views"] or {}
    per_view_kb = (sum(v["encoded_bytes"] for v in last_views.values())
                   / max(1, len(last_views)) / 1024)
    print(f"  ※ 本次合成图每路 ~{per_view_kb:.0f}KB；"
          "真机相机帧更大，实跑时网络占比只会更高。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
