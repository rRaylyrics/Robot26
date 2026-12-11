"""Judge the whole subtask using its starting and latest camera views."""

from dataclasses import dataclass

from .observations import CAMERA_NAMES, encode_context, read_json_object
from .qwen_vision import LabeledImage, QwenError


JUDGE_PROMPT = """你是 EX001 的独立视觉验收器。每张图前一条文字标注了它的来源。before 是当前子任务第一块动作发送前的画面，after 是本次验收的最新画面。
对照两组画面，按给定的 success_condition 判断整个子任务的结果。综合可用的正面及左右腕视角。仅凭夹爪闭合无法确认物体已被抓稳。
complete：最新画面证明所有完成条件均已满足。
running：画面表明任务仍在推进，部分完成条件尚未满足。
failed：最新画面有明确的失败证据，例如抓空、掉落、抓错对象或偏离目标。
uncertain：遮挡、缺少必要视角或画面证据不足以区分上述状态。
只返回 JSON：{"status":"complete|running|failed|uncertain","reason":"简述前后的物理变化及依据",
"evidence":["after.front","after.left_wrist"]}。
evidence 只能引用图前标签中的相机来源名。complete、running 和 failed 至少引用一路 after 相机画面。
看不清可以用空数组。不要提出新指令或子任务。"""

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
    probabilities: dict[str, float] | None = None
    input_frames: tuple[LabeledImage, ...] = ()


def judge_subtask(client, subtask, start, latest):
    if not start.images or not latest.images:
        return Judgment("uncertain", "子任务起点或最新观测缺少可读的相机画面。")

    snapshots = []
    images = []
    sources = set()
    for role, phase, observation in (("before", "子任务开始时", start), ("after", "最新画面", latest)):
        snapshots.append({"role": role, "observation_number": observation.number})
        for camera, (mime_type, data) in observation.images.items():
            source = f"{role}.{camera}"
            label = f"{source} · {phase} · {CAMERA_NAMES[camera]}"
            images.append(LabeledImage(label, mime_type, data))
            sources.add(source)
    context = {"instruction": subtask.instruction, "success_condition": subtask.success_condition,
               "observations": snapshots}
    response = client.complete(encode_context(context), images, system_prompt=JUDGE_PROMPT)
    result = read_json_object(response.text)
    status, reason, evidence = result.get("status"), result.get("reason"), result.get("evidence")
    if (not isinstance(status, str) or status not in STATUSES or not isinstance(reason, str)
            or not reason.strip() or not isinstance(evidence, list)):
        raise QwenError("验收结果必须包含有效的 status、reason 和 evidence。")
    valid_sources = all(isinstance(item, str) and item in sources for item in evidence)
    if not valid_sources or (status != "uncertain" and not any(item.startswith("after.") for item in evidence)):
        return Judgment("uncertain", "千问没有提供可用的最新画面证据，暂无法确认。", (), response.elapsed_seconds)
    return Judgment(status, reason.strip(), tuple(evidence), response.elapsed_seconds)
