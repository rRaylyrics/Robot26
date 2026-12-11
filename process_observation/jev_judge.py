"""Run a local Jev judgment on the two Harness observation snapshots."""

from io import BytesIO
from time import perf_counter

from PIL import Image, ImageDraw, ImageFont

from .judge import STATUSES, Judgment
from .qwen_vision import LabeledImage


CAMERAS = ("front", "left_wrist", "right_wrist")


def read_camera_frame(observation, phase, camera):
    frame = observation.images.get(camera)
    if frame is None:
        raise ValueError(f"缺少相机画面 {phase}.{camera}")
    try:
        with Image.open(BytesIO(frame[1])) as source:
            return source.convert("RGB")
    except (OSError, ValueError, Image.DecompressionBombError) as error:
        raise ValueError(f"无法读取相机画面 {phase}.{camera}") from error


def join_wrist_views(left, right):
    for image in (left, right):
        image.thumbnail((640, 640), Image.Resampling.LANCZOS)
    width = max(left.width, right.width)
    header_height = 28
    gap = 4
    combined = Image.new("RGB", (2 * width + gap, header_height + max(left.height, right.height)), "#202020")
    draw = ImageDraw.Draw(combined)
    font = ImageFont.load_default(size=18)
    for x, label, image in ((0, "Left wrist", left), (width + gap, "Right wrist", right)):
        draw.text((x + 6, 3), label, fill="white", font=font)
        combined.paste(image, (x + (width - image.width) // 2, header_height))
    return combined


def jev_judgment_images(start, latest):
    inputs = {}
    for phase, observation in (("before", start), ("after", latest)):
        front, left, right = (read_camera_frame(observation, phase, camera) for camera in CAMERAS)
        inputs[f"{phase}.front"] = front
        inputs[f"{phase}.wrists"] = join_wrist_views(left, right)
    return inputs


def judge_jev_subtask(vision, subtask, start, latest):
    started_at = perf_counter()
    try:
        inputs = jev_judgment_images(start, latest)
    except ValueError as error:
        return Judgment("uncertain", str(error), elapsed_seconds=perf_counter() - started_at)

    image_labels = tuple(
        f"{view} (left panel: left_wrist, right panel: right_wrist)" if view.endswith(".wrists") else view
        for view in inputs
    )
    result = vision.decide(
        list(inputs.values()), task=subtask.instruction,
        success_condition=subtask.success_condition, image_labels=image_labels,
    )
    elapsed = perf_counter() - started_at
    frames = []
    for view, image in inputs.items():
        with BytesIO() as buffer:
            image.save(buffer, format="PNG", compress_level=1)
            frames.append(LabeledImage(view, "image/png", buffer.getvalue()))
    status = result["status"]
    reason = f"本地 Jev 判定为{STATUSES[status]}。本次完成条件为「{subtask.success_condition}」。"
    return Judgment(status, reason, elapsed_seconds=elapsed, probabilities=result["probabilities"],
                    input_frames=tuple(frames))


class JevJudge:
    def __init__(self, vision):
        self.vision = vision

    @staticmethod
    def start_ready(observation):
        try:
            for camera in CAMERAS:
                read_camera_frame(observation, "before", camera)
        except ValueError:
            return False
        return True

    def __call__(self, subtask, start, latest):
        return judge_jev_subtask(self.vision, subtask, start, latest)
