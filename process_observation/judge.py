"""Judge the current subtask using before-action and after-action observations."""

from dataclasses import dataclass

from .observations import ARMS, encode_context, read_json_object
from .qwen_vision import QwenError


JUDGE_PROMPT = """你是 EX001 的独立视觉验收器。用动作前后实际的相机画面和双臂末端、夹爪实测状态判断当前子任务。
只按给定的 success_condition 判断。指令、动作块已返回以及夹爪闭合本身都不能证明已经抓稳或完成。
complete：动作后证据证明所有完成条件均已满足。
running：动作后证据表明有进展，但完成条件尚未全部满足。
failed：动作后明确看见失败，例如抓空、掉落、抓错对象或偏离目标。
uncertain：画面遮挡、观测缺失或无法从证据区分上述状态。
只返回 JSON：{"status":"complete|running|failed|uncertain","reason":"简述前后的物理变化及依据",
"evidence":["after.front","after.left_wrist"]}。
evidence 只能使用输入中列出的实际来源名。complete 至少引用一路 after 相机画面。
running 和 failed 至少引用一个 after 来源。看不清可以用空数组。不要提出新指令或子任务。"""

STATUSES = {
    "complete": "已完成",
    "running": "推进中",
    "failed": "失败",
    "uncertain": "看不清",
}


@dataclass(frozen=True)
class Judgment:
    status: str
    reason: str
    evidence: tuple[str, ...] = ()
    elapsed_seconds: float | None = None


def judge_subtask(client, subtask, before, after):
    if not before.images or not after.images:
        return Judgment("uncertain", "动作前或动作后缺少可读的相机画面。")
    if not before.has_measured_arms() or not after.has_measured_arms():
        return Judgment("uncertain", "动作前或动作后缺少有效的双臂实测状态。")

    snapshots = []
    images = []
    sources = set()
    after_cameras = set()
    for role, observation in (("before", before), ("after", after)):
        labels = [f"{role}.{view}" for view in observation.images]
        snapshots.append({"role": role, "observation_number": observation.number,
                          "measured_state": observation.state, "image_order": labels})
        images.extend(observation.images.values())
        sources.update(labels)
        sources.update(f"{role}.{arm}" for arm in ARMS)
        if role == "after":
            after_cameras.update(labels)
    context = {"instruction": subtask.instruction, "success_condition": subtask.success_condition,
               "observations": snapshots, "available_evidence": sorted(sources)}
    response = client.complete(encode_context(context), images, system_prompt=JUDGE_PROMPT)
    result = read_json_object(response.text)
    status, reason, evidence = result.get("status"), result.get("reason"), result.get("evidence")
    if (not isinstance(status, str) or status not in STATUSES or not isinstance(reason, str)
            or not reason.strip() or not isinstance(evidence, list)):
        raise QwenError("验收结果必须包含有效的 status、reason 和 evidence。")
    valid_sources = all(isinstance(item, str) and item in sources for item in evidence)
    required = after_cameras if status == "complete" else {name for name in sources if name.startswith("after.")}
    if not valid_sources or (status != "uncertain" and not required.intersection(evidence)):
        return Judgment("uncertain", "千问没有提供可用的动作后证据，暂无法确认。", (), response.elapsed_seconds)
    return Judgment(status, reason.strip(), tuple(evidence), response.elapsed_seconds)
