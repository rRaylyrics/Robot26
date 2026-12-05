#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""平台运行参数注册表——全量 /run 参数的单一声明源（任务卡片批次引入）。

为什么需要它：参数的「事实」原先散落四处——parse_run_request 逐键校验、
settings_store.SETTINGS_KEYS 白名单、WATCHER_REGISTRY.parameters（每判定方案
拥有的键）、前端 RunForm.buildConfigGroups 手工导出分组。每加一个开关都要人肉
同步四处，漏一处就是：导出的配置里没这个键（别的机器复现不了）、平台默认存
不住、或者卡片 groups 校验不认识。用户定调：**新参数必须统一注册、统一管理，
平台升级不能漏，尽量自动化**。

本模块是「声明覆盖层」，不是校验引擎：
- 每个参数一处注册：键名/类型/取值域/缺省/中文标签/所属面板/是否入平台默认
  （settings）/是否入卡片 groups（export）/是否密钥（secret）。
- **校验语义不搬**：_sanitize_settings 与 parse_run_request 的逐键校验（含
  null/""=未发的三态合并、manual↔watcher 成对校验等微妙语义）留在原地——把
  校验 fork 进注册表等于制造第二份会漂移的真相。注册表只回答「有哪些参数、
  各自的元数据是什么」，派生物（SETTINGS_KEYS、/params 端点、卡片 groups 的
  键白名单）全部从这一份声明生成。
- 防漏自动化（tests/test_param_registry.py）：测试**正则抽取** run_request.py
  / settings_store.py 里 `req.get("x")`、`body.get("x")` 形式真实消费的键、
  WATCHER_REGISTRY 各方案 parameters、前端导出键 fixtures，逐一断言已注册——
  新参数只写了消费代码没进注册表，测试当场红。

纪律（新参数 Checklist）：
1. 消费侧照常实现（parse_run_request / settings_store / watcher_registry）；
2. 在 PARAM_REGISTRY 加一行声明（kind/band/panel/flags 如实填）；
3. settings=True 的参数必须同步出现在 settings_store._sanitize_settings 的清洗
   分支里（测试 2 会拦漂移）；
4. 密钥（*_api_key）永远 secret=True——不落盘（/settings 侧）、不进平台默认
   导出；**可入卡片**（显式交付通道：所选 VLM 方案组才带，导出有明文外发
   风险提示）。

依赖纪律：仅标准库 + 可选 import watcher_registry（枚举）/ motion_judge
（无运动判定时长带单一源，纯逻辑叶子模块）；严禁 import server
（循环依赖禁令）。flags 描述**当前事实**，行为变更的提交同时改声明——例如
llm_base_url/llm_model 在卡片域落地时 settings=False（仅请求/env 链解析），
接入平台默认的提交把 flag 与 settings_store 键集一起翻 True。
"""
from __future__ import annotations

from dataclasses import dataclass, field

import motion_judge
from output_language import DEFAULT_OUTPUT_LOCALE, SUPPORTED_OUTPUT_LOCALES
from watcher_registry import DEFAULT_LINK_PROMPT_PROFILE, LINK_PROMPT_PROFILES

DEFAULT_CAMERA_PREVIEW_FPS = 30
DEFAULT_HUMAN_ASSIST = True
CAMERA_PREVIEW_FPS_RANGE = (5, 30)

# 面板（panel）表：专业模式表单/导出分组/卡片 groups 的分组 id → 中文标题。
# id 与前端 RunForm.buildConfigGroups 的分组一一对应；「instruction」面板的键
# 由卡片的 instruction 块承载（不进 groups），注册只为防漏覆盖完整。
PANEL_LABELS = {
    "instruction": "指令与任务",
    "motion": "运动执行方案",
    "watcher": "Watcher 判定方案",
    "watcher_vlm": "Watcher VLM 接入（K3）",
    "look": "回看缓存（look / MCP 帧缓存）",
    "camera_preview": "相机预览",
    "console": "控制台行为",
    "memory": "任务记忆",
    "brain": "大脑通讯与任务标识",
    "asr": "ASR 语音纠偏",
    "takeover": "人工接管",
    "grounding": "目标 grounding",
    "recording": "录制",
}


@dataclass(frozen=True)
class ParamSpec:
    """一个 /run 参数的注册声明（纯元数据；band/default 是文档级真相，校验仍
    以消费侧代码为准）。"""

    key: str
    kind: str                 # bool | int | float | str | enum | url | secret | json
    label: str                # 中文标签（/params 端点给前端表单/导出用）
    panel: str                # PANEL_LABELS 的键
    settings: bool = False    # 入平台持久默认（SETTINGS_KEYS 的派生源）
    export: bool = True       # 入平台默认导出/基础卡片 groups 键域（密钥与逐任务数据为 False）
    secret: bool = False      # 密钥：不落平台默认；可入卡片（显式交付通道，export=False 下的放行例外）
    band: tuple | None = None # 数值 (lo, hi) / 枚举元组（文档级取值域）
    default: object = None    # /run 层缺省（env 链缺省记 None，注释说明）
    note: str = ""            # 语义/为什么（供 /params 与卡片文档引用）

    def as_payload(self):
        """/params 端点的单条声明（tuple → list 便于 JSON 化）。"""
        return {
            "key": self.key, "kind": self.kind, "label": self.label,
            "panel": self.panel, "panel_label": PANEL_LABELS[self.panel],
            "settings": self.settings, "export": self.export, "secret": self.secret,
            "band": list(self.band) if self.band else None,
            "default": self.default, "note": self.note,
        }


def _P(key, kind, label, panel, **kw):
    """ParamSpec 的短构造（注册表主体保持每行一个参数的可扫读性）。"""
    return (key, ParamSpec(key=key, kind=kind, label=label, panel=panel, **kw))


# ─── 注册表主体 ──────────────────────────────────────────────────────────────
# 顺序按面板分组排列（/params 输出与导出分组的展示顺序）。每行 flags 如实描述
# 当前行为：settings 与 settings_store.SETTINGS_KEYS 逐键对齐（测试冻结）；
# export=False 的键是逐任务数据（instruction 块/任务标识）或纯 WebUI 偏好，
# 由卡片其它字段或本机 UI 状态承载。
PARAM_REGISTRY = dict([
    # ── 指令与任务（卡片 instruction 块承载，不进 groups） ──
    _P("instruction", "str", "单指令", "instruction", export=False,
       note="与 task/detail 组合或与 instructions 互斥；≤200 字"),
    _P("task", "str", "任务名", "instruction", export=False,
       note="task[/detail] 形态的指令；instructions 存在时互斥"),
    _P("detail", "str", "任务细节", "instruction", export=False,
       note="detail or instruction or task = 生效指令"),
    _P("instructions", "json", "指令清单（Plan）", "instruction", export=False,
       note="≤20 条、每条 ≤200 字；多步需判定者推进（Link/人工）"),
    _P("step_meta", "json", "逐步完成条件", "instruction", export=False),
    _P("step_mail", "bool", "逐步复核邮件", "instruction", export=False,
       default=False,
       note="每确认完成一步寄 task_step 非终局邮件；仅多步清单有意义"),
    _P("output_locale", "enum", "任务输出语言", "instruction", settings=True, export=False,
       band=SUPPORTED_OUTPUT_LOCALES, default=DEFAULT_OUTPUT_LOCALE,
       note="任务启动时冻结；决定 Link 判定理由与 Monitor 观察摘要语言"),
    _P("task_id", "str", "任务/采集包 ID", "instruction", export=False,
       note="不发则服务端铸造 run-<hex>；重跑同 ID 替换录制包——数采执行模式绝不发"),
    _P("brain_session_id", "str", "Brain 会话 ID", "instruction", export=False,
       note="仅关联本次录制与 Brain 会话轨迹"),
    _P("memory_scope", "str", "长期记忆 scope", "instruction", export=False,
       note="缺省 = 本 run 的 task_id（轮间独立）；逐任务数据不作平台默认"),
    # 数采溯源对（任务卡片批次 3b）：逐 run 归因字段，同 task_id 一样属指令
    # 面板的逐任务数据——不进 groups（卡片 instruction 块不承载）、不作平台默认。
    _P("card_id", "str", "任务卡片 ID", "instruction", export=False,
       note="数采溯源：按哪张卡跑（^tc-[0-9a-f]{16}$）；空 = 非卡片 run"),
    _P("operator_id", "str", "执行人 ID", "instruction", export=False,
       note="数采溯源：谁执行本轮（字母数字开头 + . _ -，≤64）；空 = 未署名"),
    _P("group_id", "str", "长程任务组 ID", "brain", export=False,
       note="挂靠长程组（组注册表为权威）；与 group_name 单独/成对给"),
    _P("group_name", "str", "长程任务组名", "brain", export=False,
       note="仅 group_name = 新建组（铸造 grp-<hex>）"),

    # ── 运动执行方案 ──
    _P("run_mode", "enum", "旧执行档位（兼容别名）", "motion",
       band=("watcher",), export=False,
       note="仅 watcher 映射 execution_scheme=observe；其他已退役值拒绝，不持久化"),
    _P("execution_scheme", "enum", "运动执行方案", "motion", settings=True,
       band=("model", "manual", "observe"), default="model",
       note="observe=仅 Watcher/Monitor 观察（不起 VLA、遥操或回零）；manual=人工遥操；model=联合全家桶"),
    _P("agent_tools", "json", "Agent 工具配置", "motion", settings=True,
       default=None, note="System1 直连 /mcp 的冻结工具 profile；未配置时不带 X-Tool-Profile"),
    _P("cycles", "int", "控制周期数", "motion", settings=True,
       band=(1, 2000), default=50, note="VLA 循环步数预算"),
    _P("vla_backend", "str", "VLA 后端", "motion", settings=True,
       note="vla_registry 注册表白名单校验；卡片的 vla_backend_def 随卡安装"),
    _P("vla_timeout_s", "float", "VLA 推理超时（秒）", "motion", settings=True,
       band=(1.0, 600.0), default=None,
       note="VLA 单拍推理硬超时；缺省走 env 链 CEREBELLUM_VLA_TIMEOUT_S（compose "
            "注入默认 3）→ 内建 120。自建慢推理主机（开发机冒烟）把它调大——"
            "超时调大时运动环的首回包探测窗同步放宽到同值（部署侧可用 "
            "CEREBELLUM_VLA_FIRST_REPLY_TIMEOUT_S 单独覆盖）"),
    # 卡片审阅用的完整动作模型快照。它与顶层 vla_backend_def 内容相同，
    # 但归在“运动执行方案”主组内，便于人工逐项核对；不是 /run 参数，
    # 也不写入平台默认（导入时只由顶层定义负责重注册）。
    _P("vla_backend_config", "json", "VLA 完整配置快照", "motion",
       settings=False, export=True,
       note="卡片审阅元数据；完整连接/协议/profile 由顶层 vla_backend_def 安装"),
    _P("home_on_stop", "bool", "自动归零", "motion", settings=True,
       default=True, note="根据任务结束类型触发当前设备支持的归位"),
    _P("home_on_stop_triggers", "json", "自动回零触发条件", "motion", settings=True,
       default=["complete", "error", "terminate"],
       note="可多选：complete=完成、error=失败、terminate=终止"),
    _P("home_duration_s", "float", "轨迹时长", "motion", settings=True,
        band=(1.0, 4.0), default=2.0,
        note="归位轨迹请求时长（秒），总耗时还取决于设备执行和到位确认"),
    _P("rtc", "bool", "RTC 重叠推理", "motion", settings=True,
       default=False, note="仅声明 rtc:true 的后端生效，否则静默降级串行"),
    _P("master_follow", "bool", "主从跟随", "motion", settings=True,
       default=False, note="模型驱动 run 主臂实时镜像从臂（软件镜像）"),
    _P("start_teleop", "bool", "以遥操启动", "motion", settings=True,
       default=False,
       note="模型 run 发车即自动受理接管（启动即人工遥操，模型悬停、观测/"
            "判定/录制照常）；随时「取消接管」无缝回模型执行。仅模型方案有效"),

    # ── Watcher 判定方案 ──
    _P("watcher_scheme", "enum", "判定方案", "watcher", settings=True,
       band=("link", "human", "rules",
             "agent", "none"),
       default="link",
       note="注册表 id；link=模型判定；agent=异步 Agent "
            "判定，none=被动执行；Guard 变体已移除"),
    _P("watcher_type", "enum", "判定者（旧 wire）", "watcher", settings=True,
       band=("vlm", "human", "rules", "agent", "none"),
       note="旧字段：WHO judges；与 scheme 矛盾 400"),
    _P("watcher_backend", "enum", "判定进程（旧 wire）", "watcher", settings=True,
       band=("kimi",),
       note="旧字段：WHICH process runs the vlm head（Guard 变体移除后只剩 kimi）"),
    _P("watcher_params", "json", "判定方案参数信封", "watcher",
       note="判定方案专用参数，随运行请求或任务卡传递"),
    _P("watcher_states", "json", "判定状态圈选", "watcher", settings=True,
       note="complete/mistake/error 的非空子集；null=方案全量。能力上限 = 方案 "
            "supported_states（2026-10 起三方案全三态；规则的失败票=无运动判失败规则）；"
            "未启用状态：自动判定头降级 ongoing、人工点击 409；纠错等衍生能力联动关；"
            "与能力冲突的保存默认在 /run 合并层静默丢弃"),
    # memory_vlm_* 已随 watcher 进程内记忆车道退役删除（2026-10）：/run 不
    # 认识的键静默受理（不进 REMOVED_RUN_FIELDS），老卡照跑、无任何消费。
    _P("long_memory_bridge", "bool", "大脑长期记忆", "watcher", settings=True,
       default=True,
       note="大脑权威长期副本桥（<RUNS_ROOT>/long_memory/<scope>.txt，watcher "
            "只读）；模型判定默认启用，可与 Monitor 长期摘要同时使用"),
    _P("long_memory_builtin", "bool", "Monitor 长期摘要", "watcher", settings=True,
       default=True,
       note="Monitor 进程每 long_term_midterms 段叙述压缩一封 tier=long 汇报"
            "邮件；模型判定启用 Monitor 时默认使用"),
    _P("long_memory_mode", "enum", "长期记忆模式（旧键）", "watcher", settings=True,
       band=("bridge", "builtin", "off"),
       note="旧三档键，兼容收下并映射：bridge→启用大脑长期记忆；builtin→启用 Monitor 长期摘要；off→"
            "都关。与 long_memory_bridge/long_memory_builtin 同时显式=400；"
            "保存新开关时本键被清除（单一事实源）"),
    _P("enforce_stop", "bool", "停机权", "watcher", settings=True,
       default=None, note="判定成立即软停 VLA；tri-state（None=watcher env 链）"),
    _P("human_assist", "bool", "人工辅助判定", "watcher", settings=True,
       default=DEFAULT_HUMAN_ASSIST,
       note="Link 和规则判定默认允许人工覆盖。可在执行请求、卡片或平台默认中关闭，"
            "显式请求优先。人工判定方案始终保留人工输入。"),
    _P("takeover_on_error", "bool", "失败转接管", "watcher", settings=True,
       default=False,
       note="自动判定头确认 error（模型判断失败）后不自动停机，转而按接管设定"
            "（回放/理由门）发起人工接管——回放开着就先等回放操作；仅对模型驱动"
            "且停机权有效的 run 生效，complete 照常终局"),
    # confirm_n 保留为兼容老 wire/卡片/保存设置的**总兜底键**（三头回落顺序：
    # 显式方案键 > settings 方案键 > confirm_n > 判定头自带默认）。新界面不再
    # 外露它——确认次数按方案各自建制，见下方三键。
    _P("confirm_n", "int", "连判确认次数（兜底键）", "watcher", settings=True,
       band=(1, 10), note="兼容键：未填方案专属确认次数时的回落值"),
    # 确认次数按方案各自建制（用户定调）：人工判定头 + 人工辅助连击共用
    # 人工键；Link AI 头滑窗投票（最近 N 判内触发 M 次）。Guard V4/Shadow
    # 已整链移除（guard_uri/guard_confirm_n/input_interval_s/input_hz ∈
    # REMOVED_RUN_FIELDS，settings 静默忽略）。
    _P("human_confirm_n", "int", "人工确认次数", "watcher", settings=True,
       default=1, band=(1, 10),
       note="人工判定/人工辅助连击防抖：连续 N 次同向点击才确认（防误触），"
            "缺省 1 = 单击即生效"),
    _P("link_confirm_n", "int", "Link 触发确认次数", "watcher", settings=True,
       default=2, band=(1, 10),
       note="Link 滑窗投票：最近 link_confirm_window 判内同向终局满 N 判才确认"),
    _P("link_prompt_profile", "enum", "判定提示词", "watcher", settings=True,
       band=LINK_PROMPT_PROFILES, default=DEFAULT_LINK_PROMPT_PROFILE,
       note="证据核验、目标直判或 P12a 单 token，限 Link；在任务启动时锁定"),
    _P("link_confirm_window", "int", "Link 判定滑窗", "watcher", settings=True,
       default=5, band=(1, 20),
       note="Link 滑窗长度（判数）；窗口自动不小于触发确认次数"),
    # takeover_confirmations（原 Guard 接管连判用户键）已整链移除。/run 显式
    # 带键 → 400（REMOVED_RUN_FIELDS），settings 静默忽略。
    _P("judge_interval_s", "float", "判定间隔（秒）", "watcher", settings=True,
       band=(0.1, 10.0), note="旧键 judge_hz 换算（1/hz）；时间统一走秒"),
    _P("wallbrain_timeout_s", "float", "P12a 判定超时（秒）", "watcher",
       settings=False, export=False, band=(10.0, 600.0),
       note="P12a 单次十图请求超时；嵌套在 watcher_params 随 run/"
            "卡片交付，不单独落平台默认"),
    _P("judge_hz", "float", "判定频率（旧）", "watcher", export=False,
       band=(0.1, 10.0), note="旧 wire 兼容：换算进 judge_interval_s"),
    _P("correction", "bool", "纠错（mistake 纠偏）", "watcher", settings=True,
       default=None, note="仅 Link/人工生效；tri-state（None=watcher env 链）"),
    _P("mistake_confirm_n", "int", "误判确认次数", "watcher", settings=True,
       band=(1, 5), default=0),
    _P("correction_cycles", "int", "纠偏执行周期", "watcher", settings=True,
       band=(1, 30), default=0),
    _P("max_corrections_per_step", "int", "每步纠偏上限", "watcher", settings=True,
       band=(1, 10), default=0),
    _P("judge_initial_frame", "enum", "判定首帧来源", "watcher", settings=True,
       band=("off", "instruction", "task"),
       note="off=不带首帧；instruction=每个子步开始时重锁的帧（历史默认，旧布尔 "
            "true 等价于此）；task=整条 run 的第一帧。首帧进判定上下文（目标初始"
            "身份），多步清单下两者完全不同"),
    # judge_during_takeover（接管期间 AI 判定）已整链移除：接管就是接管——
    # watcher 接管系相位恒抑制模型判定，接管期只认人工判断。/run 显式带键 →
    # 400（REMOVED_RUN_FIELDS），settings 静默忽略。
    # 归位判断（数采/调试快线）：双臂关节零位「离位再收回」触发时把该轮判定
    # 替换为 complete（source=home_judge 溯源）；判定节奏与确认次数完全跟随
    # 当前方案（Link 判定间隔+滑窗 confirm_n / 人工 0.8s/票+连击），无独立调节
    # 参数。状态圈选（未圈 complete 不替换）/理由
    # 必填/暂停悬停接管弃权等既有判定门不变。
    _P("home_judge", "bool", "归位判断", "watcher", settings=True,
       default=False,
       note="双臂零位（容差内）离位再收回，触发时该轮判定替换为 complete"),
    # 零位容差（wire 兼容键）：2026-09 v3 建制后球模式是唯一主用判定，容差
    # 只在「未标定缓冲档」（无球心的机器按关节零位带判）生效；球模式下判定侧
    # 不参与。面板已收回不呈现（默认 5° 是内置反误拍量级，不建议调节）。
    _P("home_judge_tolerance_deg", "float", "归位容差（度）", "watcher",
       settings=True, band=(0.5, 45.0), default=5.0,
       note="臂身电机（joint2 起）各自 |pos| ≤ 容差视为到零位；底座旋转"
            "电机豁免——它只决定臂朝向，不描述折叠形态（wire 兼容键，球模式不参与）"),
    # home 球心（位姿标定 v7）：POST /home-judge/calibrate 标的仓键（米扁平表
    # 双臂末端 xyz，恒 6 元）；null/缺省 = 按关节编码器零位判定（老行为）。
    # 标定存在即「两臂末端位置落球 = 归位」位姿模式——IK 关节散射在该空间
    # 不可见，关节容差不参与判定。机器位姿绑定，刻意不进卡片导出分组
    # （PAGE_SECTIONS）——A 机的标定搬到 B 机是错球心。
    _P("home_judge_ref_pos", "json", "归位球心（标定，米）", "watcher",
       settings=True, default=None,
       note="标定的双臂末端 xyz 扁平表（恒 6 元）；判定按 ‖pos − 球心‖ ≤ 半径；"
            "calibrate 端点唯一写入，null = 按关节编码器零位"),
    _P("home_judge_pos_tol_m", "float", "归位球半径（米）", "watcher",
       settings=True, band=(0.005, 0.5), default=0.0666,
       note="双臂末端位置离球心 ≤ 半径即归位（只看位置不看朝向/夹爪）；"
            "实机归零落地位置散布 ≤4mm，默认 6.66cm ≈ 16× 裕量"),
    # 停留判定时长（2026-09 用户定调）：归位判断自己的判断逻辑——双臂连续
    # 带内达到本时长（按判定节奏折算看数，慢节奏 ≥2 判）即判 complete，不再
    # 跟随宿主判定方案的参数；老行为等价 1.0s。
    _P("home_judge_settle_s", "float", "归位停留判定时长（秒）", "watcher",
       settings=True, band=(0.2, 10.0), default=1.0,
       note="连续停留在归位带/球内达到本时长即判 complete；慢节奏判定头按"
            " ≥2 判持续带内折算（Link 默认约 2 判），规则头 1s/拍按看数折算"),
    # 无运动判失败（2026-10 建制）：规则判定方案的失败判定规则——双臂持续无
    # 运动（任一关节累计位移超 1° 记一次运动）达到判定时长的判定轮投 error
    # 票（走本道滑窗 confirm_n 确认，与归位触发同一通道）。仅规则判定方案：
    # Link 的失败判定由模型给出、人工头人判终局（非规则方案显式带 true → 400
    # 教学报错，保存的默认静默丢弃）；依赖「失败」（error）判定状态圈选——
    # 未圈 error 显式 true 同样 → 400。
    _P("motion_judge", "bool", "无运动判失败", "watcher", settings=True,
       default=False,
       note="规则方案的失败判定规则：持续无运动达判定时长即投 error 票"),
    _P("motion_judge_timeout_s", "float", "无运动判定时长（秒）", "watcher",
       settings=True, band=tuple(motion_judge.TIMEOUT_BAND_S),
       default=motion_judge.DEFAULT_TIMEOUT_S,
       note="双臂持续无运动本时长（默认 10s）即判 error——规则自己的判断逻辑："
            "任一关节累计位移超 1° 记一次运动；按判定节奏折算看数（≥2 判）"),
    # 关节归零自动标定（2026-09 用户定调）：开 = 每次关节归零（顶栏手动
    # /joint_zero、任务结束 home_on_stop 自动归零，统一自研 ReturnHome 单
    # 通道）到位后，在后台线程（不阻塞 run 线程/HTTP 受理）立刻把当前双臂
    # 末端位置写为 home 球心（home_judge_ref_pos）——机械位姿绑定，刻意
    # 不进卡片：不是 /run 参数、也不是可搬运的配置（A 机的标定搬到 B 机
    # 是错球心）。读 settings 现行值生效，与 run 发车快照解耦。
    _P("home_judge_auto_calibrate", "bool", "关节归零自动标定", "watcher",
       settings=True, export=False, default=False,
       note="开 = 每次自研关节归零到位后自动重标 home 球心（后台线程、不阻塞"
            "主链路）；关 = 球心只随手动「以当前位姿标定为球心」变化"),
    # judge_frames（判定帧落盘用户开关）已整链移除：判定 prompt 逐判落盘 +
    # 判定行 snap_ts/snap_md5 帧绑定恒开，回看/回放对齐即可溯源；原图取证
    # 仅保留 CEREBELLUM_JUDGE_FRAME_DUMP env 后门。/run 显式带键 → 400
    # （REMOVED_RUN_FIELDS），settings 静默忽略。


    # ── 控制台行为（2026-10-27）──
    # 发车表单是「本机草稿」还是「实时跟随平台默认」——用户现场提的需求：
    # Agent 改了平台设置，页面上却还是旧草稿，得手动刷新才看得到。
    _P("settings_follow_live", "bool", "设置实时联动（草稿跟随平台）", "console",
       settings=True, default=True,
       note="开 = Agent/MCP 改了平台设置，本机草稿立刻跟着变成新值并弹右上角提示；"
            "关 = 本机草稿优先（旧的「记住我上次填的」行为），只弹提示不动你的输入。"
            "生产上下文里改这个多半是想「别让平台动我手里的表单」——关它就是那个意思"),
    # 消息通知（2026-10-27）：用户要求「按类型可关」——现在是 MCP 通知一类，
    # 未来会加更多来源（任务事件、判定、邮箱…），所以从第一天就按类型建键，
    # 而不是一个笼统的「通知总开关」。关掉 = 不弹吐司、不进未读，但**历史照记**
    # （消息中心仍可回溯：静默不等于抹掉痕迹）。
    _P("notify_mcp", "bool", "MCP 通知", "console",
       settings=True, default=True,
       note="Agent 通过 MCP 改平台配置时，右上角弹吐司并在铃铛上累计未读。"
            "关 = 不打扰（历史仍记录，可在消息中心回溯）"),
    _P("notify_style", "enum", "通知样式", "console",
       settings=True, default="follow",
       band=("follow", "light", "dark"),
       note="follow = 跟随平台主题（当前平台只有亮色，即亮色气泡）；light / dark = 固定"),

    _P("camera_preview_fps", "int", "预览帧率上限", "camera_preview",
       settings=True, export=False, default=DEFAULT_CAMERA_PREVIEW_FPS,
       band=CAMERA_PREVIEW_FPS_RANGE, note="三路网页相机预览的帧率上限"),

    # ── 帧环形缓存（look 回看：最近 N 秒三路画面）──
    # 面板改为独立「look」（2026-10-27）：这三个是回看缓存容量参数，跟 Watcher
    # VLM 接入没有关系，塞在 watcher_vlm 面板里 UI 也找不到入口。
    _P("frame_ring_window_s", "float", "回看窗口（秒）", "look", settings=True,
       default=900.0,
       note="look 能回查多久；默认 900 秒=15 分钟。H.264 回看池按码流存（三路合计"
            "约 0.6MB/s），15 分钟 ≈ 540MB，留足余量"),
    _P("frame_ring_hz", "float", "回看采样率（Hz）", "look", settings=True,
       default=30.0,
       note="H.264 回看池存的是收到的每一帧（不抽帧），此项仅影响无 H.264 时的 JPEG "
            "回退池采样节拍"),
    _P("frame_ring_max_mb", "float", "回看缓存上限（MB）", "look", settings=True,
       default=1024.0,
       note="回看池字节上限，默认 1024MB（1G，内存态）；与窗口两个上限先到先管。"
            "H.264 码率下 1G 可存约 25~30 分钟，窗口设 15 分钟时约用 540MB"),

    # ── Watcher VLM 接入（K3）──
    _P("vlm_source", "enum", "判定模型来源", "watcher_vlm", settings=True,
       band=("brain", "independent"), note="Brain 默认模型或独立配置"),
    _P("vlm_base_url", "url", "判定模型地址", "watcher_vlm", settings=True,
       note="Link 判定必需；请求 > 平台默认 > env VLM_WATCHER_BASE_URL 链"),
    _P("vlm_model", "str", "判定模型名", "watcher_vlm", settings=True,
       note="Link 判定必需；链同上（VLM_WATCHER_MODEL）"),
    _P("vlm_api_key", "secret", "判定模型密钥", "watcher_vlm",
       secret=True, export=False, settings=True,
       note="可存为平台默认（只进机密侧文件，权限 0600；读面只回 set+尾号）；"
            "请求级字段永远优先，缺省走 env VLM_WATCHER_API_KEY 兜底"),
    _P("thinking", "bool", "thinking 总开关", "watcher_vlm", settings=True,
       default=None, note="tri-state：None=继承 watcher env 链"),
    _P("thinking_judge", "bool", "判定 lane thinking", "watcher_vlm", settings=True,
       default=None, note="None=继承总开关"),
    # thinking_mid/thinking_long 已随进程内车道退役删除（2026-10）：思考轴只剩
    # judge；Monitor 思考自成一体（monitor_params.thinking/thinking_long）。

    # ── 监视模型接入（Monitor 专属，2026-10 用户定调与判定 vlm_* 解耦：监视
    #    不沿用判定端点，缺配置即 400「不能用」；密钥同判定纪律——不落盘、
    #    不记默认，选 VLM 方案时随卡交付、部署 env 兜底）──
    _P("monitor_vlm_source", "enum", "监视模型来源", "watcher_vlm", settings=True,
       band=("brain", "independent"), note="Brain 默认模型或独立配置"),
    _P("monitor_vlm_base_url", "url", "监视模型地址", "watcher_vlm", settings=True,
       note="Monitor 监视进程专属推理端点；与判定 vlm_* 解耦不回退，"
            "与 monitor_vlm_model 成对给；缺它 monitor=mid_term 即 400"),
    _P("monitor_vlm_model", "str", "监视模型名", "watcher_vlm", settings=True,
       note="与 monitor_vlm_base_url 成对给；请求级覆盖走 monitor_params.vlm_*"),
    _P("monitor_vlm_api_key", "secret", "监视模型密钥", "watcher_vlm",
       secret=True, settings=True, export=False,
       note="可存为平台默认（只进机密侧文件，权限 0600；读面只回 set+尾号）；"
            "请求级字段永远优先，缺省走 env 兜底"),

    # 机密侧清理开关（2026-10-26）：POST /settings 带 clear_secrets=true 时一并
    # 清掉判定/监视模型密钥（机密文件里的值）。不导出、不上表单——它是一次性
    # 控制键，不是可保存的默认。
    _P("clear_secrets", "bool", "清除已保存的模型密钥", "watcher_vlm",
       settings=False, export=False, default=None,
       note="一次性控制键：POST /settings 时带 true 即清空机密侧模型密钥；不落盘、不导出"),

    # Retain saved model fields for older settings clients. Card endpoints use XR Brain.
    _P("llm_base_url", "url", "平台基座模型地址", "watcher_vlm", settings=True,
       note="旧版设置兼容字段。卡片文案使用 XR Brain 默认模型"),
    _P("llm_model", "str", "平台基座模型", "watcher_vlm", settings=True,
       note="旧版设置兼容字段"),
    _P("llm_api_key", "secret", "平台基座模型密钥", "watcher_vlm",
       secret=True, settings=True, export=False, note="旧版设置兼容字段，存于机密侧文件"),

    # ── 任务记忆 ──
    _P("memory", "bool", "附加 K3 记忆", "memory", settings=True,
       default=False, note="旧键：仅作 monitor 缺省映射（开=Link 承接监视中期）"),
    _P("mid_lane", "bool", "中期记忆 lane", "memory", settings=True,
       default=None, note="旧键：开=Link 承接监视中期、关=无监视（车道已退役，"
            "2026-10 起进程内不再跑总结）；与 monitor 显式矛盾=400"),
    _P("long_lane", "bool", "长期记忆 lane", "memory", settings=True,
       default=None, note="旧键：它控制的进程内压缩车道已退役（2026-10），"
            "显式给值不再有效果"),
    _P("mid_term_s", "float", "观察节奏（秒）", "memory", settings=True,
       band=(1.0, 300.0),
       note="多久做一次中期观察（历史名：中期窗口）；与 window_s 解耦——"
            "window_s > mid_term_s 即相邻观察重叠"),
    _P("window_s", "float", "观察窗口（秒）", "memory", settings=True,
       band=(1.0, 300.0),
       note="一次观察看多长的录像（2026-09 复核新增）；独立于观察节奏，"
            "大于节奏即重叠——跨窗口边界的动作至少被完整看到一次"),
    _P("interval_s", "float", "观察节奏（新名）", "memory", settings=False,
       band=(1.0, 300.0),
       note="mid_term_s 的新名字；两者同给时以它为准（/run 参数面，不落盘）"),
    _P("layout", "enum", "观察画面布局", "memory", settings=False,
       band=("grid", "panels"), default="grid",
       note="grid = 前视时间网格 + 三视角细节图（默认）；panels = 历史全拼图"),
    _P("details", "int", "细节图张数", "memory", settings=False,
       band=(0, 10), default=4,
       note="三视角细节拼图张数；时间网格恒有 1 张（layout=grid 时）"),
    _P("history_continuity", "bool", "叙述接续上一段", "memory", settings=False,
       default=False,
       note="true = 每次观察把上一段的叙述带进 prompt（不重复讲、跨窗口状态对得上）；"
            "实测有把上一段动作并进本段的污染风险，故缺省关"),
    _P("long_term_midterms", "int", "长期压缩条数", "memory", settings=True,
       band=(1, 60),
       note="启用 Monitor 长期摘要时，Monitor 每几段叙述压一封 tier=long 汇报"),
    # ── Monitor 监视方案（2026-09，与判定方式正交）：中期记忆唯一棚——
    # 独立监视进程中期观察、产出只走邮件（阶段汇报低等级、监视规则命中
    # 重要件、抄送自己 = watcher 判定上下文）。旧 mid_lane/memory 键按
    # 映射兼容；watcher 进程内记忆车道随 mid_term 全关。
    _P("monitor", "enum", "监视方案", "memory", settings=True,
       band=("none", "mid_term"), default=None,
       note="mid_term = 独立监视进程的中期观察（中期记忆唯一棚）；缺省按判定"
            "方案落地（Link 开、规则/人工关）；Monitor 长期摘要（long_memory_builtin）"
            "依赖它"),
    _P("monitor_params", "json", "监视参数信封", "memory", settings=True,
       note="Monitor 方案参数：mid_term_s|interval_s（观察节奏）/"
            "window_s（观察窗口，可大于节奏=重叠）/layout/details/"
            "mid_frames（历史帧数键，1 fps 折算成秒）/"
            "watch_rules/report_level(1-3)/alert_level(1-3)/alert_cooldown_s/"
            "thinking/thinking_mid/thinking_long（思考自成一体，不回看判定侧）/"
            "vlm_base_url/vlm_model（请求级覆盖，缺省链 = "
            "monitor_vlm_*，不回退判定）；取值带校验在 /run 解析层"),
    # 平台邮件身份（四件套里的「我」）：发件人昵称+通讯地址随每封 Monitor
    # 邮件下发；地址缺省 = 抄送自留走 self 哨兵（本机信箱文件）。
    _P("mail_identity_name", "str", "平台邮件昵称", "brain", settings=True,
       export=False, default="小脑监视",
       note="Monitor 邮件发件人昵称（信封 from_name，双方规范共用）；"
            "本机身份不进卡片（A 机的身份搬到 B 机是错身份）"),
    _P("mail_identity_addr", "url", "平台邮件通讯地址", "brain", settings=True,
       export=False,
       note="Monitor 邮件发件人通讯地址（信封 from_addr，本机收件口 URL）；"
            "留空 = 抄送自留用 self 哨兵地址；不进卡片（机械绑定同归位球心）"),

    # ── 大脑通讯 ──
    # 回邮目标属于调用方（xr-harness 大脑）而不是平台默认。保留注册是为了
    # 兼容 /run 的显式字段与历史回放数据，但绝不进入 settings 或卡片。
    _P("brain_url", "url", "大脑邮箱地址", "brain", settings=False, export=False,
       note="由大脑代码随 /run 自动附带；缺省为空，仅落本地 outbox"),
    _P("brain_id", "str", "大脑实例 ID", "brain", settings=False, export=False,
       note="由大脑代码附带的邮件收件人标识；缺省为空"),
    _P("source", "str", "调用来源", "brain", export=False,
       note="webui/小脑测试平台 vs 大脑/接口 的归因标签"),

    # ── ASR 语音纠偏 ──
    _P("asr_url", "url", "ASR 服务地址", "asr", settings=True,
       note="平台默认（空=未配置）；转发链 X-Cerebellum-ASR-URL > 此默认 > env"),
    _P("asr_enabled", "bool", "语音输入开关", "asr", settings=True,
       note="纯 WebUI 偏好键：服务端不消费，仅浏览器水合"),
    _P("asr_recognize", "bool", "识别为文字", "asr", settings=True,
       default=True,
       note="纯 WebUI 偏好键：开=录完送 ASR 识别出字；关=只留存原始录音"
            "（音频恒随 /asr 落 run 音频档，与识别与否解耦）"),
    _P("asr_streaming", "bool", "流式识别", "asr", settings=True,
       note="旧版客户端路径开关；FunASRNano 识别主路径恒为实时流，兼容保留"),
    _P("asr_delivery_mode", "enum", "音频交付模式", "asr", settings=True,
       band=("realtime", "offline"), default="realtime",
       note="FunASRNano delivery_mode；麦克风默认按媒体时钟实时交付"),
    _P("asr_partial_mode", "enum", "实时草稿模式", "asr", settings=True,
       band=("ed", "ctc", "off"), default="ed",
       note="ED 草稿可读性优先；partial 只上屏，segment_final 才是权威文本"),
    _P("asr_vad_backend", "enum", "服务端 VAD", "asr", settings=True,
       band=("fsmn", "tenvad", "none"), default="fsmn",
       note="FunASRNano 服务端切句后端；FSMN 参数仅在 fsmn 时生效"),
    _P("asr_vad_max_end_silence_time", "int", "FSMN 句末静音", "asr",
       settings=True, band=(0, 10000), default=800, note="毫秒；达到端点后返回 final"),
    _P("asr_vad_max_start_silence_time", "int", "FSMN 起始静音", "asr",
       settings=True, band=(0, 60000), default=3000, note="毫秒；开始说话前允许等待"),
    _P("asr_vad_max_single_segment_time", "int", "FSMN 单段上限", "asr",
       settings=True, band=(0, 300000), default=60000, note="毫秒；服务端单段保护上限"),
    _P("asr_vad_speech_noise_thres", "float", "FSMN 语音噪声阈值", "asr",
       settings=True, band=(0.0, 1.0), default=0.5,
       note="越高越抗噪，过高可能漏掉轻声"),
    _P("asr_vad_sil_to_speech_time_thres", "int", "FSMN 起声确认", "asr",
       settings=True, band=(0, 1000), default=150, note="毫秒"),
    _P("asr_vad_speech_to_sil_time_thres", "int", "FSMN 收声确认", "asr",
       settings=True, band=(0, 1000), default=150, note="毫秒"),
    # 语音「说完自动停录识别」可调参数（2026-08 用户实测反馈重校准后的缺省；
    # 同样是纯 WebUI 偏好键——服务端不消费，浏览器 localStorage 优先）。
    _P("asr_auto_stop_silence_ms", "int", "语音静音收尾时长", "asr",
       settings=True, band=(300, 10000), default=1500,
       note="毫秒；说完静音这么久自动停录识别。旧缺省 1200 提到 1500：阈值放宽后留给句间停顿的余量"),
    _P("asr_auto_stop_min_ms", "int", "语音最短录音时长", "asr",
       settings=True, band=(1000, 30000), default=3000,
       note="毫秒；不足此时长即使静音也不收尾（防一开麦就被环境底噪触发）"),
    _P("asr_auto_stop_rms_threshold", "float", "语音有声灵敏度阈值", "asr",
       settings=True, band=(0.005, 0.5), default=0.045,
       note="帧 RMS≥此值算有声（越小越灵敏）。旧缺省 0.035 会被 AGC 抬过的底噪顶住，导致永远等不到静音"),

    # ── 人工接管 ──
    _P("takeover_replay", "bool", "接管前轨迹回放", "takeover", settings=True,
       default=False, note="第一次按钮进 replay、摇杆 scrub，第二次才正式遥操"),
    _P("takeover_replay_speed_ratio", "float", "回放速度倍率", "takeover",
       settings=True, band=(0.2, 8.0), default=3.0),
    _P("takeover_parallel_reason", "bool", "并行理由输入", "takeover",
       settings=True, default=True,
       note="仅接管回放调整期的并行补录面板入口；交权/弹窗门控与它无关"),
    _P("takeover_reason_required", "bool", "理由必填", "takeover", settings=True,
       default=False,
       note="交权扣门的唯一驱动：true=按接管即弹理由弹窗、非空提交才交权；"
            "false=不弹窗，点接管立即交权"),
    _P("takeover_judge_equivalent", "bool", "接管等效判定", "takeover",
       settings=True, default=False,
       note="true=实体键接管成功时按等效目标状态同记一笔人工判定（等效网页按下"
            "该判定键，事件带 takeover 底稿溯源）；false=接管只是接管，不回看"
            "挂 mistake/complete/error 判定标记"),
    _P("takeover_judge_equivalent_state", "enum", "等效为", "takeover",
       settings=True, band=("complete", "mistake", "error"), default="mistake",
       note="等效目标判定状态；仅接管等效开时生效。目标必须已启用（本 run 判定"
            "方案能力上限 ∩ watcher_states 圈选），未启用时显式请求 400、保存"
            "的冲突默认静默关等效（与 correction 同款合并哲学）"),
    _P("error_reason_required", "bool", "失败理由必填", "takeover", settings=True,
       default=False, note="false=error 确认击直接终局；true=悬停弹窗等非空说明"),
    _P("complete_reason_required", "bool", "完成理由必填", "takeover", settings=True,
       default=False, note="false=complete 确认击直接终局；true=悬停弹窗等非空说明"),
    _P("correction_reason_required", "bool", "纠偏指令必填", "takeover", settings=True,
       default=True,
       note="true=mistake 确认后悬停等纠偏指令；false=不弹窗、确认即记空纠偏"),
    _P("takeover_reason_toast", "bool", "理由吐司展示", "takeover", settings=True,
       default=True, note="历史键（并入 takeover_dialog_toast），清洗兼容保留"),
    _P("takeover_reason_auto_send", "bool", "识别后自动发送", "takeover",
       settings=True, default=True,
       note="历史键（并入 takeover_voice_auto_send），清洗兼容保留"),
    # 接管弹窗（并行补录面板）展示与语音交互偏好：与人工判定 judge_* 三键
    # 解耦——接管与人工判定的弹窗各选各的。纯 WebUI 偏好键——服务端只托管
    # 不消费，浏览器 localStorage 存过的值优先，这里只是新浏览器的水合默认。
    _P("takeover_dialog_toast", "bool", "接管弹窗吐司展示", "takeover",
       settings=True, default=False,
       note="纯 WebUI 偏好键：false=整页暗化弹窗（缺省；与人工判定整页壳同一份"
            "实现）；true=右上角静默浮窗（青）"),
    _P("takeover_voice_auto_begin", "bool", "接管弹窗自动开始识别", "takeover",
       settings=True, default=True,
       note="纯 WebUI 偏好键：弹窗打开即开工 ASR；false=弹窗里手动点麦克风"),
    _P("takeover_voice_auto_send", "bool", "接管识别后自动补录", "takeover",
       settings=True, default=False,
       note="纯 WebUI 偏好键：识别出非空文本即自动补录；空识别不自动发"),
    # 判定弹窗（纠偏/完成/失败）展示与语音交互偏好：纯 WebUI 偏好键——服务端
    # 只托管不消费（与 asr_enabled 同款纪律），浏览器 localStorage 存过的值
    # 优先，这里只是新浏览器的水合默认。
    _P("judge_dialog_toast", "bool", "判定弹窗吐司展示", "watcher",
       settings=True, default=True,
       note="纯 WebUI 偏好键：true=右上角静默浮窗（纠偏黄/完成绿/失败红）；"
            "false=整页暗化弹窗"),
    _P("judge_voice_auto_begin", "bool", "判定弹窗自动开始识别", "watcher",
       settings=True, default=True,
       note="纯 WebUI 偏好键：弹窗打开即开工 ASR；false=弹窗里手动点麦克风"),
    _P("judge_voice_auto_send", "bool", "判定识别后自动发送", "watcher",
       settings=True, default=False,
       note="纯 WebUI 偏好键：识别出非空文本即自动提交；空识别绝不自动终局"),

    # ── 目标 grounding / 录制 ──
    _P("grounding_id", "str", "grounding 文档 ID", "grounding", export=False,
       note="逐任务数据；就绪检查不过 400"),
    _P("grounding_prompt", "str", "grounding 提示词", "grounding", settings=True,
       note="拼进 effective_instruction（合计 ≤1000 字）"),
    _P("grounding_threshold", "float", "grounding 阈值", "grounding",
       settings=True, band=(0.0, 1.0)),
    _P("recording", "bool", "录制数据包", "recording", settings=True,
       default=None, note="数据采集包开关（/data/cerebellum/task_packages/）"),
    _P("recording_mode", "enum", "录制模式", "recording", settings=True, export=False,
       band=("collection", "log"), note="采集录制保存源数据和训练 bag，日志录制保存三视角视频"),
    # 自动上传（用户 2026-09-16 定调）：默认关——只有打开，收尾才把标准 bag
    # 自动入上传队列；关 = 一律人工点「上传」。放在「录制视频」正下方。
    _P("auto_upload", "bool", "自动上传", "recording", settings=True,
       default=False, note="配置自己的云存储后，任务收尾可自动上传标准 bag。未配置时只保存在本地。"),
    # The upload prefix is a site setting and stays out of portable task cards.
    _P("upload_prefix", "str", "上传目标目录", "recording", settings=True,
       export=False,
       note="OSS/STS 桶内目录。留空时使用部署配置中的 prefix。"),
    # 录制空窗口四类开关（2026-09 用户定调）：只在「录制视频」打开时生效——
    # 勾上哪类，收尾包剪集就把该类时间段从录制视频里剪掉（样本/状态/标准
    # bag 的数据面照常全录；已执行·已否定的内容明确不算空窗口，照常录）。
    # 页面层级：录制视频打开才显示这四个子选项（RunForm 只读开关面）。
    _P("record_skip_replay_adjust", "bool", "跳过回放调整", "recording",
       settings=True, default=False,
       note="录制视频时跳过接管回放的 scrub/交接悬停段"),
    _P("record_skip_reason_input", "bool", "跳过理由输入", "recording",
       settings=True, default=False,
       note="录制视频时跳过等接管理由/判定确认弹窗的挂起段"),
    _P("record_skip_pause", "bool", "跳过任务暂停", "recording",
       settings=True, default=False,
       note="录制视频时跳过任务暂停段；暂停期间不计入录制时长"),
    _P("record_skip_vla_wait", "bool", "跳过Action等待", "recording",
       settings=True, default=False,
       note="录制视频时跳过模型传输/推理空等（腿部无移动空闲，排除前三类）"),
])


# ─── 页面任务提交栏布局（WebUI RunForm 五个分区的一一对应声明） ─────────────
# 键的页面归属是 UI 布局事实（如 home_on_stop 的注册表面板是 motion，页面却
# 把它放在「系统设置」折叠面板），注册表 panel 字段不承载——必须在此显式
# 维护，否则 CLI/Agent 只能拿到平铺键面，答不了「页面上现在怎么设的」。
# 改 RunForm 分区时同步本表（tests/test_param_registry.py 钉结构不变量与
# 键 ⊆ 注册表）。settings 分区的组顺序 = 页面组顺序。
PAGE_SECTIONS = [
    ("draft", "任务提交草稿（浏览器表单）", "draft", []),
    ("system-settings", "系统设置", "settings-groups", [
        ("base", "平台运行偏好", ["recording", "recording_mode", "auto_upload", "upload_prefix",
                                   "record_skip_replay_adjust", "record_skip_reason_input",
                                   "record_skip_pause", "record_skip_vla_wait",
                                   "home_on_stop", "home_on_stop_triggers", "home_duration_s"]),
        ("human-judge", "人工判定（弹窗/理由必填/语音交互）", [
            "judge_dialog_toast", "complete_reason_required",
            "error_reason_required", "correction_reason_required",
            "judge_voice_auto_begin", "judge_voice_auto_send"]),
        ("takeover", "接管（回放/理由必填/弹窗语音）", [
            "takeover_replay", "takeover_replay_speed_ratio",
            "takeover_parallel_reason", "takeover_reason_required",
            "takeover_judge_equivalent", "takeover_judge_equivalent_state",
            "takeover_dialog_toast", "takeover_voice_auto_begin",
            "takeover_voice_auto_send", "takeover_reason_toast",
            "takeover_reason_auto_send"]),
        ("voice", "语音（ASR）", [
            "asr_enabled", "asr_recognize", "asr_streaming", "asr_url",
            "asr_delivery_mode", "asr_partial_mode", "asr_vad_backend",
            "asr_vad_max_end_silence_time",
            "asr_vad_max_start_silence_time",
            "asr_vad_max_single_segment_time",
            "asr_vad_speech_noise_thres",
            "asr_vad_sil_to_speech_time_thres",
            "asr_vad_speech_to_sil_time_thres",
            "asr_auto_stop_silence_ms", "asr_auto_stop_min_ms",
            "asr_auto_stop_rms_threshold"]),
        ("grounding", "目标识别（grounding/SAM3）", [
            "grounding_prompt", "grounding_threshold"]),
    ]),
    ("motion", "运动执行方案", "settings-groups", [
        ("exec", "执行方案与动作模型", [
            "execution_scheme", "cycles", "vla_backend", "vla_timeout_s", "rtc",
            "start_teleop"]),
    ]),
    ("watcher", "Watcher 方案", "settings-groups", [
        ("judge", "主判定（方式/状态圈选）", [
            "watcher_scheme", "watcher_type", "watcher_backend",
            "watcher_states", "watcher_params"]),
        ("human", "人工判定（人工/人工辅助连击）", [
            "human_confirm_n"]),
        ("link", "Link 判定", [
            "judge_interval_s", "judge_hz", "thinking_judge",
            "link_confirm_n", "link_confirm_window"]),
        ("correction", "自动纠偏（Link 私有，mistake 触发）", [
            "correction", "mistake_confirm_n", "correction_cycles",
            "max_corrections_per_step"]),
        ("memory", "任务记忆车道（中期/长期）", [
            "monitor", "monitor_params",
            "memory", "mid_lane", "mid_term_s",
            "long_memory_bridge", "long_memory_builtin",
            "long_memory_mode", "long_lane", "long_term_midterms",
            "mail_identity_name", "mail_identity_addr"]),
        ("vlm", "判定模型接入（Link）", [
            "vlm_base_url", "vlm_model", "vlm_api_key", "thinking"]),
        # 监视模型三件套（2026-10 用户定调）：与判定 vlm_* 一一镜像但完全
        # 解耦——监视不沿用判定端点，未配置即 400；密钥同判定纪律不落盘。
        ("monitor_vlm", "监视模型接入（Monitor）", [
            "monitor_vlm_base_url", "monitor_vlm_model", "monitor_vlm_api_key"]),
        ("common", "Watcher 共用设置", [
            "enforce_stop", "human_assist", "judge_initial_frame"]),
        # 「规则兜底」组（用户定调 2026-09）：辅助规则的公共设置集中建制——
        # Link 方案勾选 = 兜底辅助 AI 判定（触发轮换 complete）；规则判定方案
        # 即以本组规则为判定来源（2026-10 增列「无运动判失败」失败规则，仅
        # 规则方案——依赖「失败」判定状态圈选）；人工判定不吃这组（/run 400
        # 教学报错）。未来更多辅助规则在本组同位增列（勾选即启用）。
        ("rules_fallback", "规则兜底（归位判断 / 无运动判失败）", [
            "home_judge", "home_judge_settle_s", "home_judge_tolerance_deg",
            "home_judge_pos_tol_m", "home_judge_auto_calibrate",
            "motion_judge", "motion_judge_timeout_s"]),
    ]),
    ("xr-harness", "XR-Harness 配置", "xr-harness", [
        ("main", "大脑接入", [
            ("auto_launch", "Agent 联动"),
            ("model_base_url", "基座模型 URL"),
            ("model_name", "模型名"),
            ("api_key", "API Key（永不回明文）"),
        ]),
    ]),
    ("system0", "System 0 执行层", "system0", [
        ("main", "执行层", [
            ("selected", "执行层选择"),
            ("gripper_reverse", "夹爪方向反转"),
            ("master_follow", "主从跟随"),
        ]),
    ]),
]

# 浏览器偏好影子（/ui-prefs）白名单：页面现行值=localStorage 优先的纯 WebUI
# 偏好键。浏览器防抖 POST 现行值，平台只托管不消费，Agent 经此读页面真值；
# 未影子的键平台默认即页面值。新增偏好键（web/*/Prefs 式模块）在此登记，
# 清洗类型/取值带直接取相邻注册表声明（test 钉白名单 ⊆ PAGE_SECTIONS ∩
# 注册表）。
UI_PREF_KEYS = (
    "asr_url", "asr_enabled", "asr_recognize", "asr_streaming",
    "asr_delivery_mode", "asr_partial_mode", "asr_vad_backend",
    "asr_vad_max_end_silence_time", "asr_vad_max_start_silence_time",
    "asr_vad_max_single_segment_time", "asr_vad_speech_noise_thres",
    "asr_vad_sil_to_speech_time_thres",
    "asr_vad_speech_to_sil_time_thres",
    "asr_auto_stop_silence_ms", "asr_auto_stop_min_ms",
    "asr_auto_stop_rms_threshold",
    "judge_dialog_toast", "judge_voice_auto_begin", "judge_voice_auto_send",
    "takeover_dialog_toast", "takeover_voice_auto_begin",
    "takeover_voice_auto_send",
)


def page_layout_payload():
    """GET /page-layout 应答：页面分区结构（分组↔键的单一声明源）。settings
    分区每组带键表；xr-harness/system0 分区的字段是（key,label）声明——
    它们的值不在 settings，由 CLI/Agent 走 /xr-harness、/system0 与
    settings.master_follow 各自读口填。"""
    sections = []
    for sec_id, label, kind, groups in PAGE_SECTIONS:
        section = {"id": sec_id, "label": label, "kind": kind}
        if kind == "settings-groups":
            section["groups"] = [
                {"id": gid, "label": glabel, "keys": list(keys)}
                for gid, glabel, keys in groups]
        elif groups:
            section["fields"] = [
                {"key": key, "label": flabel}
                for _gid, _glabel, fields in groups
                for key, flabel in fields]
        sections.append(section)
    return {"ok": True, "sections": sections, "ui_pref_keys": list(UI_PREF_KEYS)}


# ─── 平台级设置（只在「平台设置」页改，**不进 /run 表单**） ────────────────
# /run 表单（RunForm）承载的是「这次任务怎么跑」的逐任务参数；平台级容量/底座
# 配置（回看缓存多大、模型端点在哪）改了不该随每次 /run 重发一遍，也从来不该
# 出现在发车表单里。2026-10-27 前它们只存在于注册表 + /settings，页面无入口，
# 用户当场问「回看缓存在哪里配」——本表就是那个入口的单一声明源：
#   (组 id, 组标题, (键, 控件, 单位/取值带/步长/说明), ...)
# 组 id 一律取 PANEL_LABELS 的键（醒目测试钉住）：面板表是 /params 与卡片导出
# 分组共用的同一张表，组 id 另起一套名字会在 Agent 读 layout 时对不上。
# 控件 = number（数字输入）/ text（文本框）/ password（密钥，只回 set+尾号）。
# 新增平台级设置时在此登记，页面自动出块；tests/test_param_registry.py 钉
# 「键 ⊆ 注册表且 settings=True」。
PLATFORM_SETTINGS_PANELS = (
    ("camera_preview", "相机预览", (
        ("camera_preview_fps", "number", "fps", CAMERA_PREVIEW_FPS_RANGE, 1,
         "默认 30 fps。保存后立即调整网页相机画面。"),
    )),
    ("look", "回看缓存（look / MCP 帧缓存）", (
        ("frame_ring_window_s", "number", "秒", (30, 3600), 30,
         "look 能回查多久。H.264 码流三路合计约 0.7MB/s，15 分钟 ≈ 540MB；"
         "改完立刻生效，不用重启。"),
        ("frame_ring_max_mb", "number", "MB", (64, 8192), 64,
         "池子内存上限（默认 1024=1G）。与时间窗两个上限先到先管——按当前码率"
         "1G 大约能存 24 分钟。"),
        ("frame_ring_hz", "number", "Hz", (0.2, 30), 0.2,
         "只在没有 H.264 码流、回退到 JPEG 帧环时生效的采样节拍；H.264 池存每一帧，"
         "不受它影响。"),
    )),
    # 判定模型（vlm_base_url / vlm_model / vlm_api_key）**刻意不在这里**：
    # 用户定调——那是每个 Watcher 方案自己决定用不用、用了自己填的东西，不是
    # 平台设置。它们照旧随发车表单（RunForm「Watcher 方案 → 判定模型接入」）
    # 与任务卡片走；平台默认密钥通道仍在（服务端 vlm_api_key 机密侧文件），
    # 只是设置页不再开一块来重复它的入口。
    # 控制台行为：这是「这个浏览器/这台控制台怎么跟平台同步」的开关，不是
    # 发车参数，所以放平台设置而不是发车表单。
    ("console", "控制台行为", (
        ("settings_follow_live", "toggle", None, None, None,
         "开 = Agent/MCP 改了平台设置，页面上的表单立刻跟着变成新值（并弹右上角"
         "提示说明改了什么）；关 = 本机草稿优先，平台只发提示、不动你正在填的内容。"),
        ("notify_mcp", "toggle", None, None, None,
         "Agent 通过 MCP 改配置时是否弹吐司/记未读。关掉只是不打扰——历史仍记录，"
         "随时能在铃铛里回溯。"),
        ("notify_style", "choice", None, ("follow", "light", "dark"), None,
         "气泡提示可跟随平台主题，也可固定为亮色或暗色。"),
    )),
)


def platform_settings_payload():
    """平台设置页依赖的键面：分组 + 控件类型 + 取值带（页面只渲染，不硬编码）。"""
    out = []
    for group_id, label, fields in PLATFORM_SETTINGS_PANELS:
        rows = []
        for key, control, unit, band, step, note in fields:
            spec = PARAM_REGISTRY.get(key)
            if spec is None:
                continue  # 声明与注册表漂移时宁可少渲染，也不出空块（测试会钉）
            rows.append({"key": key, "label": spec.label, "kind": spec.kind,
                         "control": control, "secret": bool(spec.secret),
                         "unit": unit,
                         "min": band[0] if band else None,
                         "max": band[1] if band else None,
                         "step": step, "note": note,
                         # choice 控件的候选：tuple band 即候选集
                         "options": (list(band) if band and isinstance(band, tuple) else None),
                         # 注册表默认值：GET /settings 只回**存过**的键，而新键
                         # 第一次上线时没人存过——页面若只看 /settings 会把开关
                         # 画成「关」，与平台实际按默认「开」跑相矛盾。
                         "default": spec.default})
        out.append({"id": group_id, "label": label, "fields": rows})
    return {"ok": True, "groups": out}


# ─── 派生物（单一声明 → 各消费方） ───────────────────────────────────────────
def settings_keys():
    """SETTINGS_KEYS 的派生源：settings=True 的键集。批次二起 settings_store
    改从此处取（手写白名单退役）；迁移前测试双向冻结防漂移。"""
    return frozenset(spec.key for spec in PARAM_REGISTRY.values() if spec.settings)


def export_panels():
    """卡片 groups 的分组结构：按面板聚合 export=True 的键（含标签与
    取值域，前端写回时逐键验型）。instruction 面板的键由卡片 instruction 块
    承载，不进 groups。"""
    panels = {}
    for spec in PARAM_REGISTRY.values():
        if not spec.export:
            continue
        panels.setdefault(spec.panel, {
            "panel": spec.panel, "label": PANEL_LABELS[spec.panel], "params": [],
        })["params"].append(spec.as_payload())
    return list(panels.values())


def registry_payload():
    """/params 端点应答：面板表 + 全量声明（前端表单元数据与导出驱动的权威）。"""
    return {
        "panels": [{"id": pid, "label": label} for pid, label in PANEL_LABELS.items()],
        "params": [spec.as_payload() for spec in PARAM_REGISTRY.values()],
    }


def get_param(key):
    """取单条声明；未注册返回 None（调用方自行决定报错还是忽略）。"""
    return PARAM_REGISTRY.get(key)
