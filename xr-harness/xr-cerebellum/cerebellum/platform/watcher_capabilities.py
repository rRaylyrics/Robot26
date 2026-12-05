"""标准 Watcher 原子观测能力。

任务预设只描述判断规则（prompt）；取帧、贴时间/角色标签、首帧与过程记忆由
平台固定能力提供。预设通过 ``$current_frames`` / ``$initial_frame`` /
``$process_memory`` / ``$image_layout`` 占位符引用它们，因此卡片跨机导入时只需
带 prompt，不会把摄像头实现复制成一份容易漂移的业务代码。
"""

from __future__ import annotations

ATOMIC_CAPABILITIES = {
    "current_frames": {
        "id": "watcher.current_frames.v1",
        "placeholder": "$current_frames",
        "streams": ["front", "left", "right"],
        "description": "同步获取三路当前画面，并在图像内标注 CURRENT/NOW 与采集时间",
    },
    "initial_frame": {
        "id": "watcher.initial_frame.v1",
        "placeholder": "$initial_frame",
        "streams": ["front"],
        "description": "任务开始时冻结首帧，作为 INITIAL/HISTORY 参考（可按任务开关关闭）",
    },
    "process_memory": {
        "id": "watcher.process_memory.v1",
        "placeholder": "$process_memory",
        "streams": [],
        "description": "注入中期/长期过程记忆，避免单帧无法判断历史动作",
    },
    "image_layout": {
        "id": "watcher.image_layout.v1",
        "placeholder": "$image_layout",
        "streams": ["front", "left", "right"],
        "description": "根据首帧是否启用动态说明本次 prompt 实际收到的图像顺序",
    },
}


def capability_manifest() -> dict:
    """返回可安全放进 API/任务卡片的不可变能力清单。"""
    return {name: dict(spec) for name, spec in ATOMIC_CAPABILITIES.items()}


def default_task_capabilities() -> list[str]:
    """出厂 Link 预设默认启用的原子能力 ID。"""
    return [spec["id"] for spec in ATOMIC_CAPABILITIES.values()]
