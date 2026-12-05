#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""任务卡片域——数采业务流的「任务定义」载体（存储 / 校验 / 导入去重 / LLM 标题）。

业务位置：技术员在专业模式配好一次任务 → 生成卡片（全局唯一 card_id，含指令、
注册表驱动的参数分组、可选 VLA 后端定义）→
卡片文本经飞书发给数采员 → 粘贴导入（POST /cards/import）或直接选服务端已有卡
（GET /cards）→ 执行模式按指南反复跑轮次；每轮录制包靠 card_id + operator_id
与卡片精确对应（溯源字段走 /run → run.json/manifest，另一批次挂载）。

职责边界：
- 本模块只做「卡片是数据」的一切：路径/原子落盘（json_store）、整卡校验
  （sanitize_card：结构 + VLA 后端定义形状过 vla_registry）、导入去重
  （同 ID 同内容幂等 / 不同内容覆盖——技术员为权威）、导出文本（剥离服务端
  runtime 段）、LLM 标题生成链。
- 端点 HTTP 形状留在 server（本模块不 import server，严禁循环依赖）；
  VLA 后端的**安装副作用**（写 vla_backends 注册表）由 server 端点调用对应
  域模块完成——卡片域只持有数据与校验。导入端点
  同时把 groups 中显式携带的 settings=True 参数写入目标机默认账本，确保
  「导出 → 导入」能直接复现平台配置；未携带的键保持目标机原值，不从本机快照补全。
- 密钥纪律（与 settings_store 不同源——卡片是显式交付通道）：注册表
  secret=True 的密钥键（vlm_api_key/llm_api_key）允许进卡片文本与服务端
  副本（「用了谁，导出谁」——只有所选的 VLM 方案组才带，人工方案组不导；
  导出入口有明文外发风险提示）。密钥**仍不落平台默认**：/settings
  持久化侧维持 secret=True 永不入库；不带密钥的导入走部署 env
  （VLM_WATCHER_API_KEY / CEREBELLUM_VLM_API_KEY）兜底。

时间戳：created_at/updated_at（unix 毫秒）由服务端维护——导入文本里的时间戳
只作信息，落库一律重打（同 ID 覆盖保留原 created_at：还是同一张卡）。

内容身份（导入去重的「同内容」）：除 runtime 与时间戳外的全部字段——技术员
改一个字就是新内容，覆盖落库并刷新 updated_at。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import uuid

from data_sources.data_root import data_path  # noqa: E402  数据根统一解析（缺省不再钉 /data）
import data_sources.json_store as json_store  # noqa: E402  原子写 tmp+os.replace / dict-or-None 尽力读
import plan as instruction_plan  # noqa: E402  指令清单校验（≤20 条 ≤200 字）
from watcher_registry import (  # noqa: E402  首帧档位词表/归一（与 /run 同源）
    INITIAL_FRAME_DEFAULT,
    INITIAL_FRAME_LABELS,
    normalize_initial_frame,
)
import data_sources.vla_registry as vla_registry  # noqa: E402  VLA 后端条目形状校验（安装副作用留 server）

# 卡片落盘根：部署数据卷（settings/录制包同卷，容器重建存活）；env 可重定向
# （测试用 tmp 目录隔离）。
CARDS_ROOT = os.environ.get(
    "CEREBELLUM_CARDS_PATH", data_path("task_cards")
)
CARDS_LOCK = threading.RLock()
SEARCH_DB_NAME = ".cards-search.sqlite3"

CARD_KIND = "xr-cerebellum-task-card"
CARD_SCHEMA_VERSION = 1
# 全局唯一卡片 ID：tc- + 16 位 hex（uuid4 截断，碰撞概率 2^-64 量级——配合
# 同机存储唯一性检查已足；前缀 tc- 让 ID 在日志/文件名里自解释）。
CARD_ID_RE = re.compile(r"^tc-[0-9a-f]{16}$")
# 兼容字段：用途四档（schema_version=1 的词表放行式扩展——老平台收到新值拒收，属预期行为：
# 新卡片里有 demo/debug 时复制到老平台导入会报清楚的原因，不会静默错配）：
# collection=纯数采（采可复现过程数据）；evaluation=测评（评模型/平台能力）；
# demo=演示体验（给人演示平台功能与流程，任务本身只是示例）；
# debug=调试排障（验证某功能/复现某问题，数据价值次要）。
CARD_PURPOSES = ("collection", "evaluation", "demo", "debug")
CARD_PURPOSE_LABELS = {
    "collection": "纯数采",
    "evaluation": "测评",
    "demo": "演示",
    "debug": "调试",
}
# 兼容字段：历史版本把用途和类型拆成两个枚举。新的卡片作者不再填写这两项，
# 统一使用 tags 描述用途、能力、场景和适用限制；枚举只为旧数据/API 保留。
CARD_TYPES = ("experience", "skill", "workflow", "preset")
CARD_TYPE_LABELS = {
    "experience": "经验",
    "skill": "技能",
    "workflow": "编排",
    "preset": "预设",
}

TITLE_MAX = 120
# Human-authored/imported cards retain the schema's historical 120-character
# allowance.  AI-generated titles are list labels, so keep them intentionally
# shorter even if a model ignores the prompt's “≤40” instruction.
GENERATED_TITLE_MAX = 40
SUMMARY_MAX = 600
NOTES_MAX = 2000
TAGS_MAX_COUNT = 24
TAG_MAX_LEN = 48
# 单指令字段与 /run 同限（plan.PLAN_MAX_STEP_LEN=200）；detail 是任务级补充说明。
_STEP_MAX = 200
DETAIL_MAX = 500
# 操作人员 ID 白名单（创建者 created_by 与 /run 的 operator_id 同一规则——
# run_request 经本常量复用，改动两边一起变）。
OPERATOR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# Secret fields may arrive from an older client that does not yet filter the
# assistant request. They can influence a "configured" hint, never the prompt
# contents sent to the base model.
_SENSITIVE_PARAM_KEYS = frozenset({
    "llm_api_key", "vlm_api_key", "monitor_vlm_api_key", "api_key", "token", "password",
})
# Search must be useful across the whole declarative card, but credentials and
# server-only runtime diagnostics must never become searchable/indexed text.
_SEARCH_IGNORED_KEYS = _SENSITIVE_PARAM_KEYS | frozenset({
    "runtime", "authorization", "secret", "headers",
})


def normalize_tags(raw):
    """Return a bounded, deterministic tag list.

    Card payloads may use a list or a comma/newline separated string so CLI,
    MCP and older WebUI clients can all author cards.  Tags are human-facing
    search labels, not executable fields: control characters and empty values
    are rejected, leading ``#`` is removed, and duplicates are folded with
    case-insensitive comparison while preserving the first spelling.
    """
    if raw in (None, ""):
        return []
    values = raw if isinstance(raw, list) else re.split(r"[,，\n;；]+", str(raw))
    if not isinstance(values, list):
        raise ValueError("tags 必须是字符串数组或逗号分隔字符串")
    if len(values) > TAGS_MAX_COUNT:
        raise ValueError(f"tags 最多 {TAGS_MAX_COUNT} 个")
    out, seen = [], set()
    for value in values:
        if not isinstance(value, str):
            raise ValueError("tags 每一项必须是字符串")
        tag = re.sub(r"\s+", " ", value.strip()).lstrip("#").strip()
        if not tag:
            continue
        if len(tag) > TAG_MAX_LEN:
            raise ValueError(f"tag 过长（≤{TAG_MAX_LEN} 字）")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in tag):
            raise ValueError("tag 不能包含控制字符")
        key = tag.casefold()
        if key not in seen:
            seen.add(key)
            out.append(tag)
    return out


def now_ms():
    return int(time.time() * 1000)


def mint_card_id():
    return "tc-" + uuid.uuid4().hex[:16]


def _card_path(card_id):
    if not CARD_ID_RE.match(card_id or ""):
        raise ValueError(f"card_id 不合法：{card_id!r}（需 ^tc-[0-9a-f]{{16}}$）")
    return os.path.join(CARDS_ROOT, f"{card_id}.json")


def _valid_operator(operator):
    return bool(OPERATOR_RE.match(operator or ""))


# ─── 整卡校验 ────────────────────────────────────────────────────────────────
def sanitize_card(raw, *, allow_missing_id=False):
    """校验并规范化一张任务卡片（导入/新建共用；非法 raise ValueError 中文）。

    返回规范化 dict：缺省字段填充（summary/notes→""）、时间戳剥离（落库由
    save_card 重打）、runtime 剥离（服务端安装段，只由本模块写入）。
    allow_missing_id：粘贴文本导入时 card_id/kind/schema_version 必须自带（它们是
    跨机器识别卡片格式与身份的信封）；新建（POST /cards）允许三者缺省，由服务端
    自动补齐/铸造。
    """
    if not isinstance(raw, dict):
        raise ValueError("任务卡片必须是 JSON 对象")
    # 新建接口接收的是 TaskCardDraft：身份信封由服务端铸造，前端无需重复填写。
    # 导入接口仍传 allow_missing_id=False，因此对 kind/schema_version 严格校验，
    # 可以在跨机器粘贴时尽早拒绝错误格式。
    kind = raw.get("kind")
    if allow_missing_id and kind in (None, ""):
        kind = CARD_KIND
    if kind != CARD_KIND:
        raise ValueError(f"kind 必须为 {CARD_KIND}（收到 {raw.get('kind')!r}）")
    version = raw.get("schema_version")
    if allow_missing_id and version in (None, ""):
        version = CARD_SCHEMA_VERSION
    if version != CARD_SCHEMA_VERSION:
        raise ValueError(
            f"schema_version 需为 {CARD_SCHEMA_VERSION}（收到 {version!r}）；"
            "更高版本卡片来自未来平台，请先升级小脑")
    card_id = str(raw.get("card_id") or "").strip()
    if not card_id:
        if not allow_missing_id:
            raise ValueError("card_id 缺失：粘贴导入的卡片文本必须自带全局唯一 ID")
        card_id = mint_card_id()
    if not CARD_ID_RE.match(card_id):
        raise ValueError(f"card_id 不合法：{card_id!r}（需 ^tc-[0-9a-f]{{16}}$）")

    title = str(raw.get("title") or "").strip()
    if not title:
        raise ValueError("title 不能为空（卡片在列表/飞书里靠它区分）")
    if len(title) > TITLE_MAX:
        raise ValueError(f"title 过长（≤{TITLE_MAX} 字）")
    summary = str(raw.get("summary") or "").strip()
    if len(summary) > SUMMARY_MAX:
        raise ValueError(f"summary 过长（≤{SUMMARY_MAX} 字）")
    # purpose/card_type are retained as compatibility metadata for old cards,
    # but the authoring model is now tag-first.  Missing values receive stable
    # defaults so older clients can still import the card.
    purpose = str(raw.get("purpose") or "collection").strip().lower()
    if purpose not in CARD_PURPOSES:
        raise ValueError(
            "purpose 需为 collection（纯数采）/ evaluation（测评）/ demo（演示）"
            "/ debug（调试），收到 " + repr(raw.get("purpose")))
    card_type = str(raw.get("card_type") or raw.get("type") or "experience").strip().lower()
    if card_type not in CARD_TYPES:
        raise ValueError(
            "card_type 需为 experience（经验）/ skill（技能）/ workflow（编排）/ preset（预设），"
            + "收到 " + repr(raw.get("card_type", raw.get("type"))))
    tags = normalize_tags(raw.get("tags", raw.get("tag")))
    created_by = str(raw.get("created_by") or "").strip()
    if created_by and not _valid_operator(created_by):
        raise ValueError(
            f"created_by 不合法：{created_by!r}（字母数字开头 + . _ -，≤64 字）")

    card = {
        "kind": CARD_KIND,
        "schema_version": CARD_SCHEMA_VERSION,
        "card_id": card_id,
        "title": title,
        "summary": summary,
        "purpose": purpose,
        "card_type": card_type,
        "tags": tags,
    }
    if created_by:
        card["created_by"] = created_by
    card["instruction"] = _sanitize_instruction(raw.get("instruction"))
    groups = _sanitize_groups(raw.get("groups"))
    if groups:
        card["groups"] = groups
    vla_def = raw.get("vla_backend_def")
    # The WebUI writes the complete definition at the top level for the
    # dependency installer and mirrors it into the motion group as an audit
    # snapshot.  Accept the latter as a compatibility fallback so a card
    # authored/trimmed by another client can still be used on its own.
    if vla_def in (None, ""):
        for group in raw.get("groups") or []:
            if not isinstance(group, dict):
                continue
            panel = str(group.get("panel") or group.get("title") or "").strip().lower()
            if panel not in {"motion", "运动执行方案"}:
                continue
            params = group.get("params")
            if isinstance(params, dict) and isinstance(params.get("vla_backend_config"), dict):
                vla_def = params["vla_backend_config"]
                break
    if vla_def not in (None, ""):
        if not isinstance(vla_def, dict):
            raise ValueError("vla_backend_def 必须是 JSON 对象")
        # 形状过 vla_registry 的安装校验（不落安装副作用——那是导入端点的事）；
        # 卡片存原文，安装时再 sanitize 一遍取规范形态。
        vla_registry.sanitize_vla_backend_entry(dict(vla_def), existing=None)
        card["vla_backend_def"] = dict(vla_def)
    notes = str(raw.get("collector_notes") or raw.get("notes") or "").strip()
    if len(notes) > NOTES_MAX:
        raise ValueError(f"collector_notes 过长（≤{NOTES_MAX} 字）")
    if notes:
        card["collector_notes"] = notes
    return card


def _sanitize_instruction(raw):
    """指令块：与 /run 的 single（instruction/task/detail）与 instruction-list
    （instructions[]）两形态同构；清单复用 plan.validate_instructions 的全部规则。"""
    if not isinstance(raw, dict):
        raise ValueError("instruction 必须是 JSON 对象")
    mode = str(raw.get("mode") or "").strip()
    if mode == "single":
        instruction = str(raw.get("instruction") or "").strip()
        task = str(raw.get("task") or "").strip()
        detail = str(raw.get("detail") or "").strip()
        if not instruction and not task:
            raise ValueError("single 形态需给 instruction 或 task（至少其一非空）")
        for name, value in (("instruction", instruction), ("task", task)):
            if len(value) > _STEP_MAX:
                raise ValueError(f"instruction.{name} 过长（≤{_STEP_MAX} 字）")
        if len(detail) > DETAIL_MAX:
            raise ValueError(f"instruction.detail 过长（≤{DETAIL_MAX} 字）")
        out = {"mode": "single", "instruction": instruction, "task": task,
               "detail": detail}
        # 空串键不落盘，卡片文本保持精简。
        return {k: v for k, v in out.items() if v}
    if mode == "instruction-list":
        try:
            steps = instruction_plan.validate_instructions(raw.get("steps"))
        except ValueError as exc:
            raise ValueError(f"instruction.steps：{exc}")
        # Plan cards may carry a stable episode-level goal alongside the
        # ordered L1 steps.  Keep it in the portable instruction block so the
        # collector and the VLA prompt retain the same context as RunForm's
        # instruction-list request (older cards simply omit it).
        task = str(raw.get("task") or "").strip()
        if len(task) > _STEP_MAX:
            raise ValueError(f"instruction.task 过长（≤{_STEP_MAX} 字）")
        out = {"mode": "instruction-list", "steps": steps}
        if task:
            out["task"] = task
        return out
    raise ValueError(
        "instruction.mode 需为 single 或 instruction-list（收到 "
        + repr(raw.get("mode")) + "）")


def _sanitize_groups(raw):
    """参数分组（导出配置同构）：list[{panel,title,params}]。键域校验用
    param_registry（export=True 的注册键，secret=True 的密钥键例外放行——
    见上方纪律注释）——卡片由注册表驱动生成，未知键 = 生成端 bug 或手改，
    直接拒（/run 对未知键静默忽略，这里不放过它会变成「导入成功但参数没
    生效」的哑弹）。system0 组例外：System 0 执行层是独立端点域（/system0
    自带校验），键集不进 param_registry，卡片只透传；导入端点会将其交给
    server._install_card_dependencies，按 /system0 同一校验/落盘。"""
    import asr_bridge
    import param_registry

    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        raise ValueError("groups 必须是数组（{panel,title,params}[]）")
    seen_panels = set()
    groups = []
    # Older cards emitted dedicated Watcher-VLM / ASR / platform-LLM groups.
    # They are folded below into the six-section taxonomy (or discarded when a
    # value is only a platform default), so re-exporting an imported card also
    # removes the historical duplication.
    watcher_vlm_params = None
    asr_params = None

    def sanitize_asr_values(params, panel):
        """Validate ASR values before either canonical or legacy-group merge."""
        raw_asr = {
            key: value
            for key, value in params.items()
            if key in asr_bridge.ASR_CONFIG_KEYS and value is not None
        }
        if raw_asr:
            try:
                normalized_asr = asr_bridge.normalize_asr_config(raw_asr)
            except asr_bridge.AsrConfigError as exc:
                raise ValueError(
                    f"groups[{panel}] ASR 配置无效：{exc}"
                ) from exc
            for key in raw_asr:
                params[key] = normalized_asr[key]
        for key in ("asr_enabled", "asr_recognize", "asr_streaming"):
            if (key in params and params[key] is not None
                    and not isinstance(params[key], bool)):
                raise ValueError(f"groups[{panel}] {key} 必须是布尔值")
        raw_asr_url = params.get("asr_url")
        if raw_asr_url is not None and not isinstance(raw_asr_url, str):
            raise ValueError(f"groups[{panel}] asr_url 必须是字符串")
        if isinstance(raw_asr_url, str) and raw_asr_url.strip():
            normalized_url = asr_bridge.normalize_instance_url(raw_asr_url)
            if not normalized_url:
                raise ValueError(
                    f"groups[{panel}] asr_url 不是合法实例地址"
                )
            params["asr_url"] = normalized_url
        return params

    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("groups 的每一项必须是 JSON 对象")
        panel = str(item.get("panel") or item.get("title") or "").strip()
        if not panel:
            raise ValueError("groups 的每一项需给 panel（或 title）")
        # The instruction group is a card taxonomy group, not a /run settings
        # panel.  Accept both the old label and the new six-section label, but
        # store one canonical spelling so exports do not drift between clients.
        panel_key = "".join(ch for ch in panel.lower() if ch.isalnum())
        if panel_key in {"指令与plan", "指令队列文本", "instruction", "instructions"}:
            panel = "指令（队列）文本"
            instruction_group = True
            system0_group = False
        elif panel_key in {"系统设置", "system", "settings"}:
            panel = "系统设置"
            instruction_group = False
            system0_group = False
        elif panel_key in {"system0", "system0执行层"}:
            panel = "System0执行层"
            instruction_group = False
            system0_group = True
        elif panel_key in {"asr语音输入", "asr", "语音输入"}:
            values = item.get("params")
            if values in (None, ""):
                values = {}
            if not isinstance(values, dict):
                raise ValueError(f"groups[{panel}].params 必须是 JSON 对象")
            bad = sorted(
                key for key in values if not isinstance(key, str)
                or key not in param_registry.PARAM_REGISTRY
                or not param_registry.PARAM_REGISTRY[key].export
            )
            if bad:
                raise ValueError(
                    f"groups[{panel}] 含不可入卡片的参数：" + "、".join(bad)
                )
            asr_params = sanitize_asr_values(dict(values), panel)
            continue
        elif panel_key in {"watchervlm接入k3", "watchervlm", "watchervlm接入"}:
            watcher_vlm_params = dict(item.get("params") or {})
            continue
        elif panel_key in {"平台基座模型", "platformllm", "llm"}:
            # The platform LLM is a host default used for card copy/AI assist,
            # never a portable task setting.  Do not load it into cards.
            continue
        else:
            instruction_group = False
            system0_group = False
        if panel in seen_panels:
            raise ValueError(f"面板重复：{panel}")
        seen_panels.add(panel)
        params = item.get("params")
        if params in (None, ""):
            params = {}
        if not isinstance(params, dict):
            raise ValueError(f"groups[{panel}].params 必须是 JSON 对象")
        if instruction_group:
            allowed = {"mode", "instruction", "task", "detail", "steps", "plan_queue"}
            bad = sorted(key for key in params if key not in allowed)
            if bad:
                raise ValueError(
                    f"groups[{panel}] 含不可入卡片的参数：" + "、".join(bad)
                    + "；指令组只允许 mode/instruction/task/detail/steps")
            # ``plan_queue`` was the pre-v6 WebUI spelling.  Normalize it to
            # the same ordered ``steps`` field used by instruction-list cards.
            if "steps" not in params and "plan_queue" in params:
                params["steps"] = params.pop("plan_queue")
            if "steps" in params:
                try:
                    params["steps"] = instruction_plan.validate_instructions(params["steps"])
                except ValueError as exc:
                    raise ValueError(f"groups[{panel}].steps：{exc}")
            # `instruction` is already the canonical card-level block.  Older
            # WebUI exports mirrored it into a first group, which made every
            # Plan/single instruction appear twice and invited the two copies
            # to drift.  Validate legacy input for a useful error, then drop
            # the projection so every newly stored/exported card has one copy.
            continue
        elif not system0_group:
            # 双重拒绝：未注册键（生成端 bug/手改）与 export=False 键（逐任务
            # 数据 instruction 块/任务标识/旧 Hz 别名——进了 groups 会被执行模式
            # 拍平进 /run，task_id 会破坏「每轮铸造新采集包」的数采纪律）。
            # 例外：注册表 secret=True 的密钥键（vlm_api_key/llm_api_key）允许
            # 入卡——卡片是技术员显式交付通道（「用了谁，导出谁」：只有所选的
            # VLM 方案组才带它），导出入口有明文外发风险提示；密钥依旧不进
            # 平台默认（secret=True 永不持久化到 /settings）。
            # run_mode 字段下线后(档位由 execution_scheme 派生),存量卡库里的
            # 旧键一律静默剥除而不是拒绝——否则历史卡片全成不可导入品。
            params = {k: v for k, v in params.items() if k != "run_mode"}
            bad = sorted(
                key for key in params if not isinstance(key, str)
                or key not in param_registry.PARAM_REGISTRY
                or not (param_registry.PARAM_REGISTRY[key].export
                        or param_registry.PARAM_REGISTRY[key].secret))
            if bad:
                raise ValueError(
                    f"groups[{panel}] 含不可入卡片的参数：" + "、".join(bad)
                    + "；参数必须先在 param_registry 注册且 export=True"
                    + "（secret=True 的密钥键除外，那是显式交付通道；"
                    + "防漏导出/漏默认的统一纪律）")
            # ASR 在选卡时直接写浏览器偏好，不经过 /run 二次校验，因此入库
            # 就按实例 SDK 的枚举/数值带清洗。null 保留旧卡“未设置”语义。
            params = sanitize_asr_values(params, panel)
        groups.append({"panel": panel, "params": dict(params)})

    # Merge legacy one-off groups into their canonical parent.  Watcher VLM
    # endpoint data lives once at the top level of the Watcher group; its
    # nested legacy envelope is cleaned as well.
    watcher = next((g for g in groups if g["panel"] == "Watcher 方案"), None)
    if watcher is not None:
        wp = watcher["params"]
        nested = wp.get("watcher_params")
        if isinstance(nested, dict):
            nested = dict(nested)
            for key in ("vlm_base_url", "vlm_model", "vlm_api_key"):
                nested.pop(key, None)
            if nested:
                wp["watcher_params"] = nested
            else:
                wp.pop("watcher_params", None)
        if watcher_vlm_params:
            for key in ("vlm_base_url", "vlm_model", "vlm_api_key"):
                if key in watcher_vlm_params and key not in wp:
                    wp[key] = watcher_vlm_params[key]
    elif watcher_vlm_params:
        # Compatibility for a hand-authored/old card that contains only the
        # dedicated VLM group; retain it rather than silently deleting the
        # explicit secret.  New WebUI cards always have a parent Watcher group.
        groups.append({"panel": "watcher_vlm", "params": watcher_vlm_params})

    # ASR is a system setting, not a standalone card section.
    if asr_params:
        system = next((g for g in groups if g["panel"] == "系统设置"), None)
        if system is None:
            system = {"panel": "系统设置", "params": {}}
            groups.insert(1 if groups else 0, system)
        system["params"].update(asr_params)

    # Old WebUI builds put operation-console settings inside the motion group.
    # Move them under 系统设置 when sanitizing so a pasted old card is exported
    # with the same hierarchy as a newly generated card.
    system_keys = {
        "takeover_parallel_reason", "takeover_reason_required",
        "takeover_judge_equivalent", "takeover_judge_equivalent_state",
        "error_reason_required", "complete_reason_required",
        "correction_reason_required", "judge_dialog_toast",
        "judge_voice_auto_begin", "judge_voice_auto_send",
        "takeover_dialog_toast", "takeover_voice_auto_begin",
        "takeover_voice_auto_send", "takeover_reason_toast",
        "takeover_reason_auto_send",
    }
    motion = next((g for g in groups if g["panel"] == "运动执行方案"), None)
    if motion is not None:
        moved = {key: motion["params"].pop(key)
                 for key in list(motion["params"]) if key in system_keys}
        if moved:
            system = next((g for g in groups if g["panel"] == "系统设置"), None)
            if system is None:
                system = {"panel": "系统设置", "params": {}}
                groups.insert(1 if groups else 0, system)
            # Explicit modern system-group values win over a legacy duplicate.
            for key, value in moved.items():
                system["params"].setdefault(key, value)
    return groups


# ─── 内容身份与存储 ──────────────────────────────────────────────────────────
_CONTENT_IGNORE = ("runtime", "created_at_unix_ms", "updated_at_unix_ms")


def card_identity(card):
    """内容身份 = 除 runtime/时间戳外的全部字段（导入去重的比较基准）。"""
    return json.dumps(
        {k: v for k, v in card.items() if k not in _CONTENT_IGNORE},
        ensure_ascii=False, sort_keys=True)


def load_card(card_id):
    return json_store.read_dict(_card_path(card_id))


def _search_index_path():
    return os.path.join(CARDS_ROOT, SEARCH_DB_NAME)


def _search_index_connect():
    """Open the local SQLite discovery index (JSON remains source of truth).

    The index is deliberately best-effort: a read-only or older deployment can
    still serve cards by scanning JSON, while normal writes keep the index hot
    for large libraries and MCP/CLI global search.
    """
    os.makedirs(CARDS_ROOT, exist_ok=True)
    conn = sqlite3.connect(_search_index_path(), timeout=2)
    conn.execute("CREATE TABLE IF NOT EXISTS card_search (card_id TEXT PRIMARY KEY, document TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS card_search_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.commit()
    return conn


def _search_index_document(card):
    return _searchable_card_text(card)


def _search_index_upsert(card):
    conn = None
    try:
        conn = _search_index_connect()
        conn.execute(
            "INSERT INTO card_search(card_id, document) VALUES (?, ?) "
            "ON CONFLICT(card_id) DO UPDATE SET document=excluded.document",
            (str(card.get("card_id") or ""), _search_index_document(card)),
        )
        conn.execute(
            "INSERT INTO card_search_meta(key, value) VALUES ('initialized', '1') "
            "ON CONFLICT(key) DO UPDATE SET value='1'"
        )
        conn.commit()
    except (OSError, sqlite3.Error, ValueError):
        # Search must never make a card write fail; list_cards has a JSON
        # fallback when the optional index cannot be opened.
        return
    finally:
        if conn is not None:
            conn.close()


def _search_index_remove(card_id):
    conn = None
    try:
        conn = _search_index_connect()
        conn.execute("DELETE FROM card_search WHERE card_id = ?", (card_id,))
        conn.commit()
    except (OSError, sqlite3.Error):
        return
    finally:
        if conn is not None:
            conn.close()


def _search_index_bootstrap():
    """Build the index once for cards created by pre-index deployments."""
    conn = None
    try:
        conn = _search_index_connect()
        initialized = conn.execute(
            "SELECT value FROM card_search_meta WHERE key='initialized'"
        ).fetchone()
        if initialized and initialized[0] == "1":
            return True
        rows = []
        for name in os.listdir(CARDS_ROOT):
            if not name.endswith(".json"):
                continue
            card = json_store.read_dict(os.path.join(CARDS_ROOT, name))
            if isinstance(card, dict) and card.get("card_id"):
                rows.append((str(card["card_id"]), _search_index_document(card)))
        conn.executemany(
            "INSERT OR REPLACE INTO card_search(card_id, document) VALUES (?, ?)", rows
        )
        conn.execute(
            "INSERT INTO card_search_meta(key, value) VALUES ('initialized', '1') "
            "ON CONFLICT(key) DO UPDATE SET value='1'"
        )
        conn.commit()
        return True
    except (OSError, sqlite3.Error, ValueError):
        return False
    finally:
        if conn is not None:
            conn.close()


def _search_index_ids(query):
    if not _search_index_bootstrap():
        return None
    terms = [part for part in re.split(r"\s+", str(query or "").strip().casefold()) if part]
    if not terms:
        return None
    conn = None
    try:
        conn = _search_index_connect()
        rows = conn.execute("SELECT card_id, document FROM card_search").fetchall()
        return {
            card_id for card_id, document in rows
            if all(term in document for term in terms)
        }
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()


def save_card(card, *, runtime=None):
    """落库（原子写 + 模块锁）：时间戳服务端重打；同 ID 覆盖保留 created_at；
    runtime 段只经本参数写入（导入文本带来的 runtime 已被 sanitize 剥离）。"""
    path = _card_path(card["card_id"])
    with CARDS_LOCK:
        os.makedirs(CARDS_ROOT, exist_ok=True)
        existing = json_store.read_dict(path) or {}
        out = dict(card)
        if existing.get("created_at_unix_ms"):
            out["created_at_unix_ms"] = existing["created_at_unix_ms"]
        else:
            out["created_at_unix_ms"] = now_ms()
        out["updated_at_unix_ms"] = now_ms()
        if runtime:
            out["runtime"] = runtime
        json_store.write_json(path, out, fsync=True)
        _search_index_upsert(out)
        return out


def import_card(raw, *, allow_missing_id=False):
    """粘贴导入/新建共用入口：校验 → 同 ID 同内容幂等 / 不同内容覆盖。

    返回 (card, imported)：imported=False 表示同 ID 同内容已存在（幂等 no-op，
    原样返回库内副本含 runtime）；True 表示新存或覆盖。
    """
    card = sanitize_card(raw, allow_missing_id=allow_missing_id)
    existing = load_card(card["card_id"])
    if existing is not None and card_identity(existing) == card_identity(card):
        return existing, False
    return save_card(card), True


def delete_card(card_id):
    """删除库内卡片（专业模式卡片库管理动作，DELETE /cards/<id>）：
    返回是否删到了——不存在/已删 = False（调用方映成 404）。"""
    path = _card_path(card_id)
    with CARDS_LOCK:
        try:
            os.remove(path)
            _search_index_remove(card_id)
            return True
        except FileNotFoundError:
            return False


def _instruction_preview(instruction):
    if not isinstance(instruction, dict):
        return []
    if instruction.get("mode") == "single":
        value = instruction.get("instruction") or instruction.get("task") or ""
        return [str(value)[:200]] if value else []
    steps = instruction.get("steps")
    return [str(step)[:200] for step in steps[:3]] if isinstance(steps, list) else []


def _searchable_card_text(card):
    """Flatten all safe card fields into one bounded search document.

    Cards are authored as nested instruction/group/provider documents. A title
    only search makes model and capability cards effectively undiscoverable,
    so API, CLI, MCP and the WebUI all share this recursive projection. Keys
    are included too (e.g. ``vla_backend_label``), while secret/runtime values
    are deliberately omitted.
    """
    values = []

    def visit(value, key=""):
        if key.casefold() in _SEARCH_IGNORED_KEYS:
            return
        if isinstance(value, dict):
            for child_key, child in value.items():
                visit(child, str(child_key))
            return
        if isinstance(value, (list, tuple)):
            for child in value:
                visit(child, key)
            return
        if value not in (None, "") and isinstance(value, (str, int, float, bool)):
            values.append(str(value))

    visit(card)
    return " ".join(values).casefold()


def _card_matches(card, *, query="", tags=None, card_type="", purpose="", match="all"):
    query = str(query or "").strip().casefold()
    requested = normalize_tags(tags) if tags not in (None, "", []) else []
    if card_type and str(card.get("card_type") or "experience").lower() != str(card_type).strip().lower():
        return False
    if purpose and str(card.get("purpose") or "").lower() != str(purpose).strip().lower():
        return False
    card_tags = [str(tag) for tag in card.get("tags") or []]
    if requested:
        have = {tag.casefold() for tag in card_tags}
        wanted = {tag.casefold() for tag in requested}
        matched = (bool(wanted & have) if str(match or "all").lower() == "any" else wanted <= have)
        if not matched:
            return False
    if query:
        haystack = _searchable_card_text(card)
        # Multiple words are treated as an AND query. This gives forgiving
        # fuzzy matching for ``整理 kimi`` while preserving substring search
        # for Chinese phrases that are normally entered without spaces.
        terms = [part for part in re.split(r"\s+", query) if part]
        if not all(term in haystack for term in terms):
            return False
    return True


def list_cards(*, query="", tags=None, card_type="", purpose="", match="all", limit=None):
    """摘要列表（updated_at 倒序），支持 Agent 经验卡片检索。"""
    with CARDS_LOCK:
        try:
            names = sorted(os.listdir(CARDS_ROOT))
        except OSError:
            return []
        candidate_ids = _search_index_ids(query) if str(query or "").strip() else None
        cards = []
        for name in names:
            if not name.endswith(".json"):
                continue
            # Once the SQLite discovery index is warm, global searches only
            # deserialize matching cards. Filters still run against the full
            # structured document below, preserving the existing semantics.
            if candidate_ids is not None:
                card_id = name[:-5]
                if card_id not in candidate_ids:
                    continue
            card = json_store.read_dict(os.path.join(CARDS_ROOT, name))
            if isinstance(card, dict):
                cards.append(card)
    summaries = [
        {
            "card_id": card.get("card_id"),
            "title": card.get("title", ""),
            "summary": card.get("summary", ""),
            "purpose": card.get("purpose", ""),
            "card_type": card.get("card_type", "experience"),
            "tags": normalize_tags(card.get("tags")),
            "created_by": card.get("created_by", ""),
            "created_at_unix_ms": card.get("created_at_unix_ms"),
            "updated_at_unix_ms": card.get("updated_at_unix_ms"),
            **_summary_from_groups(card.get("groups") or []),
            "instruction_mode": (card.get("instruction") or {}).get("mode", ""),
            "instruction_step_count": len((card.get("instruction") or {}).get("steps") or []) if (card.get("instruction") or {}).get("mode") == "instruction-list" else (1 if (card.get("instruction") or {}).get("mode") == "single" else 0),
            "instruction_preview": _instruction_preview(card.get("instruction") or {}),
            "has_vla_backend_def": bool(card.get("vla_backend_def")),
            **_summary_from_vla(card.get("vla_backend_def")),
        }
        for card in cards if isinstance(card, dict) and card.get("card_id")
        and _card_matches(card, query=query, tags=tags, card_type=card_type,
                          purpose=purpose, match=match)
    ]
    summaries.sort(key=lambda s: s.get("updated_at_unix_ms") or 0, reverse=True)
    if limit is not None:
        try:
            summaries = summaries[:max(0, min(int(limit), 200))]
        except (TypeError, ValueError):
            pass
    return summaries


def resolve_card(*, card_id="", title="", query="", tags=None, card_type="", purpose="", match="all", limit=20):
    """Resolve an experience card for Harness/Agent callers without side effects."""
    card_id = str(card_id or "").strip()
    if card_id:
        card = load_card(card_id) if CARD_ID_RE.match(card_id) else None
        if card is None:
            return None, []
        return card, [card_summary(card)]
    summaries = list_cards(query=query or title, tags=tags, card_type=card_type,
                           purpose=purpose, match=match, limit=limit)
    if title:
        exact = [s for s in summaries if s.get("title", "").casefold() == str(title).strip().casefold()]
        summaries = exact or summaries
    if len(summaries) != 1:
        return None, summaries
    card = load_card(summaries[0]["card_id"])
    return card, summaries


def project_card(card, detail="full"):
    """Apply a progressive-disclosure projection without mutating stored data."""
    if not isinstance(card, dict):
        return card
    mode = str(detail or "full").strip().lower()
    if mode in {"summary", "list"}:
        return card_summary(card)
    if mode in {"config", "configuration", "run_template"}:
        projected = {key: value for key, value in card.items()
                     if key not in {"runtime", "vla_backend_def"}}
        projected["instruction"] = card.get("instruction", {})
        projected["groups"] = card.get("groups", [])
        return projected
    return card


def card_summary(card):
    """Build a single bounded discovery summary from a stored card."""
    return next((item for item in list_cards() if item.get("card_id") == card.get("card_id")), {
        "card_id": card.get("card_id"), "title": card.get("title", ""),
        "summary": card.get("summary", ""), "purpose": card.get("purpose", ""),
        "card_type": card.get("card_type", "experience"), "tags": normalize_tags(card.get("tags")),
    })


def _summary_from_groups(groups):
    """从参数分组抽列表摘要要的四个关键值（run_mode/execution_scheme/
    watcher_scheme/vla_backend），没有的组不进摘要。"""
    flat = {}
    for group in groups:
        flat.update(group.get("params") or {})
    keys = ("run_mode", "execution_scheme", "watcher_scheme", "vla_backend")
    return {k: flat[k] for k in keys if flat.get(k) not in (None, "")}


def _summary_from_vla(vla_def):
    """Expose non-secret VLA connection metadata in card-list summaries.

    The full ``vla_backend_def`` remains in the card detail/export.  List views
    need enough information to distinguish two model cards without requiring a
    second GET, but must never surface arbitrary/secret fields from a hand-edited
    registry entry.
    """
    if not isinstance(vla_def, dict):
        return {}
    out = {}
    for source, target in (
        ("id", "vla_backend_id"),
        ("label", "vla_backend_label"),
        ("uri", "vla_backend_uri"),
        ("transport", "vla_transport"),
        # ``notes`` is the registry-v2 spelling; keep the old singular output
        # for cards imported from the first v2 build.
        ("notes", "vla_backend_notes"),
        ("note", "vla_backend_note"),
        ("description", "vla_backend_description"),
        ("version", "vla_backend_version"),
        ("image_passing_mode", "vla_image_passing_mode"),
        ("action_horizon", "vla_action_horizon"),
        ("skip_first_step", "vla_skip_first_step"),
    ):
        value = vla_def.get(source)
        if value not in (None, ""):
            # List summaries are bounded even for a hand-edited card.  The
            # complete definition remains available from the card detail/export.
            if source in {"notes", "note", "description"}:
                if isinstance(value, str):
                    out[target] = value.strip()[:500]
            elif source == "version":
                if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                    out[target] = str(value).strip()[:120]
            else:
                out[target] = value
    capabilities = vla_def.get("capabilities")
    if isinstance(capabilities, list):
        safe = [item.strip()[:120] for item in capabilities
                if isinstance(item, str) and item.strip()]
        if safe:
            out["vla_capabilities"] = list(dict.fromkeys(safe[:64]))
    elif isinstance(capabilities, dict):
        # Preserve a compact structured manifest without allowing an imported
        # card to inflate every GET /cards response.
        try:
            encoded = json.dumps(
                capabilities, ensure_ascii=False, separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError, OverflowError, RecursionError):
            encoded = b""
        if encoded and len(encoded) <= 8192:
            out["vla_capabilities"] = capabilities
    profile = vla_def.get("profile")
    if isinstance(profile, dict):
        views = profile.get("views")
        if isinstance(views, list):
            out["vla_view_count"] = len(views)
        state = profile.get("state")
        if isinstance(state, dict) and state.get("pose") not in (None, ""):
            out["vla_pose"] = state.get("pose")
    return out


def export_text(card):
    """复制给数采员的卡片文本：整卡 JSON（紧凑单行 + 中文不转义，飞书粘贴
    友好），剥离 runtime（服务端安装段不出机器）。"""
    public = {k: v for k, v in card.items() if k != "runtime"}
    return json.dumps(public, ensure_ascii=False, separators=(",", ":"))


def resolve_llm(req, settings_snapshot):
    """Choose the live Brain model for card endpoints, or explicit settings supplied by library callers."""
    if settings_snapshot is None:
        from brain_vision import BRAIN_TEXT_URL, BRAIN_VISION_MODEL
        return BRAIN_TEXT_URL, BRAIN_VISION_MODEL, "", True
    base_url = str(req.get("llm_base_url") or "").strip() \
        or str(settings_snapshot.get("llm_base_url") or "").strip()
    model = str(req.get("llm_model") or "").strip() \
        or str(settings_snapshot.get("llm_model") or "").strip()
    key = str(req.get("llm_api_key") or "").strip() \
        or str(settings_snapshot.get("llm_api_key") or "").strip() \
        or os.environ.get("VLM_WATCHER_API_KEY", "").strip() \
        or os.environ.get("CEREBELLUM_VLM_API_KEY", "").strip()
    return base_url, model, key, bool(base_url and model)


def _generation_context(req):
    """从卡片生成请求提炼面向文案的任务语义（不改变卡片数据本身）。

    groups 是跨版本的参数载体；这里只读取文案需要的少量关键字段，并把
    run_mode / execution_scheme / Watcher / VLA 组合成明确的「评测重点」和
    「数采执行提醒」。这样模型不会只看到一串键值而漏掉用途语义。
    """
    flat = {}
    panels = {}
    params_digest = []
    for group in req.get("groups") or []:
        if not isinstance(group, dict):
            continue
        panel = str(group.get("panel") or group.get("title") or "").strip()
        raw_params = group.get("params")
        if not isinstance(raw_params, dict):
            continue
        params = {
            str(k): ("<已配置>" if str(k) in _SENSITIVE_PARAM_KEYS else v)
            for k, v in raw_params.items()
        }
        if panel:
            panels[panel] = params
        flat.update(params)
        if params:
            digest = "、".join(f"{k}={v}" for k, v in params.items())
            params_digest.append(f"[{panel or '未命名组'}] {digest}")

    def text(key):
        value = flat.get(key)
        return str(value).strip().lower() if value is not None else ""

    run_mode = text("run_mode")
    execution_scheme = text("execution_scheme")
    watcher_scheme = text("watcher_scheme")
    watcher_type = text("watcher_type")
    watcher_backend = text("watcher_backend")
    human_assist = flat.get("human_assist") is True
    enforce_stop = flat.get("enforce_stop") is True
    recording = flat.get("recording") is True
    # 首帧来源：三档（旧卡是布尔 true/false，归一后按档位叙述）。
    initial_frame = normalize_initial_frame(flat.get("judge_initial_frame"))
    correction = flat.get("correction") is True
    grounding = str(flat.get("grounding_prompt") or "").strip()
    vla_def = req.get("vla_backend_def")

    # `run_mode` is authoritative for which half is active; execution_scheme
    # disambiguates the manual遥操 variant used by the same Watcher-only wire path.
    # run_mode is authoritative when present.  A stale watcher_type left in a
    # VLA-only form must not make the generated notes claim that Watcher is active.
    has_vla = run_mode in ("joint", "vla")
    has_watcher = run_mode in ("joint", "watcher")
    if not run_mode:
        has_vla = execution_scheme == "model"
        has_watcher = watcher_type in ("vlm", "human")
    if execution_scheme == "manual":
        evaluation_focus = "人工遥操动作执行与 Watcher 判定流程（重点观察人工操作记录和判定是否一致）"
    elif run_mode == "vla":
        evaluation_focus = "VLA 运动执行能力（动作是否按指令完成、轨迹/抓取是否稳定；本轮不评价 Watcher 判定）"
    elif run_mode == "watcher":
        evaluation_focus = "Watcher 判定能力（视觉理解、状态/终态判断、判定时机与可解释证据；本轮不评价 VLA 动作）"
    elif watcher_type == "human" or watcher_scheme == "human":
        evaluation_focus = "人工判定流程与数据标注一致性（动作由现场人员完成，重点核对判定记录）"
    elif has_vla and has_watcher:
        evaluation_focus = "VLA 运动执行 + Watcher 判定的联合闭环（分别关注动作完成质量与判定准确/及时性）"
    elif has_vla:
        evaluation_focus = "VLA 运动执行能力（动作完成质量与稳定性）"
    elif has_watcher:
        evaluation_focus = "Watcher 判定能力（状态判断与证据记录）"
    else:
        evaluation_focus = "按任务指令完成并记录可复现的数据"

    collection_hints = []
    mode = str(req.get("instruction_mode") or text("mode")).strip().lower()
    plan_queue = req.get("instruction_steps")
    if not isinstance(plan_queue, list):
        plan_queue = flat.get("plan_queue")
    if mode == "instruction-list" and isinstance(plan_queue, list) and plan_queue:
        collection_hints.append("严格按 Plan 顺序逐步执行，不跳步；每步完成后再进入下一步")
    elif mode == "single":
        collection_hints.append("按单指令完整执行，记录从开始到终态的连续过程")
    if execution_scheme == "manual":
        collection_hints.append("动作由人工遥操完成，保持操作员视角和接管记录一致")
    elif run_mode == "vla":
        collection_hints.append("动作由 VLA 执行，避免人工干预；异常时按停止/接管规则处理")
    elif run_mode == "joint":
        collection_hints.append("VLA 执行动作、Watcher 负责判定；记录动作与判定事件的对应关系")
    if run_mode == "watcher":
        collection_hints.append("不由平台驱动机械臂，保持现场状态稳定并确保 Watcher 能看到关键过程")
    if watcher_type == "human" or watcher_scheme == "human":
        collection_hints.append("Watcher 由人工判断，按统一判定标准点击并填写必要理由")
    elif has_watcher:
        collection_hints.append("Watcher 为自动判定" + ("，允许人工辅助覆盖" if human_assist else "，按模型结果记录") + "；不要用主观猜测替代现场证据")
    if recording:
        collection_hints.append("已开启视频录制，开始前确认三路相机画面和存储状态")
    if initial_frame and initial_frame != "off":
        collection_hints.append(
            "Watcher 会对比" + ("任务首帧（整条 run 的第一帧）" if initial_frame == "task"
                              else "指令首帧（每个子步开始时重锁）")
            + "，开始前先确认首帧包含可辨识的初始状态")
    if correction:
        collection_hints.append("开启犯错纠偏，发生 mistake 时按纠偏提示操作，不要擅自跳过原步骤")
    if enforce_stop:
        collection_hints.append("判定控制权已开启，终态判定可能触发任务停止；确保机械臂周边安全")
    if grounding:
        collection_hints.append(f"启用目标识别：{grounding[:80]}，采集时保持目标在主相机可见范围")

    def compact(value, limit=2500):
        if value in (None, ""):
            return "（未提供）"
        try:
            out = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            out = str(value)
        return out[:limit]

    vla_summary = {}
    if isinstance(vla_def, dict):
        for key in ("id", "label", "transport", "action_horizon", "skip_first_step", "profile"):
            if key in vla_def:
                vla_summary[key] = vla_def[key]

    return {
        "run_mode": run_mode or "（未指定）",
        "execution_scheme": execution_scheme or "（未指定）",
        "watcher_scheme": watcher_scheme or watcher_type or "（未指定）",
        "watcher_backend": watcher_backend or "（未指定）",
        "evaluation_focus": evaluation_focus,
        "collection_hints": collection_hints,
        "params_digest": params_digest,
        "vla_summary": compact(vla_summary),
        "task_steps": compact(plan_queue if isinstance(plan_queue, list) else []),
        "panels": list(panels),
        # Internal-only normalized values used by the task-assistant decision
        # layer.  Keeping this alongside the prompt digest means the model can
        # never accidentally receive a secret while the UI still gets a useful
        # configuration checklist.
        "flat_params": flat,
    }


def _card_references_for_assist(req, *, limit=3):
    """Return a few local card summaries that are useful as *patterns*.

    The task assistant is often used before a new card is saved.  The local
    card library is therefore a better source of deployment-specific defaults
    than a generic model prompt.  Only list-card fields are copied (never full
    groups, watcher prompts, or secrets), and a tiny lexical score keeps the
    prompt bounded and deterministic.  Card text is explicitly treated as
    untrusted context by the caller.
    """
    try:
        cards = list_cards()
    except Exception:
        return []
    if not cards:
        return []
    haystack = " ".join(
        str(req.get(key) or "") for key in ("user_brief", "instruction", "task", "detail")
    ).lower()
    purpose = str(req.get("purpose") or "").strip().lower()
    mode = str(req.get("mode") or req.get("instruction_mode") or "").strip().lower()
    # Chinese has no stable whitespace tokenization; use meaningful runs plus
    # ASCII words.  Long runs are capped so a pasted paragraph cannot dominate.
    terms = set(re.findall(r"[\u4e00-\u9fff]{2,6}|[a-z0-9_-]{3,}", haystack))
    scored = []
    for card in cards:
        if not isinstance(card, dict):
            continue
        text = " ".join(str(card.get(key) or "") for key in ("title", "summary", "purpose")).lower()
        score = sum(1 for term in terms if term in text)
        if purpose and card.get("purpose") == purpose:
            score += 2
        if mode and card.get("instruction_mode") == mode:
            score += 1
        # Newest cards win ties; list_cards is already updated_at-descending.
        scored.append((score, card.get("updated_at_unix_ms") or 0, card))
    scored.sort(key=lambda row: (row[0], row[1]), reverse=True)
    refs = []
    for _score, _updated, card in scored[:limit]:
        refs.append({
            key: card.get(key)
            for key in (
                "card_id", "title", "summary", "purpose", "instruction_mode",
                "execution_scheme", "watcher_scheme",
                "has_vla_backend_def",
            )
            if card.get(key) not in (None, "")
        })
    return refs


def _assist_recommendations(req, context, *, mode, brief, instruction, task, steps):
    """Build a safe, reviewable configuration checklist for the left helper.

    This is deliberately deterministic and advisory.  The model may choose a
    better sentence or mode, but it never gets to toggle a physical/safety
    switch.  Existing form values win; keyword rules only fill an omitted value.
    """
    flat = context.get("flat_params") or {}
    blob = " ".join((brief, instruction, task, " ".join(steps))).lower()
    sequence_signal = bool(re.search(
        r"然后|接着|再 |之后|先.+再|依次|逐步|多步|流程|循环|重复|plan|步骤|记录每一步",
        blob,
    ))
    if mode == "instruction-list" or len(steps) > 1 or sequence_signal:
        mode_choice = "instruction-list"
        mode_label = "Plan"
        mode_reason = "需求包含先后顺序或多段流程，拆成可逐步复核的 Plan 更稳妥。"
        instruction_hint = "每步只写一个动作和完成条件；按‘准备 → 执行 → 复核/收尾’排列。"
    else:
        mode_choice = "single"
        mode_label = "单指令"
        mode_reason = "当前需求是一个连续动作，单指令更短，也方便重复执行。"
        instruction_hint = "用‘动作 + 对象 + 目标状态’写一句话，必要时补充位置或成功标准。"

    def existing(*keys):
        for key in keys:
            value = flat.get(key)
            if value not in (None, ""):
                return value
        return None

    def as_label(value, mapping):
        return mapping.get(str(value), str(value)) if value not in (None, "") else ""

    execution = existing("execution_scheme")
    if execution not in ("model", "manual"):
        execution = "manual" if re.search(r"遥操|手动|人工操作|示教|主从", blob) else "model"
    execution_label = "人工（遥操）" if execution == "manual" else "模型"
    execution_reason = (
        "需求提到人工/遥操，动作由操作员完成，平台负责观测与记录。"
        if execution == "manual" else
        "需求需要机器人按指令完成动作，选择模型执行；异常时保留人工接管。"
    )

    watcher = existing("watcher_scheme", "watcher_type")
    if watcher not in ("link", "human", "vlm"):
        watcher = "human" if re.search(r"人工判定|人工确认|人工标注|操作员判断", blob) else "link"
    watcher_label = {
        "link": "Link / 自动 Watcher",
        "vlm": "VLM Watcher",
        "human": "人工判定",
    }.get(str(watcher), str(watcher))
    watcher_reason = (
        "需要人工把关或标注时保留人工判定；不让模型替人做终态决定。"
        if watcher == "human" else
        "需要自动复核时使用 Link/VLM Watcher，并保留首帧与终态证据。"
    )

    recording = existing("recording")
    if recording is None:
        recording = True
    initial_frame = normalize_initial_frame(existing("judge_initial_frame"))
    if initial_frame is None:
        initial_frame = INITIAL_FRAME_DEFAULT
    enforce_stop = existing("enforce_stop")
    if enforce_stop is None:
        enforce_stop = execution == "model" and watcher != "human"
    correction = existing("correction")
    if correction is None:
        correction = False

    system0 = existing("system0", "selected") or "dual-arm-master-slave"
    xrh_auto = existing("auto_launch")
    # Agent mode explicitly needs the bridge; otherwise leave the current
    # setting alone and phrase this as a check rather than a silent enable.
    if xrh_auto is None and str(req.get("mode") or "") == "agent":
        xrh_auto = True
    xrh_label = "启用 Agent 联动" if xrh_auto is True else (
        "保持当前状态" if xrh_auto is False else "按需开启 Agent 联动"
    )
    llm_base = existing("llm_base_url", "model_base_url")
    llm_model = existing("llm_model", "model_name")
    llm_label = "已配置" if llm_base and llm_model else "检查平台基座模型 URL / 模型名"

    settings = [
        {"section": "execution", "label": "运动执行方案", "key": "execution_scheme", "value": execution, "choice": execution_label, "reason": execution_reason},
        {"section": "watcher", "label": "Watcher 方案", "key": "watcher_scheme", "value": watcher, "choice": watcher_label, "reason": watcher_reason},
        {"section": "system", "label": "系统设置", "key": "recording", "value": bool(recording), "choice": "录制开启" if recording else "录制关闭", "reason": "建议保留视频，方便回放和复核。" if recording else "当前关闭；若要可追溯数据请开启录制。"},
        {"section": "system", "label": "Watcher 首帧 / 停止权", "key": "judge_initial_frame", "value": initial_frame, "choice": f"首帧：{INITIAL_FRAME_LABELS.get(initial_frame, initial_frame)} · 停止权{'开启' if enforce_stop else '关闭'}", "reason": "先确认初始状态，再让终态判定拥有明确的安全边界。"},
        {"section": "system", "label": "纠偏", "key": "correction", "value": bool(correction), "choice": "开启" if correction else "关闭", "reason": "先用保守关闭跑通链路；需要自动纠偏时再由操作员单独确认。" if not correction else "已开启，mistake 时按提示纠偏，不跳过原步骤。"},
        {"section": "xr", "label": "XR-Harness", "key": "auto_launch", "value": bool(xrh_auto) if isinstance(xrh_auto, bool) else None, "choice": xrh_label, "reason": "Agent 模式需要桥接在线；开启前应先通过模型与 v2 健康检查。" if xrh_auto is not False else "当前不需要 Agent 联动，保持关闭更安全。"},
        {"section": "system0", "label": "System 0 执行层", "key": "selected", "value": system0, "choice": str(system0), "reason": "主从双臂部署的默认执行层；切换其他底层前先做只读自检。"},
        {"section": "settings", "label": "平台基座模型", "key": "llm_model", "value": llm_model or "", "choice": llm_label, "reason": "任务助手和卡片文案依赖文字模型；只检查配置，不在这里写入密钥。"},
    ]
    return {
        "mode": {"value": mode_choice, "label": mode_label, "reason": mode_reason},
        "instruction_hint": instruction_hint,
        "settings": settings,
        "references": _card_references_for_assist(req),
    }


def suggest_title(req, settings_snapshot=None):
    """生成或润色任务卡片文案（k3_call，thinking 关、JSON 模式）。

    返回 {"title","summary","collector_notes"}（截到落库上限）；基座模型未配置 raise ValueError
    （端点转 400）；调用失败 raise RuntimeError（端点转 502，
    文案带底层原因）。memory_lane 延迟 import：它拖 motion_client/mail 的模块
    面，卡片域的存储/校验路径（测试主战场）不需要。

    user_brief（可选）：「需求速记」里用户用自然语言（或语音转写）随手描述的任务
    背景与意图——非空时是理解这张卡片的最高优先级信息，文案以它为主轴、结合
    结构化配置生成；instruction 可以因此是空（表单还没写指令，只有速记）。
    """
    base_url, model, key, configured = resolve_llm(req, settings_snapshot)
    if not configured:
        raise ValueError(
            "平台基座模型未配置。")
    instruction = str(req.get("instruction") or "").strip()
    user_brief = str(req.get("user_brief") or "").strip()
    if not instruction and not user_brief:
        raise ValueError(
            "instruction 不能为空：把任务要求文本（飞书文档里的描述）放这里，"
            "或在「需求速记」里用自然语言描述任务")
    # 旧客户端仍可能传入 purpose；它只作为兼容上下文，不再是新卡片的填写维度。
    req_purpose = str(req.get("purpose") or "").strip().lower()
    if req_purpose not in CARD_PURPOSES:
        req_purpose = "collection"
    purpose = req_purpose
    context = _generation_context(req)
    purpose_label = CARD_PURPOSE_LABELS.get(purpose, CARD_PURPOSE_LABELS["collection"])
    draft_title = str(req.get("draft_title") or "").strip()
    draft_summary = str(req.get("draft_summary") or "").strip()
    draft_notes = str(req.get("draft_notes") or "").strip()
    if user_brief:
        # 速记非空：用户写下的需求是主轴——已填字段视为待优化草稿，莫与速记打架。
        mode_hint = ("以用户需求速记为主轴做 AI 优化改写，结合结构化配置，"
                     "保留用户明确写出的事实与约束" if (draft_title or draft_summary or draft_notes)
                     else "以用户需求速记为主轴、结合结构化配置，生成简洁可执行的卡片文案")
    else:
        mode_hint = "对已有文案做 AI 润色，保留用户明确写出的事实与约束" if (
            draft_title or draft_summary or draft_notes) else "从零生成简洁、可执行的卡片文案"
    purpose_rules = {
        "evaluation": (
            "这是测评卡：先根据配置确定唯一或主要评测对象。摘要必须明确写出「评测重点：" +
            context["evaluation_focus"] + "」；若是联合模式，分别说明 VLA 动作执行和 Watcher 判定要看什么。"
            "注意事项要写成测评人员可核对的观察点，不要把纯数采话术当成测评结论。"
        ),
        "demo": (
            "这是演示卡：目的是给人演示平台功能与作业流程（如功能用法、操作链路、接管与回放"
            "各环节长什么样），任务本身只是示例。摘要说明这张卡演示什么、观众看什么；"
            "collector_notes 写成演示要点：关键节点做什么动作、演示到哪里讲解什么、"
            "接管/回放等环节如何触发给观众看。不要把演示写成生产数采。"
        ),
        "debug": (
            "这是调试卡：目的是验证某个功能可用或复现/排查某个问题，数据价值次要。"
            "摘要说明要验证/排查什么；collector_notes 写成排障要点：关注哪个环节的现象、"
            "出问题记录什么（时间、现象、日志位置）、如何最小化复现。"
        ),
    }.get(
        purpose,
        "这是纯数采卡：摘要说明要采什么数据；collector_notes 必须根据 Plan/单指令顺序和配置"
        "生成可执行的采集提醒，至少覆盖动作由谁执行、Watcher 由谁判断、相机/首帧/录制/接管等"
        "实际启用项。未知信息不要臆造，使用「按现场安全规范确认」等保守表述。",
    )
    prompt = (
        "你是机器人数据采集平台的卡片文案助手。根据任务要求、用途和配置，"
        f"{mode_hint}，给数采员/测评员在卡片列表与任务指南里使用。\n"
        f"{purpose_rules}\n"
        "输出要短而具体：title ≤32 字；summary ≤80 字；collector_notes ≤160 字；"
        "tags 输出 3~8 个关键词（不要带 #），优先覆盖用途、能力、场景、限制和适用机器人；"
        "purpose/card_type 仅为旧客户端保留，不要把它们当作独立分类依据。"
        "都用中文，不要解释，不要编造配置里没有的物体、数量、位置或成功率。\n"
        f"任务要求：{instruction or '（表单未填写——仅依据用户需求速记与配置生成）'}\n"
        f"用户需求速记（用户自然语言/语音转写的任务背景与意图；非空 = 最高优先级，"
        f"与配置推断冲突时以速记为准，但改不动配置本身，莫写成「已配置」）："
        f"{user_brief or '（无）'}\n"
        f"兼容用途上下文：{purpose_label}\n"
        f"评测重点推断：{context['evaluation_focus']}\n"
        f"Plan/任务步骤：{context['task_steps']}\n"
        f"关键配置组：{'；'.join(context['params_digest']) if context['params_digest'] else '（未提供）'}\n"
        f"配置推断出的采集提醒：{'；'.join(context['collection_hints']) if context['collection_hints'] else '（请仅依据任务要求补充）'}\n"
        f"VLA 后端定义摘要：{context['vla_summary']}\n"
        f"已有标题：{draft_title or '（无）'}\n已有摘要：{draft_summary or '（无）'}\n"
        f"已有注意事项：{draft_notes or '（无）'}\n\n"
        "请把用途、能力、场景、限制和适用对象都编码进 tags，方便 Harness 先检索再调用；"
        "不要在摘要里重复一长串分类说明。\n"
        '只输出 JSON 对象：{"title":"...","summary":"...","collector_notes":"...",'
        '"purpose":"collection|evaluation|demo|debug","card_type":"experience|skill|workflow|preset",'
        '"tags":["用途或能力","适用场景","安全限制"]}')
    from memory_lane import k3_call  # 延迟 import（见 docstring）

    text, _infer_s, finish = k3_call(
        base_url, model, key, prompt, budget=1024, thinking=False,
        timeout=20, json_object=True)
    parsed = _first_json_object(text)
    if not parsed or not isinstance(parsed.get("title"), str):
        raise RuntimeError(
            f"LLM 返回不可解析（finish={finish}）：{(text or '')[:120]}")
    title = str(parsed.get("title") or "").strip()[:GENERATED_TITLE_MAX]
    summary = str(parsed.get("summary") or "").strip()[:SUMMARY_MAX]
    notes = str(parsed.get("collector_notes") or "").strip()[:NOTES_MAX]
    card_type = str(parsed.get("card_type") or req.get("card_type") or "experience").strip().lower()
    if card_type not in CARD_TYPES:
        card_type = str(req.get("card_type") or "experience").strip().lower()
        if card_type not in CARD_TYPES:
            card_type = "experience"
    try:
        tags = normalize_tags(parsed.get("tags"))
    except ValueError:
        tags = []
    # AI 判定的用途：词表外/缺省回落请求档位（前端只在用户未手动选过时采用）。
    llm_purpose = str(parsed.get("purpose") or "").strip().lower()
    if llm_purpose in CARD_PURPOSES:
        purpose = llm_purpose
    if not title:
        raise RuntimeError("LLM 生成的 title 为空")
    # 即使模型漏返回可选字段，也保留一份由任务目的/配置推断出的可执行信息，
    # 避免数采员拿到只有标题、没有操作提醒的卡片。
    if not summary:
        if purpose == "evaluation":
            summary = f"评测重点：{context['evaluation_focus']}。任务：{instruction}"[:SUMMARY_MAX]
        else:
            summary = f"按任务要求采集可复现过程数据：{instruction}"[:SUMMARY_MAX]
    if not notes and context["collection_hints"]:
        notes = "；".join(context["collection_hints"])[:NOTES_MAX]
    return {"title": title, "summary": summary, "collector_notes": notes,
            "purpose": purpose, "card_type": card_type, "tags": tags}


def suggest_fill(req, settings_snapshot=None):
    """将自然语言整理成当前模式的任务文字（兼容 API；当前 WebUI 不再显示此助手）。

    这个端点和 :func:`suggest_title` 有意分开：它不是配置规划器，也不是卡片
    文案生成器。模型只负责两件事——single 模式给一句指令，instruction-list
    模式给一组有序步骤。运动执行、Watcher、System 0、XR-Harness、安全开关和
    平台设置都不会由这里选择、写回或产生 recommendation。为兼容较旧 WebUI，
    回包仍保留 ``title/summary/collector_notes/purpose`` 这些可选文案字段，
    但前端不会把它们应用到配置；新的调用方应只依赖 instruction/task/detail/steps。

    LLM 输出不可信：服务端强制使用请求方选择的 mode，并对每个文字字段做长度
    与 Plan 词表校验。groups 仅以脱敏、只读摘要形式保留在提示中，帮助旧部署里
    的模型理解已有语境；它绝不构成配置建议，且不会出现在结果的 recommendation
    字段（该字段已废弃）。
    """
    base_url, model, key, configured = resolve_llm(req, settings_snapshot)
    if not configured:
        raise ValueError(
            "平台基座模型未配置。")

    def text(name, limit):
        value = str(req.get(name) or "").strip()
        return value[:limit]

    brief = text("user_brief", 1200)
    current_instruction = text("instruction", _STEP_MAX)
    current_task = text("task", _STEP_MAX)
    current_detail = text("detail", DETAIL_MAX)
    raw_steps = req.get("steps")
    current_steps = []
    if isinstance(raw_steps, list):
        current_steps = [str(step).strip()[:_STEP_MAX] for step in raw_steps
                         if str(step).strip()][:20]
    mode = str(req.get("mode") or req.get("instruction_mode") or "single").strip()
    if mode not in ("single", "instruction-list"):
        mode = "single"
    if not brief and not current_instruction and not current_task and not current_steps:
        raise ValueError("请先填写需求速记、指令或至少一条 Plan 步骤")

    context = _generation_context({
        **req,
        "instruction": current_instruction or current_task,
        "instruction_mode": mode,
        "instruction_steps": current_steps,
    })
    purpose = str(req.get("purpose") or "collection").strip().lower()
    if purpose not in CARD_PURPOSES:
        purpose = "collection"
    prompt = (
        "你是具身机器人联调平台的文字整理助手。你只能整理任务文字，不能选择、"
        "解释或修改任何运动执行、Watcher、System 0、XR-Harness、记忆、模型或安全开关。"
        "不要输出配置推荐；不要把下方配置摘要改写成指令事实。保留用户明确写出的对象、"
        "顺序和成功标准，不编造数量、位置、能力或硬件参数。\n"
        f"需求速记（最高优先级）：{brief or '（无）'}\n"
        f"用户已选模式（必须原样遵守）：{mode}\n"
        f"已有主指令：{current_instruction or '（无）'}\n"
        f"已有任务目标：{current_task or '（无）'}\n"
        f"已有补充说明：{current_detail or '（无）'}\n"
        f"已有 Plan：{json.dumps(current_steps, ensure_ascii=False)}\n"
        # Retained as a bounded compatibility hint for old deployments/tests.
        # It is explicitly non-actionable and never becomes a recommendation.
        f"只读配置语境（不要处理/推荐/修改）：{';'.join(context['params_digest']) or '（未提供）'}\n"
        "规则：single 只返回一句清晰、可执行的 instruction；instruction-list 只返回"
        "1~20 条有序步骤，每条不超过 200 字。mode 必须等于用户已选模式。task/detail"
        "可作为文字上下文，不能携带开关。只输出 JSON 对象："
        '{"mode":"single|instruction-list","instruction":"","task":"",'
        '"detail":"","steps":[],"title":"","summary":"",'
        '"collector_notes":"","purpose":""}'
    )
    from memory_lane import k3_call  # 延迟导入，保持卡片存储路径轻量

    response, _infer_s, finish = k3_call(
        base_url, model, key, prompt, budget=900, thinking=False,
        timeout=20, json_object=True)
    parsed = _first_json_object(response)
    if not parsed:
        raise RuntimeError(
            f"LLM 返回不可解析（finish={finish}）：{(response or '')[:120]}")

    def clean(value, limit):
        return str(value or "").strip()[:limit]

    # The operator's selection is authoritative.  A model response must never
    # silently turn a one-shot instruction into a queue (or vice versa).
    out_mode = mode
    instruction = clean(parsed.get("instruction"), _STEP_MAX)
    task = clean(parsed.get("task"), _STEP_MAX)
    detail = clean(parsed.get("detail"), DETAIL_MAX)
    steps = []
    if isinstance(parsed.get("steps"), list):
        steps = [clean(step, _STEP_MAX) for step in parsed["steps"]
                 if clean(step, _STEP_MAX)][:20]

    if out_mode == "instruction-list":
        # Compatible models sometimes put a Plan in one string.  Split obvious
        # sentence/line separators before the authoritative validation pass.
        if not steps:
            steps = list(current_steps)
        if not steps:
            packed = instruction or task or brief
            steps = [part.strip()[:_STEP_MAX] for part in re.split(
                r"\r?\n|[。！？；;]+", packed or "") if part.strip()]
        try:
            steps = instruction_plan.validate_instructions(steps[:20])
        except ValueError:
            cleaned_steps = [step[:_STEP_MAX] for step in steps
                             if isinstance(step, str) and step.strip()][:20]
            try:
                steps = instruction_plan.validate_instructions(cleaned_steps)
            except ValueError:
                try:
                    steps = instruction_plan.validate_instructions(
                        [step[:_STEP_MAX] for step in current_steps
                         if isinstance(step, str) and step.strip()][:20])
                except ValueError:
                    steps = []
        instruction = ""
        task = task or current_task
        detail = ""
    else:
        if not instruction:
            instruction = "；".join(steps) if steps else (
                current_instruction or current_task or brief[:_STEP_MAX])
        task = task or current_task
        detail = detail or current_detail
        steps = []

    title = clean(parsed.get("title"), GENERATED_TITLE_MAX)
    summary = clean(parsed.get("summary"), SUMMARY_MAX)
    notes = clean(parsed.get("collector_notes"), NOTES_MAX)
    # Purpose/title/summary are legacy compatibility fields only.  The left
    # helper applies none of them.  Accept a model purpose for old API clients,
    # but never derive or apply any execution/configuration choice from it.
    purpose = str(req.get("purpose") or "collection").strip().lower()
    if purpose not in CARD_PURPOSES:
        purpose = "collection"
    legacy_purpose = str(parsed.get("purpose") or "").strip().lower()
    if legacy_purpose in CARD_PURPOSES:
        purpose = legacy_purpose
    if not title:
        title = (instruction or task or (steps[0] if steps else brief) or "未命名联调任务")[:GENERATED_TITLE_MAX]
    if not summary:
        summary = ("；".join(steps) if steps else instruction or task or brief)[:SUMMARY_MAX]
    warnings = [
        "AI 只生成文字建议；运动、安全和 Watcher、System 0、XR-Harness 开关均未改变。",
    ]
    if out_mode == "instruction-list" and not steps:
        warnings.append("未生成有效 Plan 步骤，请手工补充后再保存或发车。")
    return {
        "schema_version": 1,
        "source": "xr-harness-ai",
        "mode": out_mode,
        "instruction": instruction,
        "task": task,
        "detail": detail,
        "steps": steps,
        "title": title,
        "summary": summary,
        "collector_notes": notes,
        "purpose": purpose,
        "warnings": warnings,
    }


def _first_json_object(text):
    """抽首个 JSON 对象块：容忍 ```json 围栏与前后杂文（thinking 关时模型偶尔
    包围栏——与 memory_lane 各判定头的解析口径一致）。"""
    text = str(text or "").strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        value = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None
