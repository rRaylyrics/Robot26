#!/usr/bin/env python3
'''判定理由（reason）的归一化与兜底。

判定理由是人唯一能追溯「Link 当时凭什么这么判」的字段，而在此之前它只是
`str(v.get("reason", ""))[:160]` 一行：模型漏字段就成了空串（日志那一栏什么都
没有，事后无法复盘）；长理由腰斩在句中且不带省略标记（看起来像模型原话就断在
那里）。实测基线（186 份录制 watcher.log / 6470 条 watcher_judge 行）：

  - 23 条空理由，全部是模型只回了 current_held_object=uncertain 的漏字段轮；
  - 583 条长度正好 160，即被截断（长度 p90 已到 155——截断是常态，不是边界）。

本模块因此保证两件事：

  1. 每条判定的 reason 永非空：模型没给（或只给了占位符）就用它确实回过的
     结构化字段拼一条确定性兜底，并明确标注这是平台补的；
  2. 截断有显式省略标记，上限 240 字符——仍然只留一句话，但不腰斩。

2026-09 用户定调：理由只留这一列文本，不再附带 reason_source / reason_truncated
这类额外字段（「不要多一个字段了」）——来源区分靠措辞本身（兜底句写明「模型未给
判定理由」，闸门改写句自带闸门口径）。

边界纪律：reason 永不被解析回任务语义（见 WATCHER_CONTRACT §4.2），所以本模块
只做文本整形，任何决策路径都不得反向读它。
'''

from output_language import fixed_output_locale

MAX_REASON_CHARS = 240
TRUNCATION_MARK = "…"

# 「给了等于没给」的理由。全等比较，不做子串匹配——"没有看到盘子" 是有效理由，
# "没有" 不是。含四态名：只回一个状态名等于把 state 抄了一遍，不含任何证据。
_PLACEHOLDERS = frozenset({
    "", "-", "--", "---", "?", "？", ".", "。", "/", "n/a", "na", "none", "null",
    "nil", "ok", "okay", "yes", "no", "unknown", "uncertain", "unclear", "tbd",
    "无", "暂无", "没有", "无理由", "无说明", "略", "未知", "不清楚", "同上",
    "complete", "ongoing", "mistake", "error", "incomplete",
    "完成", "进行中", "错误", "纠偏",
})

# 结构化输出字段 → 兜底理由里的中文短标签。顺序即阅读顺序（先看当前，再看过程）。
_FIELD_LABELS = (
    ("current_held_object", "持物", "held object", "把持中の物体"),
    ("named_objects_located", "目标定位", "objects located", "対象の位置"),
    ("outside_target_count", "目标外计数", "count outside destination", "範囲外の個数"),
    ("direct_placement_evidence", "落位证据", "placement evidence", "配置の証拠"),
    ("action_match", "动作匹配", "action match", "動作の一致"),
)


def clean_reason(raw):
    """模型原文 → 单行文本。占位符、空值、非字符串一律返回空串。

    换行/制表符折叠成单空格：判定行是 JSONL，理由里混进换行会让行内多行文本
    在人工阅读与 grep 时都变得不可靠。
    """
    if raw is None or isinstance(raw, (dict, list, tuple, set)):
        return ""
    text = " ".join(str(raw).replace("\r", " ").replace("\n", " ").split())
    if text.strip().lower() in _PLACEHOLDERS:
        return ""
    return text


def field_digest(fields, *, output_locale="zh-CN"):
    """把模型确实回过的结构化字段拼成短摘要（只列回过的，没回的不占字数）。"""
    output_locale = fixed_output_locale(output_locale)
    parts = []
    locale_index = {"en-US": 1, "ja-JP": 2}.get(output_locale, 0)
    for key, *labels in _FIELD_LABELS:
        value = (fields or {}).get(key)
        if value is None or value == "":
            continue
        if isinstance(value, bool):
            value = "true" if value else "false"
        parts.append("%s=%s" % (labels[locale_index], value))
    return (", " if output_locale == "en-US" else "、").join(parts)


def truncate_reason(text, limit=MAX_REASON_CHARS):
    """超长理由裁到 limit 并补省略标记。返回 (text, truncated)。"""
    if limit <= 0 or len(text) <= limit:
        return text, False
    return text[:max(1, limit - len(TRUNCATION_MARK))].rstrip() + TRUNCATION_MARK, True


def fallback_reason(state, fields=None, *, output_locale="zh-CN"):
    """模型没给理由时的确定性兜底：说清「是模型漏了」，并带上它确实回过的字段。

    措辞刻意写明来源——复盘时看到这句就知道要去核对模型输出，而不是以为
    平台吞了理由。
    """
    output_locale = fixed_output_locale(output_locale)
    digest = field_digest(fields, output_locale=output_locale)
    if output_locale == "ja-JP":
        facts = f"返された項目：{digest}。" if digest else "構造化データが返されませんでした。"
        return f"モデルから判定理由が返されませんでした。{facts} {state} として記録しました。"
    if output_locale == "en-US":
        facts = f"Fields returned: {digest}." if digest else "No structured fields were returned."
        return f"The model gave no reason. {facts} Recorded as {state}."
    tail = ("模型只回了：" + digest) if digest else "模型未回任何结构化字段"
    return "模型未给判定理由；%s；平台按 %s 记录，请核对原始判定输出" % (tail, state)


def compose_reason(raw=None, state="ongoing", fields=None, policy=None, error=None,
                   *, output_locale="zh-CN"):
    """判定理由总入口 → text（永非空）。

    error  判定调用失败：本轮根本没判，理由必须说清这一点（它不计票）。
    policy 平台闸门改写了结论：保留闸门自己的措辞（调用方通常已把模型原话
           嵌进 policy 文本里）。
    raw    模型原话；占位符/空 → 走确定性兜底。
    """
    if error:
        output_locale = fixed_output_locale(output_locale)
        detail = clean_reason(error) or "unknown"
        if output_locale == "en-US":
            return truncate_reason(f"Judgment model request failed ({detail}). No vote was counted.")[0]
        if output_locale == "ja-JP":
            return truncate_reason(f"判定モデルへのリクエストが失敗しました（{detail}）。今回の結果は集計に含めません。")[0]
        return truncate_reason("VLM error: %s；本轮判定调用失败，不计票" % detail)[0]
    if policy:
        return truncate_reason(policy)[0]
    text = clean_reason(raw)
    if text:
        return truncate_reason(text)[0]
    return truncate_reason(fallback_reason(state, fields, output_locale=output_locale))[0]
