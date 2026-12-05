#!/usr/bin/env python3
"""无依赖的 XR Cerebellum 平台操作 CLI（任务卡片 + 全操作面）。

给 xr-harness/Agent 或飞书导入脚本使用：卡片 JSON 仍由 5006 端点做权威校验，
CLI 只负责读取/发送，避免 Agent 复刻服务端规则。密钥参数只在本次 run 内存中
存在，不会写回卡片文件。

除「改平台源码」之外，操作员在 WebUI 能做的一切都可以由 Agent 经此 CLI 完成：
读取（state/runs/logs/mail/settings/watcher presets/vla backends、统一控制面快照）全开放、
透明、`--json` 稳定输出；写操作（设置、卡片、XR/System 0、运行中 Plan/队列及
runtime 覆盖）必须显式 `--yes`；`/stop` 是安全通道，恒免确认；`run` 发车沿用
skill 的确认纪律。所有请求都可通过 `--actor`/`XR_CONTROL_ACTOR` 标识 Agent，
并携带控制面 owner/lease，受持久化 Agent 写锁约束。

常用：
  task_card_cli.py page [分区]                  # 页面任务提交栏一一对应读口
  task_card_cli.py params [--panel watcher]     # 查看参数注册表（可按面板过滤）
  task_card_cli.py check card.json              # 干跑校验卡片（不落库）
  task_card_cli.py run tc-xxxx --operator-id op # 按卡片发起一轮运行
  task_card_cli.py watch <task_id>              # 盯到终局（进度流式、退出码判终态）
  task_card_cli.py logs <task_id> --tail 40     # 读 VLA/Watcher 日志尾
  task_card_cli.py state                        # 实时状态快照
  task_card_cli.py control snapshot             # 统一控制面快照（CLI/HTTP/MCP 同契约）
  task_card_cli.py control lock acquire --owner collector-01 --yes
  task_card_cli.py runtime-plan append <task_id> --instruction "下一步" --yes
  task_card_cli.py control call vla list                 # 统一控制面读/写入口
  task_card_cli.py settings set <key> <value> --yes      # 改平台开关（显式确认）
"""
from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


# 出厂形态整站自签 HTTPS（平台 :5006 自 provision 恒发证书）；明文 http:// 直连
# 会被 TLS 端口直接掐线（--insecure 拨的是证书校验，协议仍错）。
DEFAULT_URL = os.environ.get("CEREBELLUM_URL", "https://127.0.0.1:5006").rstrip("/")
NON_RUN_KEYS = {
    "task_id", "grounding_id", "judge_hz", "input_hz", "asr_url",
    "asr_enabled", "asr_recognize", "asr_streaming",
    "asr_delivery_mode", "asr_partial_mode", "asr_vad_backend",
    "asr_vad_max_end_silence_time", "asr_vad_max_start_silence_time",
    "asr_vad_max_single_segment_time", "asr_vad_speech_noise_thres",
    "asr_vad_sil_to_speech_time_thres", "asr_vad_speech_to_sil_time_thres",
    "asr_auto_stop_silence_ms", "asr_auto_stop_min_ms",
    "asr_auto_stop_rms_threshold",
}

# Every legacy CLI command eventually goes through the same HTTP control-plane
# guard as the generic ``control call`` command.  Keep the optional ownership
# headers in one process-local context so existing helper/test call signatures
# stay stable while settings/card/XR/System 0 writes can still honor the
# persistent Agent policy and an explicitly acquired lease.
_REQUEST_CONTEXT = {
    "owner": os.environ.get("XR_CONTROL_OWNER", "").strip(),
    "token": os.environ.get("XR_CONTROL_LOCK", "").strip(),
    "actor": os.environ.get("XR_CONTROL_ACTOR", "").strip(),
}


def _set_request_context(*, owner=None, token=None, actor=None):
    """Set headers used by :func:`request` for this CLI invocation."""
    if owner is not None:
        _REQUEST_CONTEXT["owner"] = str(owner or "").strip()
    if token is not None:
        _REQUEST_CONTEXT["token"] = str(token or "").strip()
    if actor is not None:
        _REQUEST_CONTEXT["actor"] = str(actor or "").strip()

# 页面任务提交栏的分区布局（分组↔键）单一声明源在服务端的 param_registry
# （GET /page-layout）——CLI 不自带第二份分组表，防两份真相漂移。


def request(base: str, method: str, path: str, body=None, insecure=False):
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    # Do not send empty headers: omission preserves the historical operator
    # compatibility semantics on older platform builds.
    if _REQUEST_CONTEXT.get("owner"):
        headers["X-Control-Owner"] = _REQUEST_CONTEXT["owner"]
    if _REQUEST_CONTEXT.get("token"):
        headers["X-Control-Lock"] = _REQUEST_CONTEXT["token"]
    if _REQUEST_CONTEXT.get("actor"):
        headers["X-Control-Actor"] = _REQUEST_CONTEXT["actor"]
    req = Request(base.rstrip("/") + path, data=data, method=method,
                  headers=headers)
    context = ssl._create_unverified_context() if insecure else None
    try:
        with urlopen(req, timeout=30, context=context) as response:
            payload = response.read().decode("utf-8")
            return json.loads(payload) if payload else {}
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(detail)
            if isinstance(parsed, dict):
                detail = parsed.get("error") or parsed.get("code") or detail
        except (ValueError, AttributeError):
            pass
        raise SystemExit(f"HTTP {exc.code}: {detail}") from exc
    except URLError as exc:
        raise SystemExit(f"无法连接小脑 {base}: {exc.reason}") from exc


def load_json(path: str):
    if path == "-":
        return json.load(sys.stdin)
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def print_json(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def parse_typed_value(raw: str):
    """settings set 的值类型解析:json.loads 成功用它(true/3/[1]/{"a":1}/"str"),
    否则按原文本字符串——操作员写 cycles 50、led true、label 桌面整理 都对。"""
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def parse_control_json(raw: str):
    """Parse a control-plane payload from inline JSON or ``@FILE``.

    Keeping this helper in the no-dependency CLI makes MCP/terminal scripts use
    exactly the server's JSON envelope without inventing another mini-schema.
    """
    value = str(raw or "").strip()
    if not value:
        return {}
    if value.startswith("@"):
        return load_json(value[1:])
    try:
        parsed = json.loads(value)
    except ValueError as exc:
        raise SystemExit(f"控制面 payload 不是合法 JSON（可用 @FILE）: {exc}") from exc
    if not isinstance(parsed, dict):
        raise SystemExit("控制面 payload 必须是 JSON 对象")
    return parsed


def _normalize_global_options(argv):
    """Allow connection/confirmation flags before *or* after a subcommand.

    ``argparse`` only recognizes options declared on the active parser.  The
    CLI historically documented both ``--yes settings set ...`` and the more
    natural ``settings set ... --yes`` forms, but only the former worked
    because ``--yes`` lived on the root parser.  Pull the truly global
    connection/actor flags to the front before parsing; this keeps one source of truth for
    defaults and avoids duplicating options on every nested subparser.  A
    conventional ``--`` terminator is honored so a caller can still pass a
    literal flag-like positional value when needed.
    """
    source = list(sys.argv[1:] if argv is None else argv)
    prefix = []
    rest = []
    i = 0
    terminated = False
    while i < len(source):
        item = source[i]
        if item == "--":
            terminated = True
            rest.append(item)
            rest.extend(source[i + 1:])
            break
        if not terminated and item in {"--yes", "--insecure"}:
            prefix.append(item)
            i += 1
            continue
        if not terminated and item in {"--url", "--actor"}:
            # Keep the value paired with --url; argparse will produce its
            # usual missing-value diagnostic if the caller omitted it.
            prefix.append(item)
            if i + 1 < len(source):
                prefix.append(source[i + 1])
                i += 2
            else:
                i += 1
            continue
        if not terminated and (
            item.startswith("--url=") or item.startswith("--actor=")
        ):
            prefix.append(item)
            i += 1
            continue
        rest.append(item)
        i += 1
    return prefix + rest


def require_yes(args, what: str):
    """写操作确认纪律:每次显式 --yes,文案指认动作,让 Agent/操作员复述成本几乎
    为零但不可静默越过;/stop 安全通道不走这道门。"""
    if not getattr(args, "yes", False):
        raise SystemExit(f"拒绝执行「{what}」:请复述确认后追加 --yes")


def last_lines(text: str, n: int) -> str:
    if n <= 0:
        return text.rstrip("\n")
    lines = text.splitlines()
    return "\n".join(lines[-n:])


def read_log_slice(base: str, path: str, insecure: bool, offset: int = 0, tail: int = 200):
    """/logs、/mail 共用的字节游标读:服务端应答 {missing,data,offset,truncated};
    tail<0 表示从头全量(受服务端单次上限截断,够用)。"""
    sep = "&" if "?" in path else "?"
    payload = request(base, "GET", f"{path}{sep}offset={offset}", insecure=insecure)
    data = payload.get("data", "")
    return last_lines(data, tail), payload


def follow_stream(base: str, path: str, args, tail: int, label: str):
    """-f 跟随:2s 一拍增量打印;--follow-secs 到时即退(Agent 侧总要可预期的时限,
    不设时打印说明后跟随到 Ctrl-C)。"""
    offset = 0
    deadline = time.monotonic() + args.follow_secs if args.follow_secs > 0 else None
    flushed = False
    while True:
        text, payload = read_log_slice(base, path, args.insecure, offset=offset, tail=tail)
        if payload.get("missing") and not flushed:
            print(f"[{label}] 等待文件出现…", file=sys.stderr)
        if text:
            print(text, flush=True)
            flushed = True
        offset = int(payload.get("offset") or offset)
        if deadline is not None and time.monotonic() >= deadline:
            return 0
        time.sleep(2)


def find_task(base: str, insecure: bool, task_id: str):
    payload = request(base, "GET", "/tasks", insecure=insecure)
    for item in (payload.get("tasks") or []):
        if item.get("task_id") == task_id:
            return item
    return None


def watch_loop(base: str, task_id: str, args):
    """盯一轮运行到终局:每 --interval 秒对比 /tasks 条目,进度/状态变化即打印一行;
    终局(条目从 active 翻非 active,且 verdict/loop_rc 有任一)打印最终 JSON 并退出。
    退出码:0=complete,1=error/非零 rc,2=超时,3=任务不存在。中止(verdict 为空、
    rc 为 None 但已非 active)按 1 处理并注明。"""
    deadline = time.monotonic() + args.timeout
    seen = None
    item = find_task(base, args.insecure, task_id)
    if item is None:
        # 刚发车后台还没建目录:给 --interval 宽限一轮再判不存在。
        time.sleep(args.interval)
        item = find_task(base, args.insecure, task_id)
        if item is None:
            print(f"任务不存在:{task_id}(/tasks 里查不到)", file=sys.stderr)
            return 3
    while True:
        item = find_task(base, args.insecure, task_id)
        if item is not None:
            mark = {
                "active": bool(item.get("active")),
                "verdict": item.get("verdict"),
                "watcher_state": item.get("watcher_state"),
                "watcher_progress": item.get("watcher_progress"),
                "loop_rc": item.get("loop_rc"),
                "recording": (item.get("recording") or {}).get("status"),
            }
            if mark != seen:
                print(json.dumps({"task_id": task_id, **mark}, ensure_ascii=False), flush=True)
                seen = mark
            if not mark["active"] and (mark["verdict"] or mark["loop_rc"] is not None):
                print_json(item)
                if mark["verdict"] == "error" or (isinstance(mark["loop_rc"], int) and mark["loop_rc"] != 0):
                    return 1
                return 0 if mark["verdict"] == "complete" else 1
        if time.monotonic() >= deadline:
            print(f"watch 超时({args.timeout}s):任务仍在运行或不可见", file=sys.stderr)
            return 2
        time.sleep(args.interval)


def _param_row(spec, settings, prefs):
    """页面分区读口的单行参数：注册表元数据 + 当前值。值优先级：浏览器偏好
    影子(/ui-prefs,页面真值)> 平台持久默认(settings,新浏览器水合底)。
    spec 缺失（新键未注册/旧服务端）按原样 key 退化展示，绝不丢。"""
    key = spec.get("key") if spec else None
    row = {"key": key,
           "label": (spec or {}).get("label"),
           "kind": (spec or {}).get("kind"),
           "value": None, "default": (spec or {}).get("default"),
           "secret": bool((spec or {}).get("secret"))}
    if key is not None:
        if key in prefs:
            row["value"] = prefs[key]
            row["source"] = "browser"   # 页面真值（浏览器影子）
        else:
            row["value"] = settings.get(key)
            row["source"] = "platform"  # 平台默认（页面同此值）
    return row


def page_payload(base: str, insecure: bool):
    """页面任务提交栏整栏读口：draft + 五大分区，一次聚合。分区结构取服务端
    /page-layout(param_registry 单一声明);值三层合并:浏览器偏好影子
    (ui_prefs,localStorage 现行=页面真值)> 平台持久默认(settings)>
    xr-harness/system0 各自账本。每行带 source 标值从哪来。"""
    try:
        layout = request(base, "GET", "/page-layout", insecure=insecure)
    except SystemExit as exc:
        raise SystemExit(
            f"page 读口需要配套平台:服务端 {base} 没有 /page-layout({exc})"
            "——请部署本提交配套的 param_registry/server 后再用") from exc
    settings = request(base, "GET", "/settings", insecure=insecure).get("settings") or {}
    registry = request(base, "GET", "/params", insecure=insecure)
    specs = {p.get("key"): p for p in (registry.get("params") or [])
             if isinstance(p, dict) and p.get("key")}
    try:
        prefs_ledger = request(base, "GET", "/ui-prefs", insecure=insecure)
        prefs = prefs_ledger.get("prefs") or {}
        prefs_updated = prefs_ledger.get("updated_at_unix_ms") or 0
    except SystemExit:
        prefs, prefs_updated = {}, 0  # 影子缺位降级:页面真值不可读时如实降级
    sections = []
    for section in layout.get("sections") or []:
        kind = section.get("kind")
        rendered = {"id": section.get("id"), "label": section.get("label"),
                    "kind": kind}
        if kind == "draft":
            rendered["draft"] = request(base, "GET", "/plan-draft",
                                        insecure=insecure).get("draft")
        elif kind == "settings-groups":
            rendered["groups"] = [
                {"id": g.get("id"), "label": g.get("label"),
                 "params": [_param_row(specs.get(k, {"key": k}), settings, prefs)
                            for k in g.get("keys") or []]}
                for g in section.get("groups") or []]
        elif kind == "xr-harness":
            rendered["fields"] = _xr_harness_fields(base, insecure,
                                                    section.get("fields") or [])
        elif kind == "system0":
            rendered.update(_system0_section(base, insecure, settings,
                                             section.get("fields") or []))
        if rendered.get("id") == "motion":
            config = request(base, "GET", "/config", insecure=insecure)
            rendered["vla_default"] = config.get("vla_default")
            rendered["vla_options"] = config.get("vla_options")
        sections.append(rendered)
    return {"ok": True,
            "note": "值优先级:浏览器影子(browser,页面真值)> 平台默认"
                    "(platform);影子键清单与分区布局见服务端 param_registry",
            "ui_prefs_updated_at_unix_ms": prefs_updated,
            "sections": sections}


def _xr_harness_fields(base, insecure, declared):
    """XR-Harness 分区:按布局声明的字段序填值(API Key 永不回明文)。"""
    xrh = request(base, "GET", "/xr-harness", insecure=insecure).get("config") or {}
    values = {
        "auto_launch": {"value": xrh.get("auto_launch")},
        "model_base_url": {"value": xrh.get("model_base_url")},
        "model_name": {"value": xrh.get("model_name")},
        "api_key": {"value": (f"已配置（尾号 {xrh.get('api_key_tail')}）"
                              if xrh.get("api_key_set") else "未配置"),
                    "api_key_set": bool(xrh.get("api_key_set")),
                    "api_key_tail": xrh.get("api_key_tail") or ""},
    }
    fields = []
    for f in declared:
        fields.append({**f, **values.get(f.get("key"), {"value": None}),
                       "source": "platform"})
    return fields


def _system0_section(base, insecure, settings, declared):
    """System 0 分区:按布局声明的字段序填值;附可选执行层清单。"""
    s0 = request(base, "GET", "/system0", insecure=insecure)
    values = {
        "selected": {"value": s0.get("selected"),
                     "selected_profile": s0.get("selected_profile"),
                     "source": "platform"},
        "gripper_reverse": {"value": s0.get("gripper_reverse"),
                            "source": "platform"},
        "master_follow": {"value": settings.get("master_follow"),
                          "source": "platform"},
    }
    fields = []
    for f in declared:
        fields.append({**f, **values.get(f.get("key"), {"value": None})})
    return {"fields": fields, "options": s0.get("options"),
            "updated_at": s0.get("updated_at")}


def card_run_payload(card, operator_id: str, vlm_api_key: str = ""):
    flat = {}
    for group in card.get("groups") or []:
        if isinstance(group, dict) and isinstance(group.get("params"), dict):
            flat.update(group["params"])
    payload = {k: v for k, v in flat.items() if k not in NON_RUN_KEYS and v not in (None, "")}
    instruction = card.get("instruction") or {}
    if instruction.get("mode") == "instruction-list":
        payload["instructions"] = list(instruction.get("steps") or [])
        # Keep the Plan-level episode goal alongside its ordered steps.  The
        # Web collector already sends this field; dropping it in the CLI path
        # would change the VLA/Watcher prompt when an operator runs an
        # otherwise identical exported card from a terminal.
        task = str(instruction.get("task") or "").strip()
        if task:
            payload["task"] = task
    else:
        main = str(instruction.get("instruction") or instruction.get("task") or "").strip()
        if main:
            payload["task"] = main
        if str(instruction.get("detail") or "").strip():
            payload["detail"] = str(instruction["detail"]).strip()
    payload.update({"source": "xr-task-card-cli", "card_id": card["card_id"],
                    "operator_id": operator_id})
    # 卡片自带的 vlm_api_key 已随平铺透传（「用了谁，导出谁；导入有谁是什么」）；
    # 命令行 --vlm-api-key 显式输入优先于卡内值（会话一次性输入纪律）。
    if vlm_api_key:
        payload["vlm_api_key"] = vlm_api_key
    return payload


def main(argv=None):
    parser = argparse.ArgumentParser(description="XR Cerebellum 平台操作 CLI")
    parser.add_argument("--url", default=DEFAULT_URL, help="平台 URL（默认 5006，可用 CEREBELLUM_URL）")
    parser.add_argument("--insecure", action="store_true", help="HTTPS 自签证书跳过校验")
    parser.add_argument("--yes", action="store_true", help="写操作确认(settings set / run-control；复述同意后必须显式给出)")
    parser.add_argument(
        "--actor",
        default=os.environ.get("XR_CONTROL_ACTOR", ""),
        help="控制面调用方类别（agent/model/llm/brain/autonomous；省略=operator）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="列出卡片")
    get = sub.add_parser("get", help="读取卡片全文"); get.add_argument("card_id")
    exp = sub.add_parser("export", help="导出可复制卡片 JSON"); exp.add_argument("card_id"); exp.add_argument("-o", "--output")
    imp = sub.add_parser("import", help="导入卡片 JSON（FILE 或 -）"); imp.add_argument("file")
    create = sub.add_parser("create", help="新建卡片 JSON（FILE 或 -）"); create.add_argument("file")
    update = sub.add_parser("update", help="编辑卡片（CARD_ID FILE）"); update.add_argument("card_id"); update.add_argument("file")
    run = sub.add_parser("run", help="按卡片发起一轮运行")
    run.add_argument("card_id"); run.add_argument("--operator-id", required=True)
    run.add_argument("--vlm-api-key", default="")
    params = sub.add_parser("params", help="查看 /run 参数注册表（可 --panel 过滤）")
    params.add_argument("--panel", default="", help="只看该面板的参数（如 watcher）")
    check = sub.add_parser("check", help="干跑校验卡片 JSON（FILE 或 -，不落库）")
    check.add_argument("file")

    # ── 平台操作面(G1:WebUI 一切可读面)──
    settings = sub.add_parser("settings", help="平台设置:get 读取 / set 写入(--yes)")
    settings.add_argument("action", choices=["get", "set"], nargs="?", default="get")
    settings.add_argument("key", nargs="?", default="")
    settings.add_argument("value", nargs="?", default="")
    sub.add_parser("state", help="实时状态快照(busy/在飞 task/human_hold…)")
    runs = sub.add_parser("runs", help="任务历史清单(/tasks 重建,最新在前)")
    runs.add_argument("--limit", type=int, default=20)
    runs.add_argument("--card-id", default="", help="只保留该卡片的发车历史")
    logs = sub.add_parser("logs", help="读任务日志(vla/watch,字节游标增量)")
    logs.add_argument("task_id")
    logs.add_argument("--stream", choices=["vla", "watch"], default="watch")
    logs.add_argument("--offset", type=int, default=0)
    logs.add_argument("--tail", type=int, default=200, help="只看尾部 N 行;0=全量(受服务端单次上限截断)")
    logs.add_argument("-f", "--follow", action="store_true", help="增量跟随")
    logs.add_argument("--follow-secs", type=float, default=0, help="跟随时限(0=手动 Ctrl-C)")
    mail = sub.add_parser("mail", help="平台 outbox 邮件往来(增量游标)")
    mail.add_argument("--offset", type=int, default=0)
    mail.add_argument("--tail", type=int, default=200)
    mail.add_argument("-f", "--follow", action="store_true")
    mail.add_argument("--follow-secs", type=float, default=0)
    watch = sub.add_parser("watch", help="盯任务到终局(进度逐变打印;退出码 0 ok / 1 err / 2 超时 / 3 不存在)")
    watch.add_argument("task_id")
    watch.add_argument("--interval", type=float, default=5.0)
    watch.add_argument("--timeout", type=float, default=1200.0)
    memory = sub.add_parser("memory", help="长期记忆文档读取(写入已迁到邮件面,CLI 只读)")
    memory.add_argument("scope", help="记忆 scope 名(字母数字开头,.-_ ≤64)")
    draft = sub.add_parser("plan-draft", help="浏览器任务提交草稿(页面上正填的指令/Plan 队列;写回 3 秒内回显到操作员的 Web 界面)")
    draft.add_argument("action", choices=["get", "set", "append", "clear"], nargs="?", default="get")
    draft.add_argument("values", nargs="*", help="set: key=value 对(mode=single|instruction-list / task= / instruction= / detail= / steps_json='[\"a\"]');append: 追加的一步文本")
    runtime_plan = sub.add_parser("runtime-plan", help="按 task_id 热编辑运行中的 Plan/任务队列（运行中可无缝追加、替换待执行步骤）")
    runtime_plan.add_argument("action", choices=["get", "edit", "update", "switch", "append", "replace_pending", "clear_pending", "replace", "remove"], nargs="?", default="get")
    runtime_plan.add_argument("task_id", nargs="?", default="", help="唯一运行 task_id；写操作必填")
    runtime_plan.add_argument("values", nargs="*", help="未使用 --instruction 时拼接为一条步骤")
    runtime_plan.add_argument("--instruction", default="", help="单条步骤文本")
    runtime_plan.add_argument("--instructions-json", default="", help="replace/replace_pending 的字符串数组 JSON 或 @FILE")
    runtime_plan.add_argument("--step-id", default="", help="目标步骤 id（edit/switch/remove）")
    runtime_plan.add_argument("--expected-revision", type=int, default=None, help="CAS revision；省略则由服务端按当前版本处理")
    runtime_plan.add_argument("--owner", default=os.environ.get("XR_CONTROL_OWNER", "cli"))
    runtime_plan.add_argument("--token", default=os.environ.get("XR_CONTROL_LOCK", ""))
    runtime = sub.add_parser("runtime", help="读取/热更新运行中的 VLA/Watcher 覆盖（按 task_id + revision CAS）")
    runtime.add_argument("action", choices=["get", "edit", "update", "patch"], nargs="?", default="get")
    runtime.add_argument("task_id", nargs="?", default="", help="唯一运行 task_id；写操作必填")
    runtime.add_argument("--patch", default="{}", help="覆盖字段 JSON 或 @FILE（如 {vla_backend,watcher...}）")
    runtime.add_argument("--expected-revision", type=int, default=None)
    runtime.add_argument("--owner", default=os.environ.get("XR_CONTROL_OWNER", "cli"))
    runtime.add_argument("--token", default=os.environ.get("XR_CONTROL_LOCK", ""))
    takeover = sub.add_parser("takeover", help="模型 run 接管切换:toggle/cancel(交权人工遥操,物理后果,--yes)")
    takeover.add_argument("action", choices=["toggle", "cancel"])
    watcher = sub.add_parser("watcher", help="Watcher 判定方案清单")
    watcher.add_argument("action", choices=["schemes"], nargs="?", default="schemes")
    vla = sub.add_parser("vla", help="VLA 后端:backends 清单")
    vla.add_argument("action", choices=["backends"], nargs="?", default="backends")
    page = sub.add_parser("page", help="页面任务提交栏一一对应读口(草稿+系统设置+运动执行方案+Watcher 方案+XR-Harness 配置+System 0 执行层)")
    page.add_argument("section", nargs="?", default="",
                      help="只看该分区:draft/system-settings/motion/watcher/xr-harness/system0")
    xrh = sub.add_parser("xr-harness", help="XR-Harness 配置(基座模型接入+Agent 联动):get/set(--yes)/probe")
    xrh.add_argument("action", choices=["get", "set", "probe"], nargs="?", default="get")
    xrh.add_argument("pairs", nargs="*",
                     help="set: key=value 对;键限于 auto_launch/model_base_url/model_name/model_api_key(Key 空串=清除)")
    s0 = sub.add_parser("system0", help="System 0 执行层:get/set(--yes)/selftest/master-follow(--yes)")
    s0.add_argument("action", choices=["get", "set", "selftest", "master-follow"],
                    nargs="?", default="get")
    s0.add_argument("pairs", nargs="*",
                    help="set: system0=<id> gripper_reverse=true|false;selftest: [id](可省);master-follow: on|off")
    control = sub.add_parser("run-control", help="运行控制 pause|resume|hold(--yes) / stop(安全通道免确认)")
    control.add_argument("action", choices=["pause", "resume", "hold", "stop"])
    cp = sub.add_parser(
        "control", aliases=["control-plane"],
        help="统一控制面：snapshot/schema/lock/call（与 HTTP/MCP 共用契约）",
    )
    cp_sub = cp.add_subparsers(dest="control_action", required=True)
    cp_schema = cp_sub.add_parser("schema", help="读取控制面协议与域清单")
    cp_snapshot = cp_sub.add_parser("snapshot", help="读取跨域配置/运行快照")
    cp_snapshot.add_argument("--domains", default="", help="逗号分隔域(settings,watcher,vla,system0,xr,cards,run,config,policy)")
    cp_snapshot.add_argument("--include-robot", action="store_true", help="额外读取机器人只读状态（可能较慢）")
    cp_lock = cp_sub.add_parser("lock", help="配置锁 acquire|renew|release|get")
    cp_lock.add_argument("action", choices=["acquire", "renew", "release", "get"])
    cp_lock.add_argument("--owner", default=os.environ.get("XR_CONTROL_OWNER", "cli"))
    cp_lock.add_argument("--token", default=os.environ.get("XR_CONTROL_LOCK", ""))
    cp_lock.add_argument("--domains", default="", help="acquire 的逗号分隔域；省略=全部")
    cp_lock.add_argument("--ttl", type=float, default=None, help="租约秒数（5..3600）")
    cp_lock.add_argument("--force", action="store_true", help="release 时强制释放（仅受信任运维使用）")
    cp_call = cp_sub.add_parser("call", help="调用一个域操作：DOMAIN OPERATION [--payload JSON|@FILE]")
    cp_call.add_argument("domain", choices=["settings", "watcher", "vla", "system0", "xr", "cards", "run", "config", "policy"])
    cp_call.add_argument("operation")
    cp_call.add_argument("--payload", default="{}", help="JSON 对象或 @FILE")
    cp_call.add_argument("--owner", default=os.environ.get("XR_CONTROL_OWNER", "cli"))
    cp_call.add_argument("--token", default=os.environ.get("XR_CONTROL_LOCK", ""))
    cp_call.add_argument("--confirm", action="store_true", help="运行写操作确认")
    cp_policy = cp_sub.add_parser("policy", help="持久 Agent 写策略 get/set/lock/unlock")
    cp_policy.add_argument(
        "action", choices=["get", "set", "lock", "unlock"],
        nargs="?", default="get",
    )
    cp_policy.add_argument(
        "--locked", choices=["true", "false"], default="",
        help="set 时指定 agent_mutations_locked（lock/unlock 可直接代替）",
    )
    cp_policy.add_argument("--owner", default=os.environ.get("XR_CONTROL_OWNER", "cli"))

    # See _normalize_global_options: documented global flags remain usable in
    # their intuitive trailing position (e.g. ``control lock acquire --yes``).
    args = parser.parse_args(_normalize_global_options(argv))
    base = args.url
    # Reset per invocation so a test embedding ``main`` (or a long-lived
    # automation process) cannot accidentally reuse a previous lease/actor.
    _set_request_context(
        owner=os.environ.get("XR_CONTROL_OWNER", ""),
        token=os.environ.get("XR_CONTROL_LOCK", ""),
        actor=args.actor,
    )
    if args.command == "list":
        print_json(request(base, "GET", "/cards", insecure=args.insecure)); return 0
    if args.command in {"get", "export", "run"}:
        result = request(base, "GET", f"/cards/{args.card_id}", insecure=args.insecure)
        card = result.get("card")
        if not card:
            raise SystemExit(f"卡片不存在：{args.card_id}")
        if args.command == "get": print_json(card); return 0
        if args.command == "export":
            public = {k: v for k, v in card.items() if k not in {"runtime", "created_at_unix_ms", "updated_at_unix_ms"}}
            output = json.dumps(public, ensure_ascii=False, separators=(",", ":"))
            if args.output: Path(args.output).write_text(output + "\n", encoding="utf-8")
            else: print(output)
            return 0
        print_json(request(base, "POST", "/run", card_run_payload(card, args.operator_id, args.vlm_api_key), insecure=args.insecure)); return 0
    if args.command == "import":
        print_json(request(base, "POST", "/cards/import", load_json(args.file), insecure=args.insecure)); return 0
    if args.command == "create":
        print_json(request(base, "POST", "/cards", load_json(args.file), insecure=args.insecure)); return 0
    if args.command == "update":
        card = load_json(args.file); card["card_id"] = args.card_id
        print_json(request(base, "POST", f"/cards/{args.card_id}", card, insecure=args.insecure)); return 0
    if args.command == "params":
        payload = request(base, "GET", "/params", insecure=args.insecure)
        if not args.panel:
            print_json(payload); return 0
        # 应答形状防御式拆解：panels=[{id,label}]、params=[{...,panel,...}]；
        # 任一缺/异形按空表处理，--panel 过滤落在 params 的 panel 字段上。
        panels = payload.get("panels") if isinstance(payload, dict) else None
        entries = payload.get("params") if isinstance(payload, dict) else None
        panels = panels if isinstance(panels, list) else []
        entries = entries if isinstance(entries, list) else []
        selected = [p for p in entries
                    if isinstance(p, dict) and p.get("panel") == args.panel]
        if not selected:
            print(f"没有匹配面板 {args.panel!r} 的参数；可用面板：", file=sys.stderr)
            print_json(panels)
            return 2
        print_json(selected); return 0
    if args.command == "check":
        result = request(base, "POST", "/cards/validate",
                         load_json(args.file), insecure=args.insecure)
        print_json(result)
        return 0 if result.get("ok") else 1

    # ── 平台操作面分派 ──
    if args.command in {"control", "control-plane"}:
        # Nested control subcommands have their own owner/token flags.  Apply
        # them to the common HTTP context before any request in this branch.
        _set_request_context(
            owner=getattr(args, "owner", None),
            token=getattr(args, "token", None),
            actor=getattr(args, "actor", args.actor),
        )
        if args.control_action == "schema":
            print_json(request(base, "GET", "/control-plane/schema", insecure=args.insecure))
            return 0
        if args.control_action == "snapshot":
            path = "/control-plane"
            query = []
            if args.domains:
                query.append("domains=" + args.domains)
            if args.include_robot:
                query.append("include_robot=1")
            if query:
                path += "?" + "&".join(query)
            print_json(request(base, "GET", path, insecure=args.insecure))
            return 0
        if args.control_action == "lock":
            if args.action == "get":
                print_json(request(base, "GET", "/control-plane/lock", insecure=args.insecure))
                return 0
            require_yes(args, f"control lock {args.action}")
            body = {
                "operation": args.action,
                "owner": args.owner,
                **({"actor": args.actor} if args.actor else {}),
                **({"lock_token": args.token} if args.token else {}),
                **({"domains": args.domains} if args.domains else {}),
                **({"ttl_s": args.ttl} if args.ttl is not None else {}),
                **({"force": True} if args.force else {}),
            }
            print_json(request(base, "POST", "/control-plane/lock", body, insecure=args.insecure))
            return 0
        if args.control_action == "call":
            payload = parse_control_json(args.payload)
            # Read operations are safe; writes need the same explicit --yes gate
            # as the legacy settings/run-control commands.  The server repeats
            # this check for physical run operations via confirm=true.
            read_only = args.operation.strip().lower() in {
                "get", "list", "status", "snapshot", "describe", "validate", "selftest", "probe", "test",
            }
            if not read_only:
                require_yes(args, f"control {args.domain} {args.operation}")
            if args.confirm:
                payload["confirm"] = True
            body = {
                "domain": args.domain,
                "operation": args.operation,
                "payload": payload,
                "owner": args.owner,
                **({"actor": args.actor} if args.actor else {}),
                **({"lock_token": args.token} if args.token else {}),
            }
            print_json(request(base, "POST", "/control-plane", body, insecure=args.insecure))
            return 0
        if args.control_action == "policy":
            if args.action == "get":
                print_json(request(base, "GET", "/control-plane/policy", insecure=args.insecure))
                return 0
            require_yes(args, f"control policy {args.action}")
            body = {
                "operation": args.action,
                "owner": args.owner,
                **({"actor": args.actor} if args.actor else {}),
            }
            if args.action == "set":
                if args.locked == "":
                    raise SystemExit("control policy set 需要 --locked true|false")
                body["agent_mutations_locked"] = args.locked == "true"
            print_json(request(base, "POST", "/control-plane/policy", body, insecure=args.insecure))
            return 0

    if args.command == "settings":
        if args.action == "get":
            print_json(request(base, "GET", "/settings", insecure=args.insecure))
            return 0
        if not args.key or args.value == "":
            raise SystemExit("settings set 需要 <key> <value>")
        require_yes(args, f"settings set {args.key}")
        print_json(request(base, "POST", "/settings", {args.key: parse_typed_value(args.value)}, insecure=args.insecure))
        return 0
    if args.command == "state":
        print_json(request(base, "GET", "/state", insecure=args.insecure))
        return 0
    if args.command == "runs":
        payload = request(base, "GET", "/tasks", insecure=args.insecure)
        items = payload.get("tasks") or []
        if args.card_id:
            items = [t for t in items if t.get("card_id") == args.card_id]
        payload["tasks"] = items[: max(args.limit, 0)]
        print_json(payload)
        return 0
    if args.command == "logs":
        log_path = f"/logs?task_id={args.task_id}&stream={args.stream}"
        if args.follow:
            return follow_stream(base, log_path, args, args.tail, "logs")
        text, payload = read_log_slice(base, log_path, args.insecure, offset=args.offset, tail=args.tail)
        if payload.get("missing"):
            print(f"日志尚不存在:{log_path}", file=sys.stderr)
            return 2
        print(text)
        return 0
    if args.command == "mail":
        if args.follow:
            return follow_stream(base, "/mail", args, args.tail, "mail")
        text, payload = read_log_slice(base, "/mail", args.insecure, offset=args.offset, tail=args.tail)
        if payload.get("missing"):
            print("outbox 尚无邮件", file=sys.stderr)
            return 2
        print(text)
        return 0
    if args.command == "watch":
        return watch_loop(base, args.task_id, args)
    if args.command == "plan-draft":
        if args.action == "get":
            print_json(request(base, "GET", "/plan-draft", insecure=args.insecure))
            return 0
        # 写面:不改运行(run 仍用操作员当次提交),只改页面回显的草稿——
        # 操作员看得见、可再改;--yes 门(用户让"插入/清空"时的指令即确认)。
        require_yes(args, f"plan-draft {args.action}")
        # 先全量本地校验(格式/键名/类型),非法输入不触网、不动草稿。
        updates = {}
        append_text = ""
        if args.action == "append":
            append_text = " ".join(args.values).strip()
            if not append_text:
                raise SystemExit("append 需要一条非空的步骤文本")
        elif args.action == "set":
            if not args.values:
                raise SystemExit("set 需要至少一对 key=value")
            for kv in args.values:
                if "=" not in kv:
                    raise SystemExit(f"只接受 key=value 格式:{kv}")
                key, value = kv.split("=", 1)
                key = key.strip()
                if key == "mode":
                    if value not in ("single", "instruction-list"):
                        raise SystemExit("mode 只接受 single / instruction-list")
                    updates[key] = value
                elif key in ("task", "instruction", "detail"):
                    updates[key] = value
                elif key == "steps_json":
                    parsed = json.loads(value)
                    if not isinstance(parsed, list) or not all(isinstance(s, str) for s in parsed):
                        raise SystemExit("steps_json 必须是字符串数组")
                    updates["steps"] = parsed
                else:
                    raise SystemExit(f"未知草稿字段:{key}(可用 mode/task/instruction/detail/steps_json)")
        current = request(base, "GET", "/plan-draft", insecure=args.insecure).get("draft") or {}
        draft_body = {
            "mode": current.get("mode") if current.get("mode") in ("single", "instruction-list") else "single",
            "task": str(current.get("task") or ""),
            "instruction": str(current.get("instruction") or ""),
            "detail": str(current.get("detail") or ""),
            "steps": [str(s) for s in (current.get("steps") or [])],
        }
        if args.action == "clear":
            draft_body = {"mode": "single", "task": "", "instruction": "", "detail": "", "steps": []}
        elif args.action == "append":
            draft_body["steps"] = draft_body["steps"] + [append_text]
        else:
            draft_body.update(updates)
        print_json(request(base, "POST", "/plan-draft", draft_body, insecure=args.insecure))
        return 0
    if args.command == "runtime-plan":
        _set_request_context(owner=args.owner, token=args.token, actor=args.actor)
        task_id = str(args.task_id or "").strip()
        action = args.action
        path = f"/tasks/{task_id}/plan" if task_id else "/plan"
        if action == "get":
            print_json(request(base, "GET", path, insecure=args.insecure))
            return 0
        if not task_id:
            raise SystemExit("runtime-plan 写操作需要 task_id")
        require_yes(args, f"runtime-plan {action} {task_id}")
        body = {"operation": action, "task_id": task_id, "confirm": True}
        if args.expected_revision is not None:
            body["expected_revision"] = args.expected_revision
        if args.step_id:
            body["step_id"] = args.step_id
        if args.instructions_json:
            raw_steps = str(args.instructions_json).strip()
            try:
                parsed_steps = load_json(raw_steps[1:]) if raw_steps.startswith("@") else json.loads(raw_steps)
            except (OSError, ValueError, TypeError) as exc:
                raise SystemExit(f"--instructions-json 不是合法 JSON（可用 @FILE）: {exc}") from exc
            # --instructions-json normally contains an array, while @FILE may
            # contain a small object with an ``instructions``/``steps`` key.
            if isinstance(parsed_steps, dict):
                parsed_steps = parsed_steps.get("instructions", parsed_steps.get("steps"))
            if not isinstance(parsed_steps, list) or not all(isinstance(s, str) for s in parsed_steps):
                raise SystemExit("--instructions-json 必须是字符串数组或包含 instructions/steps 数组的 JSON 对象")
            body["instructions"] = parsed_steps
        instruction = str(args.instruction or "").strip() or " ".join(args.values).strip()
        if instruction:
            body["instruction"] = instruction
        print_json(request(base, "PATCH", path, body, insecure=args.insecure))
        return 0
    if args.command == "runtime":
        _set_request_context(owner=args.owner, token=args.token, actor=args.actor)
        task_id = str(args.task_id or "").strip()
        path = f"/tasks/{task_id}/runtime" if task_id else "/runtime"
        if args.action == "get":
            print_json(request(base, "GET", path, insecure=args.insecure))
            return 0
        if not task_id:
            raise SystemExit("runtime 写操作需要 task_id")
        require_yes(args, f"runtime {args.action} {task_id}")
        patch = parse_control_json(args.patch)
        body = {"task_id": task_id, "patch": patch, "confirm": True}
        if args.expected_revision is not None:
            body["expected_revision"] = args.expected_revision
        print_json(request(base, "PATCH", path, body, insecure=args.insecure))
        return 0
    if args.command == "memory":
        print_json(request(base, "GET", f"/memory/long?scope={args.scope}", insecure=args.insecure))
        return 0
    if args.command == "takeover":
        # 接管=运动环原地悬停、机械臂交给遥操;cancel=撤销接管模型无缝接拍。
        # 只在活动模型 run 上有意义,非模型场景服务端 409。
        require_yes(args, f"takeover {args.action}")
        body = {"action": "cancel"} if args.action == "cancel" else {}
        print_json(request(base, "POST", "/takeover", body, insecure=args.insecure))
        return 0
    if args.command == "watcher":
        # 判据恒为 Link 内置（预设层 2026-09 取消）：只列判定方案。
        print_json(request(base, "GET", "/watcher-schemes", insecure=args.insecure))
        return 0
    if args.command == "vla":
        # GET 面没有独立 /vla/backends:注册表摘要(读)随 /config 下发;POST
        # /vla/backends 是 WebUI 保存入口(upsert,CLI 不开放写——agent 用 params
        # 的 vla_backend 白名单引用即可)。
        config = request(base, "GET", "/config", insecure=args.insecure)
        print_json({"vla_default": config.get("vla_default"),
                    "vla_options": config.get("vla_options")})
        return 0
    if args.command == "run-control":
        # stop 永远是安全通道(急停律:不经门禁);其余写控制必须复述确认。
        if args.action != "stop":
            require_yes(args, f"run-control {args.action}")
        print_json(request(base, "POST", f"/{args.action}", {}, insecure=args.insecure))
        return 0
    if args.command == "page":
        payload = page_payload(base, args.insecure)
        if not args.section:
            print_json(payload)
            return 0
        for section in payload["sections"]:
            if section["id"] == args.section:
                print_json(section)
                return 0
        ids = [s.get("id") for s in payload["sections"]]
        print(f"没有分区 {args.section!r};可用分区:{', '.join(ids)}",
              file=sys.stderr)
        return 2
    if args.command == "xr-harness":
        if args.action == "get":
            print_json(request(base, "GET", "/xr-harness", insecure=args.insecure))
            return 0
        if args.action == "probe":
            # 启用前置联通性自检(真实打一次 GET {base}/models;只读,免 --yes)。
            print_json(request(base, "POST", "/xr-harness/probe", {}, insecure=args.insecure))
            return 0
        if not args.pairs:
            raise SystemExit("xr-harness set 需要至少一对 key=value"
                             "(auto_launch=true/model_base_url=…/model_name=…/model_api_key=…)")
        updates = {}
        for kv in args.pairs:
            if "=" not in kv:
                raise SystemExit(f"只接受 key=value 格式:{kv}")
            key, value = kv.split("=", 1)
            key = key.strip()
            if key == "auto_launch":
                parsed = parse_typed_value(value)
                if not isinstance(parsed, bool):
                    raise SystemExit("auto_launch 只接受 true/false")
                updates[key] = parsed
            elif key in ("model_base_url", "model_name", "model_api_key"):
                updates[key] = value  # Key 空串=清除(服务端语义),照传
            else:
                raise SystemExit(f"未知键:{key}(可用 auto_launch/model_base_url/"
                                 "model_name/model_api_key)")
        require_yes(args, "xr-harness set")
        print_json(request(base, "POST", "/xr-harness", updates, insecure=args.insecure))
        return 0
    if args.command == "system0":
        if args.action == "get":
            print_json(request(base, "GET", "/system0", insecure=args.insecure))
            return 0
        if args.action == "selftest":
            # 只发 QUERY/只读 RPC,任意时刻安全,免 --yes。
            body = {"system0": args.pairs[0]} if args.pairs else {}
            print_json(request(base, "POST", "/system0/selftest", body, insecure=args.insecure))
            return 0
        if args.action == "master-follow":
            if len(args.pairs) != 1 or args.pairs[0] not in ("on", "off"):
                raise SystemExit("master-follow 只接受 on|off")
            require_yes(args, "system0 master-follow")
            print_json(request(base, "POST", "/master_follow",
                               {"enabled": args.pairs[0] == "on"}, insecure=args.insecure))
            return 0
        # set:system0=<id> / gripper_reverse=true|false(键保持=省略即可)
        updates = {}
        for kv in args.pairs:
            if "=" not in kv:
                raise SystemExit(f"只接受 key=value 格式:{kv}")
            key, value = kv.split("=", 1)
            key = key.strip()
            if key == "system0":
                updates[key] = value.strip()
            elif key == "gripper_reverse":
                parsed = parse_typed_value(value)
                if not isinstance(parsed, bool):
                    raise SystemExit("gripper_reverse 只接受 true/false")
                updates[key] = parsed
            else:
                raise SystemExit(f"未知键:{key}(可用 system0/gripper_reverse)")
        if not updates:
            raise SystemExit("system0 set 需要 system0=<id> 或 gripper_reverse=true|false")
        require_yes(args, "system0 set")
        if "system0" not in updates:
            # 只改夹爪开关不带选择:沿用服务端当前选中(服务端 400 unknown 时要求重发)
            updates["system0"] = request(base, "GET", "/system0",
                                         insecure=args.insecure).get("selected")
        print_json(request(base, "POST", "/system0", updates, insecure=args.insecure))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
