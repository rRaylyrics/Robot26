"""One control resource, bounded streams, and explicit action ownership."""
import asyncio
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from itertools import accumulate
import hashlib
import math
import logging
import sqlite3
import time
import uuid

import grpc
from jsonschema import Draft202012Validator

from .declarations import register_capabilities
from .read_capacity import ReadCapacity
from .operation_journal import Journal, receipt_snapshot

from .model import (ActionAckLedger, ActionCancelled, ActionFailed, ActionSuperseded,
                    ActionContext, EnvBackend, MotionBackend, RapError, StateBackend,
                    capability_key, dictionary, struct, target_refs, validate_devices)
from .protocol import rap_pb2 as pb


@dataclass
class Execution:
    status: pb.OperationStatus
    context: ActionContext
    accepted_at: float = 0.0
    digest: object = field(default_factory=hashlib.sha256)
    input_complete: bool = False
    cancel_requested: bool = False
    failure: str = ""
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    done: asyncio.Event = field(default_factory=asyncio.Event)
    feedback: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=16))
    input_timeout: float = 2.0
    rtc: bool = False
    rtc_dense: bool = False
    rtc_stream_id: str = ""
    rtc_row_boundaries: tuple[int, ...] = ()
    rtc_timebase: tuple[float, int] | None = None
    checkpoint: asyncio.Task | None = None
    checkpoint_at: float = float("-inf")


class Runtime:
    def __init__(self, capabilities, motion: MotionBackend, state: StateBackend,
                 *, devices, runtime_id="rap", history_limit=256, env: EnvBackend | None = None, io_providers=(), read_only=False,
                 contract_registry=None, verification_reports=(), describe_channels=None,
                 describe_channels_managed=(), read_capacity=None, operation_journal=None):
        self.read_capacity = read_capacity or ReadCapacity.resolve()
        self.read_generation = 0
        self.boot_id = uuid.uuid4().hex
        self.journal = Journal(operation_journal, runtime_id, self.boot_id) if operation_journal else None
        self.read_only = read_only
        self.contract_registry = contract_registry
        self.verification_reports = tuple(verification_reports)
        self.io_providers, self.io = list(io_providers), None
        for provider in getattr(motion, 'io_providers', ()):
            if provider not in self.io_providers:
                self.io_providers.append(provider)
        self.devices = validate_devices(devices, capabilities)
        resources = set(self.devices) | {r.key for r in getattr(motion, 'resources', ())}
        self.capabilities = register_capabilities(self.devices, capabilities, resources=resources)
        managed = () if describe_channels_managed is None else tuple(dict.fromkeys(describe_channels_managed))
        if any(not isinstance(key, str) or not key for key in managed):
            raise ValueError("describe_channels_managed entries must be non-empty capability keys")
        if describe_channels is not None and not callable(describe_channels):
            raise TypeError("describe_channels must be callable")
        if describe_channels is None:
            if managed:
                raise ValueError("describe_channels_managed requires describe_channels")
        elif not managed:
            raise ValueError("describe_channels requires describe_channels_managed")
        self.describe_channels = describe_channels
        self.describe_channels_managed = frozenset(managed)
        self.motion, self.state, self.runtime_id = motion, state, runtime_id
        self.env = env
        self.env_busy = False
        self.recording_task = None
        self.history_limit = history_limit
        self.actions: OrderedDict[str, Execution] = OrderedDict()
        self.active: Execution | None = None
        self.stopping = 0
        self.stop_lock = asyncio.Lock()
        self.closing = False
        self.control_error = ""
        # Media-only diagnostic. Never merged into control_error: a failing
        # channel cache must not mark motion/control offline.
        self.channel_snapshot_error = ""
        self.read_slots = asyncio.Semaphore(self.read_capacity.native_workers)

    def select_targets(self, targets, *, exact=False):
        if not targets:
            return list(self.capabilities)
        selected = []
        for target in targets:
            if not target.instance_id or (exact and not target.capability):
                raise RapError(grpc.StatusCode.INVALID_ARGUMENT, "target requires instance_id and capability")
            matches = [key for key, cap in self.capabilities.items()
                       if cap.instance_id == target.instance_id
                       and (not target.capability or cap.capability == target.capability)]
            if not matches:
                raise RapError(grpc.StatusCode.NOT_FOUND, f"unknown target: {capability_key(target)}")
            if set(selected).intersection(matches):
                raise RapError(grpc.StatusCode.INVALID_ARGUMENT, "duplicate or overlapping targets")
            selected.extend(matches)
        return selected

    async def status(self, targets=()):
        selected = self.select_targets(targets)
        values = ({key: ("unavailable", "environment reset in progress") for key in self.capabilities}
                  if self.env_busy else self.state.status() if getattr(self.state, 'status_cache_only', False) is True
                  else await self._read_backend(self.state.status))
        statuses = [pb.CapabilityStatus(instance_id=cap.instance_id, capability=cap.capability,
                    availability=values.get(key, ("unavailable", "no status"))[0],
                    reason=values.get(key, ("unavailable", "no status"))[1])
                    for key, cap in self.capabilities.items()]
        for status in statuses:
            if self.control_error and self.capabilities[capability_key(status)].definition.kind == "action":
                status.availability, status.reason = "unavailable", self.control_error
        return pb.RuntimeStatus(
            healthy=not (self.control_error or self.env_busy or self.closing)
                    and all(s.availability == "available" for s in statuses),
            busy=self.active is not None or bool(self.stopping) or self.env_busy or self.closing,
            capabilities=[s for s in statuses if capability_key(s) in selected],
            control_error=self.control_error)

    def describe_channel_snapshot(self):
        """Read the optional dynamic Channel snapshot once for one Describe.

        The callback is a pure get-latest/cache-health read: no SDK, render,
        step or network work. ``None`` keeps the adapter's static channels. A
        mapping is authoritative for every managed key: omitted managed keys
        mean no channel. Invalid output or a callback failure withdraws all
        managed channels and records the reason on ``channel_snapshot_error``;
        it never changes RuntimeStatus health or ``control_error``, so a media
        cache fault cannot mark motion/control offline.
        """
        if self.describe_channels is None:
            self.channel_snapshot_error = ""
            return None, ""
        try:
            value = self.describe_channels()
            if value is None:
                self.channel_snapshot_error = ""
                return None, ""
            if not isinstance(value, Mapping):
                raise ValueError("channel snapshot must be a mapping or None")
            extra = next(iter(set(value).difference(self.describe_channels_managed)), None)
            if extra is not None:
                raise ValueError(f"channel snapshot contains unmanaged key: {extra!r}")
            snapshot = {}
            for key in sorted(self.describe_channels_managed):
                channels = value.get(key, ())
                if not isinstance(channels, (list, tuple)):
                    raise ValueError(f"{key}: channels must be a list of rap.v3.Channel")
                copied = []
                for channel in channels:
                    if not isinstance(channel, pb.Channel):
                        raise ValueError(f"{key}: channel must be rap.v3.Channel")
                    if not channel.transport.strip():
                        raise ValueError(f"{key}: channel transport is required")
                    item = pb.Channel()
                    item.CopyFrom(channel)
                    copied.append(item)
                snapshot[key] = copied
            self.channel_snapshot_error = ""
            return snapshot, ""
        except Exception as exc:
            error = f"dynamic channel snapshot failed: {type(exc).__name__}: {exc}"
            self.channel_snapshot_error = error
            return {}, error

    @staticmethod
    def _env_state(value, *, include_score=False):
        value = dict(value)
        episode_id = value.pop("episode_id", "")
        if not isinstance(episode_id, str) or not episode_id:
            raise RapError(grpc.StatusCode.UNAVAILABLE, "environment snapshot requires episode_id")
        score = value.pop("score", None)
        recording = value.pop("recording", None)
        response = pb.EnvState(episode_id=episode_id, state=struct(value))
        if include_score:
            if not isinstance(score, dict) or score.get("episode_id") != episode_id:
                raise RapError(grpc.StatusCode.UNAVAILABLE, "score must belong to the snapshot episode")
            response.score.CopyFrom(struct(score))
        if recording is not None:
            response.recording.CopyFrom(struct(recording))
        return response

    async def env_state(self, include_score=False):
        if self.env_busy or self.closing:
            raise RapError(grpc.StatusCode.RESOURCE_EXHAUSTED, "environment operation in progress")
        # The adapter owns the snapshot lock/engine thread; two separate backend
        # calls cannot guarantee that state and score belong to the same step.
        value = await self._read_backend(self.env.get_env_state, include_score)
        return self._env_state(value, include_score=include_score)

    async def control(self, request):
        command = request.WhichOneof("command")
        if command == "cancel":
            return pb.ControlResponse(operation=await self.cancel(request.cancel))
        if command in ("pause", "resume"):
            execution = self.lookup(getattr(request, command))
            return pb.ControlResponse(operation=await self.pause(execution.status.operation_id, command == "pause"))
        if command == "stop":
            await self.stop("robot", request.stop.reason)
            response = pb.ControlResponse()
            response.stopped.SetInParent()
            return response
        raise RapError(grpc.StatusCode.INVALID_ARGUMENT, "control command is required")

    async def env_read(self, method):
        if self.env_busy:
            raise RapError(grpc.StatusCode.RESOURCE_EXHAUSTED, "environment reset in progress")
        return struct(await self._read_backend(getattr(self.env, method)))

    async def env_recording(self, method):
        operation = getattr(self.env, method)
        if self.closing or self.env_busy or (self.recording_task and not self.recording_task.done()):
            raise RapError(grpc.StatusCode.RESOURCE_EXHAUSTED, "environment operation in progress")

        self.recording_task = asyncio.current_task()
        try:
            return struct(await asyncio.to_thread(operation))
        finally:
            self.recording_task = None

    async def reset_env(self, request):
        if (self.active or self.stopping or self.closing or self.env_busy
                or (self.recording_task and not self.recording_task.done())):
            raise RapError(grpc.StatusCode.RESOURCE_EXHAUSTED, "robot/environment control is busy")
        self.env_busy = True

        try:
            description = await asyncio.to_thread(self.env.describe_env)
            schema = description.get("reset_options", {"type": "object", "additionalProperties": False})
            options = dictionary(request.options)
            error = next(Draft202012Validator(schema).iter_errors(options), None)
            if error:
                raise ValueError(f"reset options: {error.message}")
            self.read_generation += 1
            if self.io:
                await self.io.snapshots.invalidate(RapError(grpc.StatusCode.RESOURCE_EXHAUSTED,
                    "environment reset in progress; resubscribe after reset", reason="environment_reset"))
            result = await asyncio.to_thread(self.env.reset_env,
                seed=request.seed if request.HasField("seed") else None,
                task=request.task, expected_episode_id=request.expected_episode_id, options=options)
            return self._env_state(result)
        except (ValueError, KeyError) as exc:
            raise RapError(grpc.StatusCode.INVALID_ARGUMENT, str(exc)) from exc
        finally:
            self.env_busy = False

    async def _read_backend(self, method, *args):
        async with self.read_slots:
            task = asyncio.create_task(asyncio.to_thread(method, *args))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                from .io import joined
                with suppress(Exception):
                    await joined(task, propagate_cancel=False)
                raise
            except RapError:
                raise
            except Exception as exc:
                raise RapError(grpc.StatusCode.UNAVAILABLE, str(exc)) from exc

    def lookup(self, query):
        identifier = query.WhichOneof("identifier")
        if not identifier or not getattr(query, identifier):
            raise RapError(grpc.StatusCode.INVALID_ARGUMENT, "operation_id or request_id is required")
        for execution in self.actions.values():
            if getattr(execution.status, identifier) == getattr(query, identifier):
                return execution
        raise RapError(grpc.StatusCode.NOT_FOUND, "action not found or no longer retained")

    def payload(self, targets):
        """Protocol input is checked by CapabilityIO; only backend semantics remain."""
        if len({t.instance_id for t in targets}) != len(targets):
            raise RapError(grpc.StatusCode.INVALID_ARGUMENT, "targets must contain distinct device instances")
        payload = [dict(instance_id=t.instance_id, capability=t.capability,
                        action=dictionary(t.values)) for t in targets]
        try:
            self.motion.validate(payload)
        except (ValueError, KeyError, TypeError) as exc:
            raise RapError(grpc.StatusCode.INVALID_ARGUMENT, str(exc)) from exc
        return payload

    async def plan_action(self, request):
        plan = self.motion.plan
        if self.active or self.env_busy or self.stopping or self.closing:
            raise RapError(grpc.StatusCode.RESOURCE_EXHAUSTED, "robot control is busy")
        if self.control_error:
            raise RapError(grpc.StatusCode.FAILED_PRECONDITION, self.control_error)
        targets = self.payload(request.targets)
        return struct(await self._read_backend(plan, targets, request.expected_episode_id))

    async def execute(self, requests, *, rpc_context=None):
        iterator = requests.__aiter__()
        first = await anext(iterator)
        timeout = (first.input_timeout_ms or 2000) / 1000
        old = self.actions.get(first.request_id)
        if old:
            if target_refs(first.targets) != list(old.status.targets) or timeout != old.input_timeout:
                raise RapError(grpc.StatusCode.ALREADY_EXISTS, "request_id was used with different parameters")
            if old.status.status == "running" or not old.input_complete:
                raise RapError(grpc.StatusCode.ALREADY_EXISTS,
                               f"request already exists; query action {old.status.operation_id}")
            digest, sequence, item = hashlib.sha256(), 1, first
            while True:
                digest.update(item.SerializeToString(deterministic=True))
                try:
                    item = await asyncio.wait_for(anext(iterator), timeout)
                except StopAsyncIteration:
                    break
                except TimeoutError:
                    raise RapError(grpc.StatusCode.DEADLINE_EXCEEDED, "retry input timed out")
                sequence += 1
            if digest.digest() != old.digest.digest():
                raise RapError(grpc.StatusCode.ALREADY_EXISTS, "request_id was used with different input")
            yield self._action_event(old)
            return
        if self.active or self.stopping or self.closing or self.env_busy:
            raise RapError(grpc.StatusCode.RESOURCE_EXHAUSTED, "robot control is busy")
        if self.control_error:
            raise RapError(grpc.StatusCode.FAILED_PRECONDITION, self.control_error)
        first_payload = self.payload(first.targets)
        context = ActionContext(uuid.uuid4().hex, request_id=first.request_id)
        if getattr(self.motion, "supports_internal_ack_ledger", False):
            context.enable_ack_ledger()
        execution = Execution(pb.OperationStatus(operation_id=context.action_id, request_id=first.request_id,
                              targets=target_refs(first.targets), status="running"), context, input_timeout=timeout, rtc=first.HasField("chunk"))
        if self.journal:
            from .io import joined
            self.active = execution
            execution.status.receipt.boot_id = self.boot_id
            try:
                try:
                    await joined(asyncio.to_thread(self.journal.begin,
                                                  receipt_snapshot(execution.status, terminal=False)))
                except sqlite3.IntegrityError as exc:
                    raise RapError(grpc.StatusCode.ALREADY_EXISTS, "request_id exists in the operation journal") from exc
                except sqlite3.Error as exc:
                    logging.getLogger(__name__).exception("Could not record native Write admission")
                    raise RapError(grpc.StatusCode.UNAVAILABLE, "operation journal admission failed") from exc
            except BaseException:
                self.active = None
                execution.done.set()
                raise
        self.actions[first.request_id] = execution
        while len(self.actions) > self.history_limit:
            self.actions.popitem(last=False)
        self.active = execution
        execution.accepted_at = time.monotonic()
        queue = asyncio.Queue(maxsize=2)
        producer = asyncio.create_task(self._receive(iterator, first, timeout, execution, queue, first_payload, rpc_context))
        worker = asyncio.create_task(self._run(execution, queue, producer))
        try:
            yield pb.WriteEvent(type="accepted", operation=execution.status)
            while True:
                event = await execution.feedback.get()
                yield event
                if event.type in ("completed", "failed", "cancelled"):
                    break
        finally:
            if not execution.done.is_set():
                self._cancel(execution)
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                await worker

    async def _run(self, execution, queue, producer):
        context = execution.context
        outcome, error = "succeeded", ""
        published_total = 0
        # Sequence and result of the chunk currently in the controller thread.
        # Used only to publish one measured window if cancellation interrupts it.
        chunk_sequence = None
        chunk_result = None
        # True from handing a chunk to the backend until its normal completion.
        # Cancellation clears chunk_sequence after emitting its window, so this
        # flag lets terminal accounting still see the interrupted chunk.
        chunk_open = False
        dispatched_at = result_received_at = None
        try:
            while True:
                # Dequeue and mark executing in one event-loop turn, so a
                # replacement cannot miss an item held by an invisible get task.
                while queue.empty():
                    execution.wake.clear()
                    if context.cancelled.is_set():
                        raise ActionCancelled()
                    await execution.wake.wait()
                item = queue.get_nowait()
                if context.cancelled.is_set():
                    raise ActionCancelled()
                if item is None:
                    break
                sequence, payload, meta = item
                context.sequence = sequence
                # Per-chunk progress starts at zero; published_total keeps the
                # action-level cursor monotonic across chunk boundaries.
                context.published_steps = 0
                context.published_unix_ms = 0
                context.observation_unix_ms = 0
                # The command window is measured per chunk.  Clear it before the
                # backend starts so a no-command or not-yet-executed chunk cannot
                # inherit the previous chunk's timestamps.
                context.first_command_unix_ms = 0
                context.last_command_unix_ms = 0
                context.first_command_monotonic = context.last_command_monotonic = None
                context.superseded.clear()
                context.rtc_prepared_tail = meta.get("prepared_tail") if meta else None
                context.rtc_skip_steps = 0
                context.rtc_prefix_steps = 0
                context.rtc_origin_published_steps = 0
                context.rtc_loaded_published_steps = 0
                context.rtc_load_required = False
                context.rtc_loaded.clear()
                context.rtc_load_evidence = {}
                context.rtc_load_callback = None
                if meta is not None and meta.get("dense") and execution.rtc:
                    # The old sender has quiesced before this item is dequeued.
                    skip = self._rtc_load_skip(meta, published_total)
                    context.rtc_skip_steps = skip
                    context.rtc_prefix_steps = int(meta["prefix_steps"])
                    context.rtc_origin_published_steps = int(meta["origin_published_steps"])
                    context.rtc_loaded_published_steps = int(published_total)
                    context.rtc_load_required = True
                chunk_sequence = sequence
                chunk_result = None
                chunk_open = True
                execution.status.executing_sequence = sequence
                execution.status.queue_depth = queue.qsize()
                load_future = None
                loop = asyncio.get_running_loop()
                if context.rtc_load_required:
                    load_future = loop.create_future()

                    def on_load(evidence, future=load_future):
                        def deliver():
                            if not future.done():
                                future.set_result(dict(evidence))
                        loop.call_soon_threadsafe(deliver)

                    context.rtc_load_callback = on_load
                dispatched_at = time.monotonic()
                result_received_at = None
                operation = asyncio.create_task(asyncio.to_thread(
                    self.motion.execute, payload, context))
                pump = (asyncio.create_task(
                    self._pump_published(execution, context, published_total))
                    if execution.rtc or getattr(self.motion, 'finite_progress_feedback', False) else None)
                try:
                    if load_future is not None:
                        await asyncio.wait([operation, load_future],
                                           return_when=asyncio.FIRST_COMPLETED)
                        if load_future.done() or context.rtc_loaded.is_set():
                            self._emit_chunk_loaded(execution, sequence, context,
                                                    meta, published_total)
                        elif operation.done() and operation.exception() is None:
                            raise RuntimeError("device completed without authoritative RTC load evidence")
                    result = await asyncio.shield(operation)
                    result_received_at = time.monotonic()
                except ActionSuperseded:
                    # The controller stopped at a tick boundary because a newer
                    # chunk replaced this one.  Keep the same action/stream and
                    # fall through to the replacement chunk.
                    with suppress(Exception):
                        await operation
                    published_total += context.published_steps
                    execution.status.published_steps = published_total
                    execution.status.published_unix_ms = context.published_unix_ms
                    execution.status.observation_unix_ms = context.observation_unix_ms
                    execution.status.superseded = True
                    execution.status.superseded_sequence = sequence
                    window = {
                        "request_id": context.chunk_id,
                        "first_command_unix_ms": int(context.first_command_unix_ms or 0),
                        "last_command_unix_ms": int(context.last_command_unix_ms or 0),
                        "executed_steps": int(context.published_steps or 0),
                    }
                    self._emit_chunk_window(execution, sequence, window)
                    chunk_sequence = None
                    chunk_open = False
                    continue
                except asyncio.CancelledError:
                    self._cancel(execution)
                    while True:
                        try:
                            late_result = await asyncio.shield(operation)
                        except asyncio.CancelledError:
                            if operation.cancelled():
                                break
                            # A second hard cancellation must not cancel or
                            # abandon the existing controller future.  Shield
                            # keeps the worker alive; drain it before merge.
                            continue
                        except ActionCancelled as exc:
                            # A hard task cancellation still carries the
                            # provider's measured partial result.  Keep it for
                            # the same terminal merge as a normal cancellation;
                            # never retry the controller or replace it with an
                            # idle result.
                            cancel_result = dict(exc.result) if exc.result else None
                            break
                        except Exception:
                            break
                        else:
                            # Cancellation landed on a final done tick that
                            # returned normally: keep that receipt exactly like
                            # the soft-cancel twin without resurrecting the
                            # operation (outcome stays cancelled).
                            chunk_result = late_result
                            cancel_result = dict(late_result) if late_result else None
                            break
                    raise
                finally:
                    context.rtc_load_callback = None
                    if pump is not None:
                        pump.cancel()
                        with suppress(asyncio.CancelledError, Exception):
                            await pump
                    if not operation.done():
                        # A load-evidence/validation failure must still quiesce
                        # the controller before the action terminal is published.
                        self._cancel(execution)
                        with suppress(asyncio.CancelledError, Exception):
                            await operation
                if context.cancelled.is_set():
                    # Keep the completed controller result available so the
                    # cancellation path can publish its measured window.
                    chunk_result = result
                    raise ActionCancelled()
                published_total += context.published_steps
                execution.status.published_steps = published_total
                execution.status.published_unix_ms = context.published_unix_ms
                execution.status.observation_unix_ms = context.observation_unix_ms
                execution.status.executed_sequence = sequence
                execution.status.result.CopyFrom(struct(result))
                self._checkpoint_receipt(execution)
                self._emit_chunk_window(execution, sequence, result, context)
                chunk_sequence = None
                chunk_open = False
                execution.status.executing_sequence = 0
                if not execution.rtc:
                    if execution.feedback.full():
                        raise RuntimeError("execution feedback consumer too slow")
                    execution.feedback.put_nowait(
                        pb.WriteEvent(type="progress", operation=execution.status))
                if context.completed:
                    break
        except ActionFailed as exc:
            execution.status.result.CopyFrom(struct(exc.result))
            outcome, error = "failed", str(exc)
        except ActionCancelled as exc:
            cancel_result = exc.result
            # A cancellation observed after the controller returned its final
            # completed result still has that measured receipt.  Preserve it
            # only for an adapter that explicitly opted into terminal-window
            # publication; legacy providers keep their existing behaviour.
            if (not cancel_result and chunk_result
                    and getattr(context, "publish_terminal_window", False)):
                cancel_result = dict(chunk_result)
            # A paused/stopped chunk may have already sent commands before it
            # raised.  Publish that measured window exactly once; unexecuted
            # chunks have first/last reset to 0 above and emit nothing.
            if chunk_sequence is not None:
                self._emit_chunk_window(execution, chunk_sequence,
                                        chunk_result or {}, context)
                chunk_sequence = None
            outcome = "failed" if execution.failure else "cancelled"
            error = execution.failure
        except asyncio.CancelledError:
            self._cancel(execution)
            outcome = "cancelled"
        except Exception as exc:
            outcome, error = "failed", str(exc)
        finally:
            # Only a cancellation carries a provider partial result; it stays
            # pending until finish_action metadata has been merged.
            cancel_result = locals().get("cancel_result")
            producer.cancel()
            with suppress(asyncio.CancelledError):
                await producer
            if execution.rtc and chunk_sequence is not None:
                # An interrupted chunk can have emitted a final tick after the
                # progress pump's last sample. Preserve it in the terminal cursor.
                execution.status.published_steps = published_total + context.published_steps
                execution.status.published_unix_ms = context.published_unix_ms
                execution.status.observation_unix_ms = context.observation_unix_ms
            elif chunk_open and getattr(context, "publish_terminal_window", False):
                # Opt-in providers report true per-tick progress.  Publish the
                # interrupted chunk's measured cursor/window even though its
                # normal completion accounting never ran.  Timestamps stay
                # omitted rather than becoming a wall-clock receipt.
                steps = int(context.published_steps or 0)
                execution.status.published_steps = published_total + steps
                if context.published_unix_ms:
                    execution.status.published_unix_ms = int(context.published_unix_ms)
                elif steps:
                    # A new count without a measured window must not inherit
                    # the previous chunk's clock as if it belonged to it.
                    execution.status.ClearField("published_unix_ms")
                if context.observation_unix_ms:
                    execution.status.observation_unix_ms = int(context.observation_unix_ms)
                elif steps:
                    execution.status.ClearField("observation_unix_ms")
            stop_attempted = False

            async def stop_once():
                nonlocal stop_attempted, outcome, error
                if stop_attempted:
                    return
                stop_attempted = True
                context.cancelled.set()
                prior_error = self.control_error
                try:
                    await self._stop_backend("action ended")
                except Exception as exc:
                    outcome = "failed"
                    error = f"{error}; stop failed: {exc}".lstrip("; ")
                    self.control_error = error
                else:
                    # A successful cleanup stop must not erase an earlier
                    # finish/cleanup failure recorded during this action.
                    if prior_error:
                        self.control_error = prior_error

            if outcome == 'succeeded' and execution.cancel_requested:
                outcome = 'failed' if execution.failure else 'cancelled'
                error = execution.failure
            execution.status.queue_depth = execution.status.executing_sequence = 0
            if outcome != "succeeded" or any(
                    dictionary(self.capabilities[capability_key(t)].definition.semantics).get("release_on_completion")
                    for t in execution.status.targets):
                await stop_once()
            # Optional per-stream cleanup runs before releasing control and publishing
            # the terminal result (also on failure, cancellation and disconnect).
            finish = getattr(self.motion, "finish_action", None)
            if finish:
                try:
                    metadata = await asyncio.to_thread(finish, context)
                    execution.status.result.update(metadata)
                except Exception as exc:
                    outcome, error = "failed", f"{error}; action cleanup failed: {exc}".lstrip("; ")
                    self.control_error = error
            # A cancelled provider's exact partial result survives cleanup; it
            # never rewrites the terminal status or finish_action metadata.
            if isinstance(cancel_result, dict) and cancel_result:
                execution.status.result.update(struct(cancel_result))
            # A cancel/disconnect can be recorded while stop/finish cleanup is
            # still running. Re-check after cleanup so it wins the terminal and
            # still performs the required backend stop before publication.
            if outcome == 'succeeded' and execution.cancel_requested:
                outcome = 'failed' if execution.failure else 'cancelled'
                error = execution.failure
            if (execution.cancel_requested or outcome != 'succeeded') and not stop_attempted:
                await stop_once()
            # Re-check once more immediately before terminal accounting: a late
            # cancellation must never be marked as a completed operation.
            if outcome == 'succeeded' and execution.cancel_requested:
                outcome = 'failed' if execution.failure else 'cancelled'
                error = execution.failure
            self._apply_ack_ledger(execution, context, outcome)
            execution.status.status, execution.status.error = outcome, error
            self.active = None
            execution.status.pause_requested = False
            journaling_at = time.monotonic()
            if self.journal:
                from .io import joined
                execution.status.receipt.cleanup_unconfirmed = bool(self.control_error)
                terminal = receipt_snapshot(execution.status, terminal=True)
                if execution.checkpoint is not None:
                    await joined(execution.checkpoint, propagate_cancel=False)
                execution.status.receipt.terminal_recorded = await joined(
                    self._save_receipt(terminal), propagate_cancel=False)
            first, last = context.first_command_monotonic, context.last_command_monotonic
            if (not execution.rtc and execution.status.accepted_sequence == 1
                    and dispatched_at is not None and result_received_at is not None
                    and first is not None and last is not None):
                terminal_at = time.monotonic()
                timing = {
                    "accepted_to_dispatch_ms": (dispatched_at - execution.accepted_at) * 1000,
                    "dispatch_to_first_command_ms": (first - dispatched_at) * 1000,
                    "command_span_ms": (last - first) * 1000,
                    "last_command_to_result_ms": (result_received_at - last) * 1000,
                    "result_to_journal_ms": (journaling_at - result_received_at) * 1000,
                    "journal_to_terminal_ms": (terminal_at - journaling_at) * 1000,
                    "accepted_to_terminal_ms": (terminal_at - execution.accepted_at) * 1000,
                }
                execution.status.result.update({"rap_execution_timing": timing})
            event = self._action_event(execution)
            if execution.feedback.full():
                while not execution.feedback.empty():
                    execution.feedback.get_nowait()
            execution.feedback.put_nowait(event)
            execution.done.set()

    async def _save_receipt(self, snapshot):
        try:
            await asyncio.to_thread(self.journal.save, snapshot)
        except sqlite3.Error:
            logging.getLogger(__name__).exception("Could not update native Write receipt")
            return False
        return True

    def _checkpoint_receipt(self, execution):
        if not self.journal or (execution.checkpoint and not execution.checkpoint.done()):
            return
        now = time.monotonic()
        if now - execution.checkpoint_at >= 1:
            execution.checkpoint_at = now
            snapshot = receipt_snapshot(execution.status, terminal=False)
            execution.checkpoint = asyncio.create_task(self._save_receipt(snapshot))

    def _apply_ack_ledger(self, execution, context, outcome):
        """Overlay the opt-in operation ACK totals on the terminal result.

        Runs only after finish metadata, the provider partial result, and the
        final outcome re-check.  Thus a late cancellation is never marked
        complete, and the provider's stop/native-failure receipt is preserved.
        Unopted adapters have no ledger and take the legacy path unchanged.
        """
        ledger = getattr(context, "ack_ledger", None)
        if ledger is None:
            return
        ledger.finish(succeeded=(outcome == "succeeded"))
        snapshot = ledger.snapshot()
        fields = {
            "executed_steps": snapshot["acknowledged_control_steps"],
            "confirmed_executed_steps": snapshot["acknowledged_control_steps"],
            "acknowledged_control_steps": snapshot["acknowledged_control_steps"],
            "physics_steps": snapshot["acknowledged_physics_steps"],
            "confirmed_physics_steps": snapshot["acknowledged_physics_steps"],
            "acknowledged_physics_steps": snapshot["acknowledged_physics_steps"],
            "physics_steps_semantics": snapshot["physics_steps_semantics"],
            "physics_steps_source": (
                "sum of physics_steps from explicitly acknowledged native control calls"),
            "executed_steps_semantics": (
                "confirmed_lower_bound" if snapshot["unknown"] else "confirmed_control_steps"),
            "first_command_unix_ms": snapshot["first_command_unix_ms"],
            "last_command_unix_ms": snapshot["last_command_unix_ms"],
            "command_clock_id": snapshot["command_clock_id"],
            "command_time_source": snapshot["command_time_source"],
            "window_comparable": snapshot["window_comparable"],
            "ack_ledger": snapshot,
            "progress_complete": snapshot["complete"],
            "progress_incomplete": snapshot["incomplete"],
            "progress_unknown": snapshot["unknown"],
        }
        if snapshot["last_simulation_step"] is not None:
            fields["simulation_step"] = snapshot["last_simulation_step"]
            fields["simulation_step_source"] = (
                "last explicitly acknowledged native control reply (global model counter)")
        execution.status.result.update(struct(fields))
        execution.status.published_steps = int(snapshot["acknowledged_control_steps"])
        # A proto3 scalar omission means "unavailable".  Never leave an older
        # completed-chunk timestamp looking like a fresh ledger time; clearing
        # is not the same as claiming the operation executed at epoch zero.
        if snapshot["last_step_completed_unix_ms"] is None:
            execution.status.ClearField("published_unix_ms")
        else:
            execution.status.published_unix_ms = int(snapshot["last_step_completed_unix_ms"])
        if snapshot["last_observation_unix_ms"] is None:
            execution.status.ClearField("observation_unix_ms")
        else:
            execution.status.observation_unix_ms = int(snapshot["last_observation_unix_ms"])

    async def _receive(self, iterator, first, timeout, execution, queue, first_payload, rpc_context):
        item, sequence = first, 1
        try:
            while True:
                payload = first_payload if sequence == 1 else self.payload(item.targets)
                encoded = item.SerializeToString(deterministic=True)
                if item.HasField("chunk") != execution.rtc:
                    raise RapError(grpc.StatusCode.INVALID_ARGUMENT, "cannot mix RTC and ordered batches")
                chunk = item.chunk if item.HasField("chunk") else None
                meta = None
                if chunk is None and any("rtc_row_ticks" in t["action"] for t in payload):
                    raise ValueError("explicit row ticks require a dense RTC stream")
                if chunk is not None:
                    # Validate identity/timebase/capability before dropping the
                    # old queue or touching supersession.  An invalid message
                    # must stop the action safely instead of leaving a retained
                    # controller with no managed successor.
                    meta = self._chunk_meta(chunk, sequence, payload, execution)
                    if chunk.replace_pending:
                        prepare = getattr(self.motion, 'prepare_rtc_tail', None)
                        if meta["row_boundaries"] and callable(prepare):
                            # Keep publishing the old trajectory during CPU-only preparation.
                            meta["prepared_tail"] = await asyncio.to_thread(prepare, payload)
                            if execution.context.cancelled.is_set():
                                return
                        # Drop every queued chunk that has not started yet; the
                        # executing chunk observes context.superseded and stops at
                        # its next tick boundary.
                        while True:
                            try:
                                pending = queue.get_nowait()
                            except asyncio.QueueEmpty:
                                break
                            if pending is None:
                                await queue.put(None)
                                break
                        if execution.status.executing_sequence:
                            execution.context.superseded.set()
                        execution.status.superseded = True
                    execution.rtc_stream_id = meta["stream_id"]
                    if meta["dense"]:
                        execution.rtc_timebase = (meta["control_dt_s"], meta["interpolation"])
                if execution.rtc:
                    if queue.full():
                        raise ValueError('RTC queue full; wait for progress or use replace_pending')
                    queue.put_nowait((sequence, payload, meta))
                else:
                    await queue.put((sequence, payload, meta))
                execution.wake.set()
                execution.digest.update(encoded)
                execution.status.accepted_sequence = sequence
                execution.status.queue_depth = queue.qsize()
                if chunk is not None:
                    execution.status.accepted_prefix_steps = int(chunk.prefix_steps or 0)
                    execution.status.accepted_origin_published_steps = int(chunk.origin_published_steps or 0)
                    snapshot = self._snapshot(execution, sequence)
                    snapshot.result.CopyFrom(struct({
                        "event": "chunk_admitted",
                        "request_id": f"{execution.context.action_id}:{sequence}",
                        "sequence": sequence,
                        "stream_id": meta["stream_id"],
                        "admitted": True,
                        "loaded": False,
                        "prefix_steps": meta["prefix_steps"],
                        "origin_published_steps": meta["origin_published_steps"],
                        "control_dt_s": meta["control_dt_s"],
                        "interpolation": meta["interpolation"],
                    }))
                    event = pb.WriteEvent(type="chunk_accepted", operation=snapshot)
                    self._feedback(execution, event)
                try:
                    item = await asyncio.wait_for(anext(iterator), timeout)
                except StopAsyncIteration:
                    await asyncio.sleep(0)
                    if rpc_context is not None and rpc_context.cancelled():
                        self._cancel(execution)
                        return
                    execution.input_complete = True
                    await queue.put(None)
                    execution.wake.set()
                    return
                sequence += 1
        except Exception as exc:
            execution.failure = "control input timed out" if isinstance(exc, TimeoutError) else str(exc)
            self._cancel(execution)

    @staticmethod
    def _feedback(execution, event):
        """Coalesce tick progress; preserve acknowledgements and terminal space."""
        queue = execution.feedback
        if queue.qsize() >= queue.maxsize - 1:
            retained, removed = [], False
            while not queue.empty():
                previous = queue.get_nowait()
                if not removed and previous.type == 'progress':
                    removed = True
                else:
                    retained.append(previous)
            for previous in retained:
                queue.put_nowait(previous)
            if not removed:
                if event.type == 'progress':
                    return
                raise RuntimeError('RTC feedback consumer too slow; acknowledgement queue exhausted')
        queue.put_nowait(event)

    def _emit_chunk_window(self, execution, sequence, result, context=None):
        """Publish one RTC chunk's measured first/last command window.

        Controller results already carry first_command_unix_ms /
        last_command_unix_ms; superseded chunks carry the same values on the
        ActionContext (the controller raises before building its normal result).
        Cancelled chunks are published once from the cancellation path using
        those same measured context values.
        The event rides the V3 Write feedback stream; its operation result
        contains the measured command window.
        """
        if not execution.rtc:
            return
        first = int(result.get("first_command_unix_ms") or 0)
        last = int(result.get("last_command_unix_ms") or 0)
        if first <= 0 and context is not None:
            first = int(getattr(context, "first_command_unix_ms", 0) or 0)
        if last <= 0 and context is not None:
            last = int(getattr(context, "last_command_unix_ms", 0) or 0)
        if first <= 0 or last < first:
            return
        payload = {
            "sequence": str(sequence),
            "completion": "superseded" if execution.status.superseded_sequence == sequence else "chunk_ended",
            "request_id": str(result.get("request_id") or
                                 (getattr(context, "chunk_id", "") if context is not None else "")),
            "first_command_unix_ms": first,
            "last_command_unix_ms": last,
            "executed_steps": int(result.get("published_steps", result.get("executed_steps")) or
                                  (getattr(context, "published_steps", 0) if context is not None else 0)),
        }
        if result.get("elapsed_ms") is not None:
            payload["elapsed_ms"] = result.get("elapsed_ms")
        snapshot = pb.OperationStatus()
        snapshot.CopyFrom(execution.status)
        snapshot.executing_sequence = int(sequence)
        snapshot.result.CopyFrom(struct(payload))
        event = pb.WriteEvent(type="chunk_window", operation=snapshot)
        self._feedback(execution, event)

    async def _pump_published(self, execution, context, base_steps):
        """Expose tick-level publish progress to event/status consumers.

        The controller thread only writes plain fields on ActionContext; this
        pump is the sole writer of the protobuf status and therefore needs no
        cross-thread queue.  It runs only while one chunk is executing.
        """
        last = -1
        while True:
            steps = int(getattr(context, "published_steps", 0) or 0)
            if steps != last:
                last = steps
                execution.status.published_steps = base_steps + steps
                execution.status.published_unix_ms = int(
                    getattr(context, "published_unix_ms", 0) or 0)
                execution.status.observation_unix_ms = int(
                    getattr(context, "observation_unix_ms", 0) or 0)
                snapshot = pb.OperationStatus()
                snapshot.CopyFrom(execution.status)
                self._feedback(execution, pb.WriteEvent(type="progress", operation=snapshot))
            await asyncio.sleep(0.005)

    def _dense_rtc_supported(self, targets) -> bool:
        """Require an explicit dense-prefix contract, never assume it."""
        for target in targets:
            key = f"{target['instance_id']}.{target['capability']}"
            capability = self.capabilities.get(key)
            if capability is None:
                return False
            semantics = dictionary(capability.definition.semantics)
            contract = semantics.get("dense_rtc")
            if not isinstance(contract, dict) or contract.get("version") != 1:
                return False
            if ("rtc_row_ticks" in target["action"]
                    and contract.get("row_ticks") != "explicit_per_model_interval"):
                return False
            if (contract.get("prefix_unit") != "control_ticks"
                    or contract.get("load_ack") != "chunk_loaded"):
                return False
        return True

    @staticmethod
    def _validate_chunk_timebase(chunk, payload) -> None:
        """Reject a load whose declared rate/interpolation disagrees with the action."""
        for target in payload:
            action = target["action"]
            if chunk.control_dt_s > 0 and "control_dt_s" in action:
                try:
                    value = float(action["control_dt_s"])
                except (TypeError, ValueError) as exc:
                    raise RapError(grpc.StatusCode.INVALID_ARGUMENT,
                                   "chunk control_dt_s requires numeric action control_dt_s") from exc
                if not math.isclose(value, float(chunk.control_dt_s), rel_tol=0, abs_tol=1e-9):
                    raise RapError(grpc.StatusCode.INVALID_ARGUMENT,
                                   "chunk control_dt_s disagrees with the action timebase")
            if chunk.interpolation > 0 and "interpolation" in action:
                try:
                    value = int(action["interpolation"])
                except (TypeError, ValueError) as exc:
                    raise RapError(grpc.StatusCode.INVALID_ARGUMENT,
                                   "chunk interpolation requires integer action interpolation") from exc
                if value != int(chunk.interpolation):
                    raise RapError(grpc.StatusCode.INVALID_ARGUMENT,
                                   "chunk interpolation disagrees with the action timebase")

    def _chunk_meta(self, chunk, sequence, payload, execution) -> dict:
        """Validate one chunk completely before it may supersede old work.

        Dense semantics require an explicit device contract. The first chunk
        legitimately has prefix_steps == origin_published_steps == 0.
        Undeclared capabilities are rejected before any queue is replaced.
        """
        stream_id = str(chunk.stream_id or "").strip()
        first = sequence == 1
        prefix = int(chunk.prefix_steps or 0)
        origin = int(chunk.origin_published_steps or 0)
        dense = bool(chunk.dense_rtc)
        if dense and not self._dense_rtc_supported(payload):
            raise RapError(grpc.StatusCode.INVALID_ARGUMENT, "capabilities do not declare dense RTC")
        if not first and dense != execution.rtc_dense:
            raise RapError(grpc.StatusCode.INVALID_ARGUMENT, "cannot change RTC prefix semantics")
        execution.rtc_dense = dense
        if dense:
            dt, interpolation = float(chunk.control_dt_s), int(chunk.interpolation)
            if not math.isfinite(dt) or dt <= 0 or interpolation < 1:
                raise RapError(grpc.StatusCode.INVALID_ARGUMENT,
                               "dense RTC requires an explicit positive timebase")
            if any(target["action"].get("interpolation_mode", "linear") != "linear"
                   or target["action"].get("completion", "commands_sent") != "commands_sent"
                   for target in payload):
                raise RapError(grpc.StatusCode.INVALID_ARGUMENT,
                               "dense RTC requires linear commands_sent playback")
            if execution.rtc_timebase is not None:
                old_dt, old_interpolation = execution.rtc_timebase
                if (interpolation != old_interpolation
                        or not math.isclose(dt, old_dt, rel_tol=0, abs_tol=1e-9)):
                    raise RapError(grpc.StatusCode.FAILED_PRECONDITION,
                                   "dense RTC timebase changed inside the action stream")
        if first:
            if dense and chunk.replace_pending:
                raise RapError(grpc.StatusCode.INVALID_ARGUMENT,
                               "the first RTC chunk cannot replace a pending chunk")
            if dense and (prefix or origin):
                raise RapError(grpc.StatusCode.INVALID_ARGUMENT,
                               "the first dense RTC chunk must start at origin zero")
        elif chunk.replace_pending:
            if not execution.rtc_stream_id:
                raise RapError(grpc.StatusCode.INVALID_ARGUMENT,
                               "replacement chunk has no dense stream identity")
        if stream_id and execution.rtc_stream_id and stream_id != execution.rtc_stream_id:
            raise RapError(grpc.StatusCode.INVALID_ARGUMENT,
                           "RTC chunk stream_id does not match the admitted stream")
        self._validate_chunk_timebase(chunk, payload)
        if dense and not first and not chunk.replace_pending:
            raise RapError(grpc.StatusCode.INVALID_ARGUMENT,
                           "dense RTC chunks after the first must replace the pending chunk")
        if dense and not first and not prefix:
            raise RapError(grpc.StatusCode.INVALID_ARGUMENT,
                           "dense RTC replacement must declare a nonzero prefix")
        rows = len(payload[0]["action"].get("steps", [])) if payload else 0
        interpolation = int(chunk.interpolation or 0)
        if interpolation <= 0 and payload:
            try:
                interpolation = int(payload[0]["action"].get("interpolation", 1) or 1)
            except (TypeError, ValueError) as exc:
                raise RapError(grpc.StatusCode.INVALID_ARGUMENT,
                               "chunk interpolation is not an integer") from exc
        if dense and (rows < 1 or interpolation < 1):
            raise RapError(grpc.StatusCode.INVALID_ARGUMENT,
                           "dense RTC chunk has no interpolated command window")
        # An explicit row grid stretches model intervals while the physical
        # publish cursor and the hardware tick period keep their v1 units.
        row_ticks = payload[0]["action"].get("rtc_row_ticks") if payload else None
        boundaries = ()
        if row_ticks is not None:
            if (not dense or not isinstance(row_ticks, list) or len(row_ticks) != rows
                    or any(not isinstance(t, (int, float)) or isinstance(t, bool)
                           or not float(t).is_integer() or t < interpolation for t in row_ticks)
                    or any(t["action"].get("rtc_row_ticks") != row_ticks for t in payload)):
                raise ValueError("invalid dense RTC row grid")
            boundaries = tuple(accumulate(map(int, row_ticks), initial=origin))
        if not first and (boundaries or execution.rtc_row_boundaries):
            previous = execution.rtc_row_boundaries
            if (not boundaries or origin not in previous or origin + prefix not in previous
                    or origin + prefix not in boundaries):
                raise ValueError("RTC replacement must preserve committed model row boundaries")
            pinned = previous[previous.index(origin):previous.index(origin + prefix) + 1]
            if boundaries[:len(pinned)] != pinned:
                raise ValueError("RTC replacement retimes the committed prefix")
        validate_rtc = getattr(self.motion, 'validate_rtc', None)
        if dense and callable(validate_rtc):
            # Check device rate/frame constraints before superseding old work.
            try:
                validate_rtc(payload, first=first, control_dt_s=float(chunk.control_dt_s),
                             interpolation=interpolation)
            except ValueError as exc:
                raise RapError(grpc.StatusCode.INVALID_ARGUMENT, str(exc)) from exc
        return {
            "sequence": sequence,
            "stream_id": stream_id or execution.rtc_stream_id or execution.status.request_id,
            "replace_pending": bool(chunk.replace_pending),
            "prefix_steps": prefix,
            "origin_published_steps": origin,
            "control_dt_s": float(chunk.control_dt_s or 0.0),
            "interpolation": interpolation,
            "rows": rows,
            "row_boundaries": boundaries,
            "dense": dense,
        }

    def _snapshot(self, execution, sequence):
        snapshot = pb.OperationStatus()
        snapshot.CopyFrom(execution.status)
        snapshot.executing_sequence = int(sequence)
        return snapshot

    def _emit_chunk_loaded(self, execution, sequence, context, meta, published_total):
        """Publish the device-computed load cursor after the old sender quiesced."""
        evidence = dict(getattr(context, "rtc_load_evidence", {}) or {})
        required = ("accepted_start", "accepted_end", "load_published_steps",
                    "skip_steps", "remaining_steps")
        if any(key not in evidence for key in required):
            raise RuntimeError("device did not report an authoritative RTC load window")
        load = int(evidence["load_published_steps"])
        origin = int(meta["origin_published_steps"])
        prefix = int(meta["prefix_steps"])
        skip = int(evidence["skip_steps"])
        start = int(evidence["accepted_start"])
        end = int(evidence["accepted_end"])
        remaining = int(evidence["remaining_steps"])
        if load != int(published_total):
            raise RuntimeError("RTC load cursor disagrees with the runtime publish total")
        if int(evidence.get("origin_published_steps", origin)) != origin:
            raise RuntimeError("RTC load evidence has a different origin")
        if int(evidence.get("prefix_steps", prefix)) != prefix:
            raise RuntimeError("RTC load evidence has a different prefix")
        if skip != int(context.rtc_skip_steps) or skip != load - origin:
            raise RuntimeError("RTC load evidence is not causal with the publish cursor")
        if skip < 0 or skip > prefix:
            raise RuntimeError(
                f"RTC prefix expired before the replacement loaded: "
                f"request_id={context.chunk_id} stream_id={meta.get('stream_id', '')} "
                f"published={published_total} origin={origin} prefix={prefix} skip={skip}"
            )
        expected_end = 1 + int(meta["rows"]) * int(meta["interpolation"])
        boundaries = meta.get("row_boundaries", ())
        if boundaries:
            expected_end = 1 + boundaries[-1] - origin
        if (start != skip + 1 or end != expected_end
                or end <= start or remaining != end - start):
            raise RuntimeError("RTC load evidence has an inconsistent control window")
        payload = {
            "event": "chunk_loaded",
            "request_id": context.chunk_id,
            "sequence": int(sequence),
            "stream_id": meta["stream_id"],
            "admitted": True,
            "loaded": True,
            "load_published_steps": load,
            "origin_published_steps": origin,
            "prefix_steps": prefix,
            "skip_steps": skip,
            "accepted_start": start,
            "accepted_end": end,
            "remaining_steps": remaining,
            "control_dt_s": meta["control_dt_s"],
            "interpolation": meta["interpolation"],
        }
        snapshot = self._snapshot(execution, sequence)
        execution.rtc_row_boundaries = boundaries
        snapshot.published_steps = load
        snapshot.result.CopyFrom(struct(payload))
        event = pb.WriteEvent(type="chunk_loaded", operation=snapshot)
        self._feedback(execution, event)

    @staticmethod
    def _rtc_load_skip(meta, published_total):
        """Return the exact already-published control ticks to skip.

        The local command list is ``[anchor, tick 1 .. tick N*I]``.  With
        origin ``O`` (the global boundary of the anchor) and load cursor ``L``,
        ``skip = L - O`` already-published future ticks are dropped, so the
        first new command is local index ``skip + 1``.  A replacement may not
        claim an origin in the future, and a late load whose actual overlap
        exceeds the admitted prefix is rejected.  Clamping would silently
        replay or jump; both are unsafe.
        """
        if not meta.get("dense"):
            return 0
        origin = int(meta["origin_published_steps"])
        prefix = int(meta["prefix_steps"])
        if meta["replace_pending"]:
            if origin > published_total:
                raise RapError(grpc.StatusCode.FAILED_PRECONDITION,
                               "RTC chunk origin is ahead of the published cursor")
            overlap = published_total - origin
            if overlap > prefix:
                raise RapError(
                    grpc.StatusCode.FAILED_PRECONDITION,
                    f"RTC prefix expired: actual overlap {overlap} exceeds {prefix} "
                    f"(stream_id={meta.get('stream_id', '')} origin={origin} "
                    f"published={published_total} prefix={prefix})",
                )
            return overlap
        if prefix or origin:
            raise RapError(grpc.StatusCode.INVALID_ARGUMENT,
                           "first RTC chunk cannot carry prefix metadata")
        return 0

    @staticmethod
    def _cancel(execution):
        execution.cancel_requested = True
        execution.context.cancelled.set()
        execution.wake.set()

    async def _stop_backend(self, reason):
        self.stopping += 1
        try:
            async with self.stop_lock:
                cleanup = asyncio.create_task(asyncio.to_thread(self.motion.stop, reason))
                try:
                    await asyncio.shield(cleanup)
                    self.control_error = ""
                except asyncio.CancelledError:
                    try:
                        await cleanup
                        self.control_error = ""
                    except Exception as exc:
                        self.control_error = f"stop failed: {exc}"
                    raise
                except Exception as exc:
                    self.control_error = f"stop failed: {exc}"
                    raise
        finally:
            self.stopping -= 1

    @staticmethod
    def _action_event(execution):
        kind = {"succeeded": "completed", "failed": "failed", "cancelled": "cancelled"}
        return pb.WriteEvent(type=kind.get(execution.status.status, "progress"), operation=execution.status)

    async def cancel(self, query):
        execution = self.lookup(query)
        if execution is self.active:
            self._cancel(execution)
            await execution.done.wait()
        return execution.status

    async def pause(self, action_id, paused):
        execution = self.lookup(pb.OperationQuery(operation_id=action_id))
        if execution is not self.active:
            raise RapError(grpc.StatusCode.FAILED_PRECONDITION, "action is not running")
        if not all(dictionary(self.capabilities[capability_key(t)].definition.semantics).get("pausable", False)
                   for t in execution.status.targets):
            raise RapError(grpc.StatusCode.UNIMPLEMENTED, "capability does not support pause")
        previous = execution.context.paused.is_set()
        (execution.context.paused.set if paused else execution.context.paused.clear)()
        try:
            await asyncio.to_thread(self.motion.set_paused, execution.context, paused)
        except Exception:
            (execution.context.paused.set if previous else execution.context.paused.clear)()
            raise
        if execution is not self.active:
            return execution.status
        execution.status.pause_requested = paused
        return execution.status

    async def stop(self, scope, reason):
        if scope not in ("", "robot"):
            raise RapError(grpc.StatusCode.INVALID_ARGUMENT, "supported stop scope: robot")
        if self.env_busy:
            raise RapError(grpc.StatusCode.RESOURCE_EXHAUSTED, "environment reset in progress; reset is not cancellable")
        # Keep the resource reserved until this stop has checked the cleanup result.
        self.stopping += 1
        try:
            active = self.active
            if active:
                self._cancel(active)
                await active.done.wait()
                if self.control_error:
                    raise RapError(grpc.StatusCode.UNAVAILABLE, self.control_error)
            else:
                try:
                    await self._stop_backend(reason or "stop requested")
                except Exception as exc:
                    raise RapError(grpc.StatusCode.UNAVAILABLE, self.control_error or str(exc)) from exc
        finally:
            self.stopping -= 1

    async def read(self, request):
        sequence = 0
        while True:
            if self.env_busy:
                raise RapError(grpc.StatusCode.RESOURCE_EXHAUSTED, "environment reset in progress; resubscribe after reset", reason="environment_reset")
            started = time.monotonic()
            samples = await self._read_backend(self.state.read, request.targets)
            if self.env_busy or self.closing:
                raise RapError(grpc.StatusCode.RESOURCE_EXHAUSTED, "read source is changing")
            sequence += 1
            yield pb.DataFrame(sequence=sequence, emitted_at_unix_ns=time.time_ns(), samples=samples)
            if request.mode == pb.ONCE:
                return
            await asyncio.sleep(max(0, 1 / (request.rate_hz or 5) - (time.monotonic() - started)))

    async def close(self):
        self.closing = True
        if self.io:
            await self.io.close()
        try:
            # Do not invent a false confirmed stop on close for a backend that
            # explicitly reports no implemented stop. Cancellation/action
            # cleanup still calls the backend stop path and records its real
            # failure/unknown result.
            if not self.read_only and getattr(self.motion, "stop_supported", True):
                await self.stop("robot", "runtime stopping")
        finally:
            await asyncio.to_thread(self.motion.close)
