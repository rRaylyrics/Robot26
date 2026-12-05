#!/usr/bin/env python3
"""Wall Brain · four-choice judge (``wallbrain_choice``).

This is the protocol branch inside the existing Watcher lifecycle, not a second
judge state machine: capture, sliding-window confirmation, plan advancement,
human assist/takeover, stop sentinel, result marker and mail all stay in the
shared collector.  Only the model call and the ten-image selection differ.

The request/response contract is the vendored choice-kit under
``platform/wallbrain_choice`` (P12a prompt + standard-library vLLM client).
Four label logprobs are normalized with a softmax over those four tokens only;
they are uncalibrated and are never presented as accuracy.  Missing candidates
or transport/parse failures raise, so the collector records a service error and
does not vote.
"""
from __future__ import annotations

from . import core
from watcher_registry import is_link_p12a
from wallbrain_choice.client import CHOICE_UNSUPPORTED_HTTP, ChoiceUnsupported
import base64
import hashlib
import math
import os
import threading
import time
import urllib.error
from functools import lru_cache
from pathlib import Path

from watcher_contract import watcher_judge_id

# Ten images at 12.5 Hz cover four seconds; the two history horizons need 3 s.
WALLBRAIN_HISTORY_MAXLEN = 50
WALLBRAIN_HISTORY_MIN_GAP_S = 0.08
WALLBRAIN_HORIZONS = (("history_3", 3.0), ("history_1_5", 1.5))
WALLBRAIN_CAMERAS = (("front", "FRONT"), ("left", "LEFT WRIST"),
                     ("right", "RIGHT WRIST"))
_FIXED_REASON = "P12a 四类首 token 打分"


KIMI_P12A_JPEG_QUALITY = 25


@lru_cache(maxsize=16)
def _kimi_p12a_jpeg(source: bytes) -> bytes:
    """Reuse identical history/initial images across overlapping ten-view requests."""
    import cv2
    import numpy as np

    image = cv2.imdecode(np.frombuffer(source, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("invalid Kimi P12a input image")
    ok, jpeg = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, KIMI_P12A_JPEG_QUALITY])
    if not ok:
        raise ValueError("could not encode Kimi P12a input image")
    return jpeg.tobytes()


def _snap_ts(snap):
    try:
        value = float(snap.get("ts"))
    except (AttributeError, TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def _pick_snapshot(candidates, target_ts, start_ts, current_ts):
    """Nearest snapshot at/below ``target_ts`` inside [step start, current].

    When the step is younger than the horizon there is no frame at the target
    time; the earliest frame inside the step is used and the caller records the
    real advance.  A frame before the step start is never eligible, so a prior
    step cannot silently occupy a history slot.
    """
    eligible = [
        (ts, snap) for ts, snap in candidates
        if ts <= current_ts + 1e-3 and ts + 1e-3 >= start_ts
    ]
    if not eligible:
        raise ValueError("no camera snapshot inside the current step")
    before = [(ts, snap) for ts, snap in eligible if ts <= target_ts + 1e-3]
    if before:
        return max(before, key=lambda item: item[0])[1]
    return min(eligible, key=lambda item: item[0])[1]


def _link_history_slots(history, previous, current, start_ts):
    """Fit two ordered historical views to the last dispatch's actual RGB snapshots."""
    now = _snap_ts(current)
    options = []
    for _, horizon in WALLBRAIN_HORIZONS:
        target = now - horizon
        fallback = _pick_snapshot(history, target, start_ts, now)
        choices = [(fallback, None)]
        for snap, source_seq in previous:
            ts = _snap_ts(snap)
            # Allow the age of two normal cadences plus a little clock jitter.
            if start_ts <= ts < now and horizon / 2 <= now - ts <= 2 * horizon + 0.25:
                choices.append((snap, source_seq))
        options.append(choices)

    # Keep the two observations distinct and at least half a history interval
    # apart when reusing. A newly started step may only have one real snapshot.
    best = [choices[0] for choices in options]
    score = (0, -float("inf"))
    for older in options[0]:
        for newer in options[1]:
            t0, t1 = _snap_ts(older[0]), _snap_ts(newer[0])
            if t1 - t0 < (WALLBRAIN_HORIZONS[0][1] - WALLBRAIN_HORIZONS[1][1]) / 2:
                continue
            count = int(older[1] is not None) + int(newer[1] is not None)
            fit = (count, -abs(now - t0 - WALLBRAIN_HORIZONS[0][1])
                   - abs(now - t1 - WALLBRAIN_HORIZONS[1][1]))
            if fit > score:
                best, score = [older, newer], fit
    return best


def _frame_name(seq, slot, camera):
    if slot == "current":
        return f"seq{seq:04d}_{camera}.jpg"
    if slot == "initial":
        return f"seq{seq:04d}_step_front.jpg"
    short = "h3" if slot == "history_3" else "h15"
    return f"seq{seq:04d}_{short}_{camera}.jpg"


def select_p12a_frames(history, current, initial, *, link_slots=None):
    """Return the ordered ten-image plan shared by production and tests.

    ``history`` is an iterable of ``(ts, snapshot)``; ``current`` and
    ``initial`` are snapshots.  The result is a list of dicts with label,
    camera, snapshot timestamp, actual advance seconds and decoded JPEG bytes.
    Any missing camera/INITIAL raises instead of silently dropping images.
    """
    current_ts = _snap_ts(current)
    if current_ts is None:
        raise ValueError("current snapshot has no usable timestamp")
    initial_ts = _snap_ts(initial)
    if initial_ts is None:
        raise ValueError("INITIAL/step-start snapshot is unavailable")
    if initial_ts > current_ts + 1e-3:
        raise ValueError("INITIAL snapshot is newer than the current frame")
    candidates = [(ts, snap) for ts, snap in history if _snap_ts(snap) is not None]
    candidates.append((current_ts, current))
    images = []
    for index, (slot, horizon) in enumerate(WALLBRAIN_HORIZONS):
        if link_slots is None:
            snap = _pick_snapshot(candidates, current_ts - horizon, initial_ts, current_ts)
            source_seq = None
        else:
            snap, source_seq = link_slots[index]
        snap_ts = _snap_ts(snap)
        advance = max(0.0, current_ts - snap_ts)
        for camera, camera_label in WALLBRAIN_CAMERAS:
            raw = snap.get(camera)
            if not raw:
                raise ValueError(f"{slot}/{camera} image is missing")
            images.append({
                "slot": slot, "camera": camera,
                "label": (f"HISTORY t-{advance:.1f}s / {camera_label}" if link_slots is None
                          else f"HISTORY / STEP +{snap_ts - initial_ts:.3f}s / {camera_label}"),
                "reused_from_seq": source_seq,
                "snap_ts": snap_ts, "advance_s": round(advance, 3),
                "frame_id": snap.get(f"{camera}_frame_id") or snap.get("front_frame_id"),
                "camera_sample": (snap.get("camera_samples") or {}).get(
                    f"camera_{camera}"),
                "data": base64.b64decode(raw),
            })
    for camera, camera_label in WALLBRAIN_CAMERAS:
        raw = current.get(camera)
        if not raw:
            raise ValueError(f"current/{camera} image is missing")
        images.append({
            "slot": "current", "camera": camera,
            "label": (f"CURRENT / {camera_label}" if link_slots is None else
                      f"CURRENT / STEP +{current_ts - initial_ts:.3f}s / {camera_label}"),
            "snap_ts": current_ts, "advance_s": 0.0,
            "frame_id": current.get(f"{camera}_frame_id") or current.get("front_frame_id"),
            "camera_sample": (current.get("camera_samples") or {}).get(
                f"camera_{camera}"),
            "data": base64.b64decode(raw),
        })
    raw = initial.get("front")
    if not raw:
        raise ValueError("INITIAL/step-start front image is missing")
    images.append({
        "slot": "initial", "camera": "front",
        "label": "INITIAL / FRONT / STEP START / HISTORY ONLY",
        "snap_ts": initial_ts, "advance_s": round(max(0.0, current_ts - initial_ts), 3),
        "frame_id": initial.get("front_frame_id"),
        "camera_sample": (initial.get("camera_samples") or {}).get("camera_front"),
        "data": base64.b64decode(raw),
    })
    if len(images) != 10:
        raise ValueError("P12a requires exactly ten images")
    return images


_PROMPT = None
_PROMPT_LOCK = threading.Lock()


def _p12a_prompt():
    global _PROMPT
    if _PROMPT is None:
        with _PROMPT_LOCK:
            if _PROMPT is None:
                import wallbrain_choice
                path = Path(wallbrain_choice.__file__).with_name("P12a.txt")
                _PROMPT = path.read_text(encoding="utf-8")
    return _PROMPT


class WallbrainMixin:
    """``wallbrain_choice`` judge + ten-image history helpers."""

    def _wallbrain_mode(self):
        args = getattr(self, "args", None)
        scheme = str(getattr(args, "watcher_scheme", "") or "").strip().lower()
        protocol = str(getattr(args, "judge_protocol", "") or "").strip().lower()
        return protocol == "wallbrain_choice" or scheme == "wallbrain_choice"

    def _record_wallbrain_frame(self, snap):
        """Append one capture snapshot to the in-memory history (shared cache)."""
        history = getattr(self, "_wallbrain_history", None)
        if history is None:
            return
        ts = _snap_ts(snap)
        if ts is None:
            return
        last = history[-1][0] if history else None
        if last is not None and ts < last - 1e-3:
            return
        if last is not None and ts - last < WALLBRAIN_HISTORY_MIN_GAP_S:
            # Compare to the last admitted time. Sliding it forward at 30 Hz
            # would prevent the 12.5 Hz history ring from ever accumulating.
            if ts == last:
                history[-1] = (ts, snap)
            return
        history.append((ts, snap))

    def _wallbrain_client(self):
        try:
            timeout = float(getattr(self.args, "wallbrain_timeout_s", 0) or 0)
        except (TypeError, ValueError):
            timeout = 0.0
        if not math.isfinite(timeout) or timeout <= 0:
            timeout = 180.0
        api_key = str(getattr(self.args, "vlm_api_key", "") or "").strip()
        if api_key == "not-required":
            api_key = None
        key = (str(getattr(self.args, "vlm_base_url", "") or ""),
               str(getattr(self.args, "vlm_model", "") or ""), api_key, timeout)
        client = getattr(self, "_wallbrain_client_obj", None)
        if client is not None and getattr(self, "_wallbrain_client_key", None) == key:
            return client
        with self._wallbrain_client_lock:
            client = getattr(self, "_wallbrain_client_obj", None)
            if client is None or getattr(self, "_wallbrain_client_key", None) != key:
                from wallbrain_choice import Client
                client = Client(base_url=key[0], model=key[1],
                                timeout=key[3], api_key=key[2])
                self._wallbrain_client_obj = client
                self._wallbrain_client_key = key
            return client

    def _predict_link_choice(self, task, images, prompt):
        from brain_vision import BRAIN_VISION_URL
        from wallbrain_choice.client import predict_link_choice

        base_url = self.args.vlm_base_url
        if self._link_choice_transport != "token_ids":
            kwargs = dict(base_url=base_url, model=self.args.vlm_model, api_key=self.args.vlm_api_key,
                          timeout=getattr(self.args, "wallbrain_timeout_s", None) or self.args.judge_timeout)
            standard = self._link_choice_transport == "standard"
            try:
                return predict_link_choice(task, images, prompt, standard_only=standard, **kwargs)
            except ChoiceUnsupported as exc:
                if base_url == BRAIN_VISION_URL:
                    raise
                cause = exc.__cause__
                if not standard and isinstance(cause, urllib.error.HTTPError) and cause.code in (400, 422):
                    try:
                        result = predict_link_choice(task, images, prompt, standard_only=True, **kwargs)
                    except ChoiceUnsupported:
                        pass
                    else:
                        self._link_choice_transport = "standard"
                        return result

        # Wall Brain endpoints can expose the four scores by token ID instead.
        # Remember the successful transport so subsequent votes make one request.
        client = self._wallbrain_client()
        try:
            with self._wallbrain_client_lock:
                discovering = client.token_ids is None
                if discovering:
                    client.preflight()
                discovering = False
                result = client.predict(task, images, prompt)
        except urllib.error.HTTPError as exc:
            # Access to chat can be granted separately from tokenizer discovery.
            if exc.code not in CHOICE_UNSUPPORTED_HTTP and not (discovering and exc.code in (401, 403)):
                raise
            raise ChoiceUnsupported(f"首 token 打分接口返回 HTTP {exc.code}") from exc
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ChoiceUnsupported(str(exc)) from exc
        self._link_choice_transport = "token_ids"
        return result

    def _link_dispatch_snapshot(self, seq, snap, initial, target):
        # The dispatch loop is the sole writer. An in-flight worker owns the
        # selected snapshot references even after the next request starts.
        now, initial_ts = _snap_ts(snap), _snap_ts(initial)
        scope = (target, initial_ts)
        previous = self._link_previous_dispatch
        if now is None or initial_ts is None or initial_ts > now:
            if now is not None:
                self._link_previous_dispatch = (scope, now, now, ())
            return {**snap, "_link_history_slots": None}
        start_ts = initial_ts
        sent = ()
        if previous is not None:
            old_scope, old_start, old_now, old_sent = previous
            if scope == old_scope and now >= old_now:
                start_ts, sent = old_start, old_sent
            else:
                start_ts = now
        with self.buf_lock:
            history = list(self._wallbrain_history)
        slots = _link_history_slots(history + [(now, snap)], sent, snap, start_ts)
        cohort = [slot[0] for slot in slots] + [snap]
        dispatched = [(frame, seq) for frame in cohort] if (
            initial.get("front") and all(frame.get(cam) for frame in cohort for cam, _ in WALLBRAIN_CAMERAS)
        ) else []
        self._link_previous_dispatch = (scope, start_ts, now, dispatched)
        return {**snap, "_link_history_slots": slots}

    def _wallbrain_images(self, snap, initial_snapshot):
        if "_link_history_slots" in snap:
            return select_p12a_frames((), snap, initial_snapshot, link_slots=snap["_link_history_slots"])
        initial = initial_snapshot if isinstance(initial_snapshot, dict) else None
        if not initial:
            initial = self._initial()
        if not isinstance(initial, dict):
            initial = {}
        history = list(getattr(self, "_wallbrain_history", ()) or ())
        return select_p12a_frames(history, snap, initial)

    def _wallbrain_dump(self, seq, images, prompt):
        """Persist the exact ten images/prompt when the host enabled dumps."""
        frame_dir = getattr(self.args, "judge_frame_dir", "")
        written = {}
        if frame_dir:
            try:
                os.makedirs(frame_dir, exist_ok=True)
                for image in images:
                    name = _frame_name(seq, image["slot"], image["camera"])
                    with open(os.path.join(frame_dir, name), "wb") as handle:
                        handle.write(image["data"])
                    written[(image["slot"], image["camera"])] = name
            except Exception:
                written = {}  # forensic dump must never break judging
        prompt_dir = getattr(self.args, "judge_prompt_dir", "")
        if prompt_dir:
            try:
                os.makedirs(prompt_dir, exist_ok=True)
                with open(os.path.join(prompt_dir, f"seq{seq:04d}_prompt.txt"),
                          "w", encoding="utf-8") as handle:
                    handle.write(prompt)
                    if not prompt.endswith("\n"):
                        handle.write("\n")
            except Exception:
                pass
        return written

    def _try_link_choice(self, *args):
        """Use the first live frame batch to test the score response."""
        if not self._link_choice_confirmed:
            with self._link_choice_probe_lock:
                if self._link_choice_retry_at > time.monotonic():
                    return None
                if not self._link_choice_confirmed:
                    return self._probe_link_choice(*args)
        try:
            return self._wallbrain_judge(*args)
        except ChoiceUnsupported as exc:
            with self._link_choice_probe_lock:
                self._link_choice_fallback(exc)
            return None

    def _probe_link_choice(self, *args):
        try:
            result = self._wallbrain_judge(*args)
        except ChoiceUnsupported as exc:
            self._link_choice_fallback(exc)
            return None
        if result.get("judge_failed") is None:
            self._link_choice_confirmed = True
            core.log({"phase": "watcher_judge_protocol", "protocol": "p12a"})
        return result

    def _link_choice_fallback(self, exc):
        self._link_choice_confirmed = False
        self._link_choice_transport = "literal"
        # Retest later so a live Brain model change can restore P12a.
        if self._link_choice_retry_at <= time.monotonic():
            core.log({"phase": "watcher_judge_protocol", "protocol": "json", "reason": str(exc)[:160]})
        self._link_choice_retry_at = time.monotonic() + 60

    def _wallbrain_judge(self, seq, snap, triggered_at, target_instruction,
                         target_correction_episode, initial_snapshot,
                         target_step):
        elapsed = time.time() - self.start_time
        plan = self._plan_view()
        dispatch_step = (target_step if target_step is not None else
                         (plan.get("active") if plan else None))
        if target_instruction is None:
            judged_text = self._judged_text()
        else:
            judged_text = target_instruction
        snap_ts = snap.get("ts")
        snap_md5 = hashlib.md5(snap.get("front", "").encode("ascii")).hexdigest()[:8]
        link = is_link_p12a(self.args)
        evidence_key = "link_choice" if link else "wallbrain"
        base = {
            "seq": seq, "elapsed": elapsed, "judge_id": watcher_judge_id(
                getattr(self.args, "task_id", ""), seq, family="link" if link else "wallbrain"),
            "step": dispatch_step, "target_instruction": judged_text,
            "correction_episode": target_correction_episode,
            "action_match": None, "named_objects_located": None,
            "current_held_object": None, "outside_target_count": None,
            "direct_placement_evidence": None,
            "triggered_ts_unix_ms": int(triggered_at * 1000),
            "snap_ts": snap_ts, "snap_md5": snap_md5,
            "snap_ts_source": snap.get("ts_source") or None,
            "snap_frame_id": snap.get("front_frame_id") or None,
            "alignment_quality": snap.get("alignment_quality"),
            "observation_mode": snap.get("observation_mode"),
            "state_error": snap.get("state_error"),
            "state_samples": snap.get("state_samples", []),
            "camera_samples": snap.get("camera_samples", {}),
            "snap_left_frame_id": snap.get("left_frame_id") or None,
            "snap_right_frame_id": snap.get("right_frame_id") or None,
            "snap_left_ts_unix_ms": snap.get("left_ts_unix_ms") or 0,
            "snap_right_ts_unix_ms": snap.get("right_ts_unix_ms") or 0,
            "initial_ts": None, "initial_md5": None, "initial_frame_id": None,
            "initial_camera_sample": None,
            "prev_ts": None, "prev_md5": None, "prev_frame_id": None,
            "prev_camera_sample": None,
        }
        call_started = None
        try:
            images = self._wallbrain_images(snap, initial_snapshot)
            encoding = {}
            if link and self.args.vlm_model.strip().lower() == "kimi-k3.1-pro":
                started = time.monotonic()
                for image in images:
                    image["data"] = _kimi_p12a_jpeg(image["data"])
                encoding = {"jpeg_quality": KIMI_P12A_JPEG_QUALITY,
                            "jpeg_encode_ms": round((time.monotonic() - started) * 1000, 2)}
            initial = initial_snapshot if isinstance(initial_snapshot, dict) else None
            if not initial:
                initial = self._initial() or {}
            prompt = _p12a_prompt()
            from wallbrain_choice.client import choice_prompt
            task = {
                "step": dispatch_step if dispatch_step is not None else 0,
                "instruction": judged_text,
            }
            if link:
                task["historical_memory"] = {source: value[:4096]
                                             for source, value in self._long_sources().items()}
            rendered_prompt = choice_prompt(prompt, include_memory=bool(task.get("historical_memory")))
            written = self._wallbrain_dump(seq, images, rendered_prompt)
            labeled = [(image["label"], image["data"]) for image in images]
            call_started = time.monotonic()
            if link:
                result = self._predict_link_choice(task, labeled, prompt)
            else:
                client = self._wallbrain_client()
                with self._wallbrain_client_lock:
                    result = client.predict(task, labeled, prompt)
            state = result["state"]
            filtered_state = None
            reason = result.get("reason") or _FIXED_REASON
            if (state in ("complete", "mistake", "error")
                    and getattr(self, "active_states", None) is not None
                    and state not in self.active_states):
                filtered_state = state
                state = "ongoing"
                reason = (reason + "；本次未启用该判定状态（原判 %s），"
                          "按进行中继续观察" % filtered_state)
            response = result.get("response") or {}
            try:
                finish = str((response.get("choices") or [{}])[0].get("finish_reason") or "")
            except (AttributeError, IndexError, TypeError):
                finish = ""
            image_meta = []
            for image in images:
                item = {
                    "slot": image["slot"], "camera": image["camera"],
                    "label": image["label"], "snap_ts": image["snap_ts"],
                    "advance_s": image["advance_s"],
                    "frame_id": image["frame_id"],
                    "camera_sample": image["camera_sample"],
                    "sha256": hashlib.sha256(image["data"]).hexdigest(),
                }
                if image.get("reused_from_seq") is not None:
                    item["reused_from_seq"] = image["reused_from_seq"]
                name = written.get((image["slot"], image["camera"]))
                if name:
                    item["file"] = name
                image_meta.append(item)
            initial_b64 = initial.get("front")
            base.update({
                "state": state, "states": [state],
                "reason": reason,
                "judge_failed": None,
                "infer_s": result.get("elapsed_s", 0.0),
                "finish": finish,
                "initial_ts": initial.get("ts") if initial_b64 else None,
                "initial_md5": (hashlib.md5(initial_b64.encode("ascii")).hexdigest()[:8]
                                if initial_b64 else None),
                "initial_frame_id": initial.get("front_frame_id") if initial_b64 else None,
                "initial_camera_sample": ((initial.get("camera_samples") or {}).get(
                    "camera_front") if initial_b64 else None),
                evidence_key: {
                    "state": result["state"],
                    "filtered_state": filtered_state,
                    "probabilities": result["probabilities"],
                    "label_logprobs": result["label_logprobs"],
                    "probability_scope": result.get("probability_scope"),
                    "reason": result.get("reason"),
                    "answers": result.get("answers"),
                    "usage": result.get("usage"),
                    "served_model": result.get("served_model"),
                    "model": result.get("model"),
                    "input_profile": result.get("input_profile"),
                    **encoding,
                    "enable_thinking": result.get("enable_thinking"),
                    "max_tokens": result.get("max_tokens"),
                    "image_count": result.get("image_count"),
                    "video_count": result.get("video_count"),
                    "label_mapping": result.get("label_mapping"),
                    "label_token_ids": result.get("label_token_ids"),
                    "elapsed_s": result.get("elapsed_s"),
                    "preparation_s": result.get("preparation_s"),
                    **({"http_timings": result["http_timings"]} if "http_timings" in result else {}),
                    "request_sha256": result.get("request_sha256"),
                    "prompt_sha256": result.get("prompt_sha256"),
                    "source_prompt_sha256": result.get("source_prompt_sha256"),
                    "image_sha256": [item["sha256"] for item in image_meta],
                    "images": image_meta,
                    "response": response,
                },
            })
            return base
        except ChoiceUnsupported:
            raise
        except Exception as exc:
            # A transport/protocol failure is not a semantic state.  The
            # collector sees judge_failed and refuses to vote.
            base.update({
                "state": "service_error",
                "states": ["service_error"],
                "reason": ("Link P12a" if link else "Wall Brain") + " 服务错误：%s: %s" % (
                    type(exc).__name__, str(exc)[:160]),
                "judge_failed": "%s: %s" % (type(exc).__name__, str(exc)[:200]),
                "infer_s": time.monotonic() - call_started if call_started is not None else 0.0,
                "finish": "",
                evidence_key: {"state": "service_error", "error": str(exc)[:240]},
            })
            return base
