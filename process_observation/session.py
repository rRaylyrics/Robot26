"""Coordinate asynchronous Qwen work and gate the synchronous motion stream."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json

from process_prediction.hold import hold_prediction

from .judge import STATUSES, judge_subtask
from .observations import ARMS, Observation
from .qwen_vision import QwenError
from .subtask import FailedSubtask, SubtaskPlanner


class ObservationSessionEnded(Exception):
    def __init__(self, status):
        super().__init__(status)
        self.status = status


@dataclass(frozen=True)
class Motion:
    generation: int
    instruction: str


@dataclass(frozen=True)
class SubtaskObservations:
    number: int
    start: Observation
    latest: Observation


class ObservationSession:
    def __init__(self, client=None):
        self.planner = SubtaskPlanner(client)
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="qwen")
        self.plan_job = None
        self.judge_job = None
        self.phase = "planning"
        self.generation = 0
        self.subtask = None
        self.original_instruction = None
        self.remaining_instruction = None
        self.payload = None
        self.observation = None
        self.observation_number = 0
        self.sent_motion = 0
        self.subtask_start = None
        self.last_motion_input_number = 0
        self.judged_motion = 0
        self.last_grippers = None
        self.hold_block = None

    def close(self):
        self.worker.shutdown(wait=False, cancel_futures=True)

    def observe(self, payload):
        self.payload = payload
        self.observation_number += 1
        self.observation = Observation.from_payload(payload, self.observation_number)
        if self.original_instruction is None:
            self.original_instruction = payload["instruction"]
            self.remaining_instruction = self.original_instruction
            self.start_plan()
        elif self.original_instruction != payload["instruction"]:
            raise QwenError("Client 的初始任务发生变化，请重新建立推理连接。")

        self.poll()
        if self.phase == "running":
            return Motion(self.generation, self.subtask.instruction)
        return None

    def start_plan(self, *, failure=None):
        self.phase = "planning"
        self.generation += 1
        self.plan_job = self.worker.submit(
            self.planner.propose, self.payload, self.remaining_instruction, failure=failure
        )

    def start_judge_if_ready(self):
        if self.phase not in ("running", "confirming") or self.judge_job is not None:
            return
        start = self.subtask_start
        latest = self.observation
        if start is None or latest is None or self.sent_motion <= self.judged_motion:
            return
        if latest.number <= self.last_motion_input_number:
            return
        pair = SubtaskObservations(self.sent_motion, start, latest)
        self.judged_motion = pair.number
        self.judge_job = (pair, self.worker.submit(self.judge, self.subtask, pair))

    def judge(self, subtask, pair):
        return judge_subtask(self.planner.vision_client(), subtask, pair.start, pair.latest)

    def poll(self):
        if self.plan_job is not None and self.plan_job.done():
            self.subtask = self.plan_job.result()
            self.plan_job = None
            self.phase = "running"
            self.subtask_start = None
        if self.judge_job is not None:
            pair, job = self.judge_job
            if job.done():
                self.judge_job = None
                self.apply_judgment(pair, job.result())
        self.start_judge_if_ready()

    def apply_judgment(self, pair, judgment):
        stale = pair.number != self.sent_motion
        record = {
            "event": "subtask_judgment", "status": judgment.status, "label": STATUSES[judgment.status],
            "instruction": self.subtask.instruction, "success_condition": self.subtask.success_condition,
            "before_observation": pair.start.number, "after_observation": pair.latest.number,
            "judged_motion": pair.number, "latest_motion": self.sent_motion,
            "reason": judgment.reason, "evidence": judgment.evidence,
            "elapsed_seconds": (round(judgment.elapsed_seconds, 3)
                                if judgment.elapsed_seconds is not None else None),
        }
        print(json.dumps(record, ensure_ascii=False), flush=True)
        if judgment.status == "running":
            self.phase = "running"
            return
        if judgment.status == "uncertain":
            raise ObservationSessionEnded("uncertain")

        if stale:
            # Newer motion was already sent, so verify its resulting observation
            # before acting on the older completion or failure decision.
            self.phase = "confirming"
            self.generation += 1
            return

        if judgment.status == "complete":
            self.remaining_instruction = self.subtask.remainder
            if not self.remaining_instruction:
                raise ObservationSessionEnded("complete")
            self.start_plan()
            return

        self.start_plan(failure=FailedSubtask(
            instruction=self.subtask.instruction,
            reason=judgment.reason,
            evidence=judgment.evidence,
            judged_motion=pair.number,
            before=pair.start,
            after=pair.latest,
            latest_observation=self.observation.number,
        ))

    def allows(self, motion):
        self.poll()
        return self.phase == "running" and motion.generation == self.generation

    def action_sent(self, reply):
        if self.subtask_start is None:
            self.subtask_start = self.observation
        self.last_motion_input_number = self.observation_number
        self.sent_motion += 1
        self.last_grippers = {arm: reply["actions"][arm]["gripper"][-1] for arm in ARMS}
        self.hold_block = None

    def hold(self, embodiment):
        if self.hold_block is None:
            if not self.observation.has_measured_arms():
                raise ObservationSessionEnded("hold_state_invalid")
            self.hold_block = hold_prediction(embodiment, self.observation.state, self.last_grippers)
        return self.hold_block
