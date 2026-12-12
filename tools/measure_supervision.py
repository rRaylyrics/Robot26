#!/usr/bin/env python3
r"""Agent 视觉监督周期测量驱动。

测量工具，不是控制源：本脚本自己不写运动指令，只把 MCP 的
ex001_observe / ex001_vla_status / ex001_task / ex001_vla_start /
ex001_vla_stop 暴露给外部的 Agent 循环，由 Agent 决定何时启动、观察和打断。
同一时刻只允许一个 MCP 会话；运行前确认现场安全、急停在手边。

用法：
    set EX001_SSH_HOST=...  &  set EX001_SSH_PASSWORD=...
    .venv\Scripts\python.exe tools\measure_supervision.py

启动后监听 127.0.0.1 的随机端口，端口号写入 <frames>/../port.txt。
协议是一行 JSON 请求、一行 JSON 响应：

    {"id":1,"cmd":"status"}
    {"id":1,"cmd":"task"}
    {"id":1,"cmd":"start","args":{"instruction":"fold the towel","mode":"sync","max_duration_s":60}}
    {"id":1,"cmd":"observe"}
    {"id":1,"cmd":"stop","args":{"session_id":"..."}}
    {"id":1,"cmd":"shutdown"}

observe 的响应包含 meta（与 MCP 返回的 structured_content 相同）、落盘的
三路 JPEG 路径，以及 t_req_ms / t_res_ms 两个墙钟时间戳，用于计算
"本次观测到下一次观测"的间隔。

环境变量：SUP_OUT 指定帧目录（默认 <temp>/ex001-sup/frames），
SUP_PORT 指定端口（默认 0，随机）。
"""
import asyncio
import base64
import json
import os
from pathlib import Path
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OUT = Path(os.environ.get("SUP_OUT") or Path(tempfile.gettempdir()) / "ex001-sup" / "frames")
OUT.mkdir(parents=True, exist_ok=True)
PORT = int(os.environ.get("SUP_PORT") or 0)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


class Driver:
    def __init__(self, session):
        self.session = session

    async def status(self):
        r = await self.session.call_tool("ex001_vla_status", {})
        return json.loads(r.content[0].text)

    async def task(self):
        r = await self.session.call_tool("ex001_task", {})
        return r.structured_content or json.loads(r.content[0].text)

    async def start(self, args):
        r = await self.session.call_tool("ex001_vla_start", args)
        return json.loads(r.content[0].text)

    async def stop(self, args):
        r = await self.session.call_tool("ex001_vla_stop", args)
        return json.loads(r.content[0].text)

    async def observe(self):
        t0 = time.time()
        r = await self.session.call_tool("ex001_observe", {})
        t1 = time.time()
        if r.is_error:
            return {"ok": False, "error": "".join(getattr(c, "text", "") for c in r.content),
                    "t_req_ms": round(t0 * 1000, 1), "t_res_ms": round(t1 * 1000, 1)}
        items, meta, jpeg, i = r.content, None, {}, 0
        while i < len(items):
            c = items[i]
            if c.type == "text" and meta is None and c.text.startswith("{"):
                meta = json.loads(c.text)
            elif c.type == "text":
                jpeg[c.text.strip()] = items[i + 1].data
                i += 1
            i += 1
        files, tag = {}, (meta or {}).get("stream", "s")[:6]
        for name, b64 in jpeg.items():
            p = OUT / ("obs-%s-%s-%s.jpg" % (tag, (meta or {}).get("seq", "x"), name))
            p.write_bytes(base64.b64decode(b64))
            files[name] = str(p)
        return {"ok": True, "meta": meta, "files": files,
                "t_req_ms": round(t0 * 1000, 1), "t_res_ms": round(t1 * 1000, 1)}


async def handle(driver, reader, writer):
    try:
        while True:
            line = await reader.readline()
            if not line:
                break
            req = json.loads(line)
            cmd, args = req.get("cmd"), req.get("args") or {}
            try:
                if cmd == "shutdown":
                    writer.write((json.dumps({"id": req.get("id"), "result": {"ok": True}}) + "\n").encode())
                    await writer.drain()
                    log("shutdown requested")
                    os._exit(0)
                handler = getattr(driver, cmd, None)
                if handler is None:
                    res = {"ok": False, "error": "unknown cmd " + str(cmd)}
                else:
                    res = await handler(args) if cmd in ("start", "stop") else await handler()
                log(cmd, "ok" if res.get("ok", True) else "ERR")
            except Exception as exc:
                res = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
                log(cmd, "EXC", res["error"])
            writer.write((json.dumps({"id": req.get("id"), "result": res}) + "\n").encode())
            await writer.drain()
    except Exception as exc:
        log("client error", repr(exc))
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def main():
    from mcp.client.stdio import stdio_client, StdioServerParameters
    from mcp.client import ClientSession

    for name in ("EX001_SSH_HOST", "EX001_SSH_PASSWORD"):
        if not os.environ.get(name):
            raise SystemExit("Missing " + name + " in the environment")
    params = StdioServerParameters(command=sys.executable,
                                   args=[str(ROOT / "server" / "ex001_mcp.py")],
                                   env=dict(os.environ))
    async with stdio_client(params) as (rd, wr):
        async with ClientSession(rd, wr) as session:
            init = await session.initialize()
            log("mcp ready:", init.server_info.name)
            driver = Driver(session)
            server = await asyncio.start_server(
                lambda r, w: handle(driver, r, w), "127.0.0.1", PORT)
            port = server.sockets[0].getsockname()[1]
            (OUT.parent / "port.txt").write_text(str(port), encoding="ascii")
            log("listening", port, "frames", OUT)
            async with server:
                await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
