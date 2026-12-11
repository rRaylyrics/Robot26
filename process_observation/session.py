"""Coordinate asynchronous planning and judgment and gate the synchronous motion stream."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
import json
from uuid import uuid4

from process_prediction.hold import hold_prediction
from run_log import record_event, save_judgment_frames

from .decision import DecisionBackend, fast_judge_subtask
from .judge import STATUSES, judge_subtask
from .observations import ARMS, Observation
from .qwen_vision import QwenError
from .subtask import FailedSubtask, SubtaskPlanner


MAX_CONSECUTIVE_FAST_RUNNING = 3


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
    def __init__(self, client=None, *, decision_backend: DecisionBackend | None = None, jev_judge=None):
        self.session_id = uuid4().hex
        self.planner = SubtaskPlanner(client)
        self.decision_backend = decision_backend
        self.jev_judge = jev_judge
        self.judge_backend = "jev" if jev_judge is not None else "qwen"
        self.consecutive_fast_running = 0
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="observation")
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
        self.judged_observation = 0
        self.last_grippers = None
        self.hold_block = None

    def close(self):
        self.worker.shutdown(wait=False, cancel_futures=True)

    def record(self, event, **fields):
        record_event(event, session_id=self.session_id, phase=self.phase,
                     generation=self.generation, observation=self.observation_number,
                     latest_motion=self.sent_motion, **fields)

    def observe(self, payload):
        self.payload = payload
        self.observation_number += 1
        self.observation = Observation.from_payload(payload, self.observation_number)
        self.record("observation_received", camera_views=list(self.observation.images),
                    measured_arms={
                        arm: {key: self.observation.state[arm][key]
                              for key in ("position", "rotation_rpy", "gripper")}
                        for arm in ARMS
                    } if self.observation.has_measured_arms() else None)
        if self.original_instruction is None:
            self.original_instruction = payload["instruction"]
            self.remaining_instruction = self.original_instruction
            self.start_plan()
        elif self.original_instruction != payload["instruction"]:
            raise QwenError("Client 的初始任务发生变化，请重新建立推理连接。")

        self.poll()
        if self.phase == "running":
            if self.subtask_start is None:
                ready = (self.jev_judge.start_ready(self.observation) if self.jev_judge is not None
                         else bool(self.observation.images))
                if not ready:
                    self.record("subtask_waiting_for_start_image", backend=self.judge_backend)
                    return None
            return Motion(self.generation, self.subtask.instruction)
        return None

    def start_plan(self, *, failure=None):
        self.phase = "planning"
        self.generation += 1
        self.record("subtask_plan_started", initial_task=self.original_instruction,
                    remaining_task=self.remaining_instruction,
                    failed_motion=failure.judged_motion if failure is not None else None)
        self.plan_job = self.worker.submit(
            self.planner.propose, self.payload, self.remaining_instruction, failure=failure
        )

    def start_judge_if_ready(self):
        if self.phase not in ("running", "confirming") or self.judge_job is not None:
            return
        start = self.subtask_start
        latest = self.observation
        if start is None or latest is None:
            return
        if self.phase == "running" and self.sent_motion <= self.judged_motion:
            return
        if latest.number <= max(self.last_motion_input_number, self.judged_observation):
            return
        pair = SubtaskObservations(self.sent_motion, start, latest)
        self.judged_motion = pair.number
        self.judged_observation = latest.number
        fast = self.jev_judge is None and self.decision_backend is not None and self.phase == "running"
        self.record("subtask_judgment_started", instruction=self.subtask.instruction,
                    judged_motion=pair.number, backend="fast" if fast else self.judge_backend,
                    before_observation=start.number, after_observation=latest.number)
        if fast:
            job = self.worker.submit(fast_judge_subtask, self.decision_backend, self.subtask, start, latest)
        else:
            job = self.worker.submit(self.judge, self.subtask, pair)
        self.judge_job = (pair, job, fast)

    def judge(self, subtask, pair):
        if self.jev_judge is not None:
            return self.jev_judge(subtask, pair.start, pair.latest)
        return judge_subtask(self.planner.vision_client(), subtask, pair.start, pair.latest)

    def qwen_result(self, job, stage):
        try:
            return job.result()
        except QwenError as error:
            self.record("qwen_error", stage=stage, reason=str(error))
            raise

    def poll(self):
        if self.plan_job is not None and self.plan_job.done():
            self.subtask = self.qwen_result(self.plan_job, "planning")
            self.plan_job = None
            self.phase = "running"
            self.subtask_start = None
            self.record("subtask_plan", **asdict(self.subtask))
        if self.judge_job is not None:
            pair, job, fast = self.judge_job
            if job.done():
                self.judge_job = None
                if fast:
                    self.apply_fast_judgment(pair, job.result())
                elif self.jev_judge is not None:
                    self.apply_judgment(pair, job.result())
                else:
                    self.apply_judgment(pair, self.qwen_result(job, "judgment"))
        self.start_judge_if_ready()

    def start_confirmation(self, pair, status, **fields):
        if self.phase != "confirming":
            self.phase = "confirming"
            self.generation += 1
        self.record("subtask_recheck", status=status, judged_motion=pair.number, **fields)

    def apply_fast_judgment(self, pair, judgment):
        self.record("subtask_fast_judgment", judged_motion=pair.number,
                    before_observation=pair.start.number, after_observation=pair.latest.number,
                    stale=pair.number != self.sent_motion, **asdict(judgment))
        if judgment.status == "running":
            self.consecutive_fast_running += 1
            if self.consecutive_fast_running < MAX_CONSECUTIVE_FAST_RUNNING:
                return
        self.start_confirmation(pair, judgment.status, source="fast")

    def apply_judgment(self, pair, judgment):
        self.consecutive_fast_running = 0
        stale = pair.number != self.sent_motion
        record = {
            "status": judgment.status, "label": STATUSES[judgment.status],
            "backend": self.judge_backend,
            "instruction": self.subtask.instruction, "success_condition": self.subtask.success_condition,
            "before_observation": pair.start.number, "after_observation": pair.latest.number,
            "judged_motion": pair.number,
            "reason": judgment.reason, "evidence": judgment.evidence,
            "elapsed_seconds": (round(judgment.elapsed_seconds, 3)
                                if judgment.elapsed_seconds is not None else None),
        }
        if judgment.probabilities is not None:
            record["probabilities"] = judgment.probabilities
        if judgment.input_frames:
            record["image_sources"] = [frame.label for frame in judgment.input_frames]
        print(json.dumps({"event": "subtask_judgment", **record, "latest_motion": self.sent_motion},
                         ensure_ascii=False), flush=True)
        if judgment.input_frames or (self.judge_backend == "qwen" and judgment.status in ("complete", "failed")):
            record["frames"] = save_judgment_frames(
                self.session_id, judgment.status, pair.start, pair.latest, input_frames=judgment.input_frames,
            )
        self.record("subtask_judgment", **record, stale=stale)
        if judgment.status == "running":
            self.phase = "running"
            return
        if judgment.status == "uncertain" or stale:
            # Pause motion and wait for newer evidence, even if the motion count stays the same.
            self.start_confirmation(pair, judgment.status)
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
            judgment_inputs=judgment.input_frames,
        ))

    def allows(self, motion):
        self.poll()
        if self.judge_job is not None:
            pair, _, fast = self.judge_job
            if fast and self.sent_motion > pair.number:
                return False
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
            try:
                self.hold_block = hold_prediction(embodiment, self.observation.state, self.last_grippers)
            except ValueError as error:
                self.record("hold_action_invalid", embodiment=embodiment, reason=str(error))
                raise
        return self.hold_block
