"""Additive next-task native context persistence (P1/P2).

Only ``system0.json['native_context']`` is owned here.  Legacy execution
selection (``system0`` / master / slave / provider / settings / unknown keys)
is never rewritten or interpreted as an active pin.

Read-only consumers may use ``default_native_machine_id(record)`` or
``read_default_native_machine_id(path)``.  Both return ``None`` in legacy mode
so the caller deliberately falls back to its old execution default.
"""
from __future__ import annotations

import math
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Callable

from data_sources import json_store
from data_sources.registered_targets import (
    RegisteredTarget,
    RegisteredTargetError,
    public_pin,
    public_target,
    resolve_registered_target,
)

NATIVE = "native"
LEGACY = "legacy_bimanual"
SCHEMA_VERSION = 1


class NativeContextError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)
        super().__init__(self.message)

    def selection_error(self) -> dict:
        return {"code": self.code, "message": self.message, "status": self.status}

    def payload(self) -> dict:
        return {
            "ok": False,
            "scope": "next_task",
            "code": self.code,
            "error": self.message,
            "selection_error": self.selection_error(),
        }


@dataclass(frozen=True)
class NativeContextState:
    mode: str
    selected_machine_id: str | None
    revision: int
    schema_version: int
    updated_at: float | None
    present: bool
    valid: bool
    error: dict | None = None


def _invalid(message: str) -> NativeContextState:
    return NativeContextState(
        mode=LEGACY,
        selected_machine_id=None,
        revision=0,
        schema_version=SCHEMA_VERSION,
        updated_at=None,
        present=True,
        valid=False,
        error={"code": "invalid_native_context", "message": message},
    )


def parse_native_context(record: Mapping | None) -> NativeContextState:
    """Parse only the additive key; a missing key is legacy, not an error."""
    if not isinstance(record, Mapping) or "native_context" not in record:
        return NativeContextState(
            mode=LEGACY,
            selected_machine_id=None,
            revision=0,
            schema_version=SCHEMA_VERSION,
            updated_at=None,
            present=False,
            valid=True,
            error=None,
        )
    native = record.get("native_context")
    if not isinstance(native, Mapping):
        return _invalid("native_context must be an object")
    schema = native.get("schema_version")
    if isinstance(schema, bool) or not isinstance(schema, int) or schema != SCHEMA_VERSION:
        return _invalid("native_context.schema_version must be 1")
    mode = native.get("mode")
    if mode not in (NATIVE, LEGACY):
        return _invalid("native_context.mode must be native or legacy_bimanual")
    revision = native.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        return _invalid("native_context.revision must be a non-negative integer")
    selected = native.get("selected_machine_id")
    if selected is not None and (not isinstance(selected, str) or not selected.strip()):
        return _invalid("native_context.selected_machine_id must be a non-empty string or null")
    if mode == NATIVE and not selected:
        return _invalid("native_context.selected_machine_id is required in native mode")
    updated_at = native.get("updated_at")
    if updated_at is not None and (
            isinstance(updated_at, bool) or not isinstance(updated_at, (int, float))
            or not math.isfinite(float(updated_at))):
        return _invalid("native_context.updated_at must be a finite number or null")
    return NativeContextState(
        mode=mode,
        selected_machine_id=selected.strip() if isinstance(selected, str) else None,
        revision=revision,
        schema_version=SCHEMA_VERSION,
        updated_at=float(updated_at) if updated_at is not None else None,
        present=True,
        valid=True,
        error=None,
    )


def default_native_machine_id(record: Mapping | None) -> str | None:
    """Pure next-task default; legacy deliberately returns None.

    An invalid persisted key raises instead of silently falling back to the old
    execution default: the caller must surface a selection error.
    """
    state = parse_native_context(record)
    if not state.valid:
        raise NativeContextError(
            503, "invalid_native_context",
            (state.error or {}).get("message") or "invalid native_context")
    if state.mode == NATIVE and state.selected_machine_id:
        return state.selected_machine_id
    return None


def read_default_native_machine_id(
        path, *, read_dict: Callable[[Any], dict | None] = json_store.read_dict
) -> str | None:
    """Missing file means legacy; an existing unreadable/non-object file raises."""
    if not os.path.exists(path):
        return None
    record = read_dict(path)
    if record is None:
        raise NativeContextError(
            503, "system0_store_unavailable",
            "system0.json exists but is not a readable object")
    return default_native_machine_id(record)


def _validate_expected_revision(value) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise NativeContextError(
            400, "invalid_revision",
            "expected_revision must be a non-negative integer")
    return value


class NativeContextStore:
    """Read-latest merge writer; the caller owns the process lock."""

    def __init__(self, path, *, read_dict=json_store.read_dict,
                 write_json=json_store.write_json, now=time.time):
        self.path = path
        self._read_dict = read_dict
        self._write_json = write_json
        self._now = now

    def _read_latest(self) -> dict:
        record = self._read_dict(self.path)
        if record is None:
            if os.path.exists(self.path):
                raise NativeContextError(
                    503, "system0_store_unavailable",
                    "system0.json exists but is not a readable object")
            return {}
        if not isinstance(record, Mapping):
            raise NativeContextError(
                503, "system0_store_unavailable",
                "system0.json top level is not an object")
        return dict(record)

    def load(self) -> NativeContextState:
        return parse_native_context(self._read_latest())

    def _write(self, record: Mapping) -> None:
        directory = os.path.dirname(str(self.path)) or "."
        try:
            os.makedirs(directory, exist_ok=True)
            self._write_json(self.path, record, fsync=True)
        except (OSError, TypeError) as exc:
            raise NativeContextError(
                503, "system0_store_write_failed",
                f"system0.json write failed: {type(exc).__name__}") from exc

    @staticmethod
    def _check_revision(current: int, expected: int | None) -> None:
        if expected is not None and (
                isinstance(expected, bool) or not isinstance(expected, int)
                or expected < 0):
            raise NativeContextError(
                400, "invalid_revision",
                "expected_revision must be a non-negative integer")
        if expected is not None and expected != current:
            raise NativeContextError(
                409, "revision_conflict",
                f"expected revision {expected}, current revision {current}")

    def select(self, machine_id: str, expected_revision: int | None = None) -> NativeContextState:
        record = self._read_latest()
        state = parse_native_context(record)
        self._check_revision(state.revision, expected_revision)
        record["native_context"] = {
            "schema_version": SCHEMA_VERSION,
            "mode": NATIVE,
            "selected_machine_id": machine_id,
            "revision": state.revision + 1,
            "updated_at": float(self._now()),
        }
        self._write(record)
        return parse_native_context(record)

    def clear(self, expected_revision: int | None = None) -> NativeContextState:
        record = self._read_latest()
        state = parse_native_context(record)
        self._check_revision(state.revision, expected_revision)
        record["native_context"] = {
            "schema_version": SCHEMA_VERSION,
            "mode": LEGACY,
            "selected_machine_id": None,
            "revision": state.revision + 1,
            "updated_at": float(self._now()),
        }
        self._write(record)
        return parse_native_context(record)


def _srv() -> Any:
    import sys

    return sys.modules["server"]


def _store() -> NativeContextStore:
    return NativeContextStore(_srv().SYSTEM0_PATH)


def _state_payload(state: NativeContextState,
                   target: RegisteredTarget | None = None,
                   error: dict | None = None) -> dict:
    selected = (state.selected_machine_id
                if state.valid and state.mode == NATIVE else None)
    pin = public_pin(target) if target is not None else None
    return {
        "ok": True,
        "scope": "next_task",
        "mode": state.mode,
        "schema_version": SCHEMA_VERSION,
        "revision": state.revision,
        "next_machine_id": selected,
        "next_target": public_target(target) if target is not None else None,
        "pin": pin,
        "source_epoch": pin.get("source_epoch") if pin is not None else None,
        "selection_error": error,
        "updated_at": state.updated_at,
    }


def _target_error(exc: RegisteredTargetError) -> dict:
    return {"code": exc.code, "message": exc.message, "status": exc.status}


def _read_state_locked() -> NativeContextState:
    with _srv().SYSTEM0_LOCK:
        return _store().load()


def _remember_native_context(state: NativeContextState) -> None:
    _srv()._system0["native_context"] = {
        "schema_version": SCHEMA_VERSION,
        "mode": state.mode,
        "selected_machine_id": state.selected_machine_id,
        "revision": state.revision,
        "updated_at": state.updated_at,
    }


def _native_context_get_payload() -> dict:
    state = _read_state_locked()
    error = state.error
    target = None
    if (state.valid and state.mode == NATIVE and state.selected_machine_id):
        try:
            target = resolve_registered_target(
                _srv().SYSTEM0_REGISTRY, state.selected_machine_id)
        except RegisteredTargetError as exc:
            # Keep the persisted machine id; never auto-select Desktop.
            error = _target_error(exc)
    return _state_payload(state, target, error)


def _native_context_select_payload(req: dict) -> tuple[dict, int]:
    try:
        if not isinstance(req, Mapping):
            raise NativeContextError(
                400, "invalid_request", "request body must be an object")
        machine_id = req.get("machine_id")
        if not isinstance(machine_id, str) or not machine_id.strip():
            raise NativeContextError(
                400, "invalid_machine_id", "machine_id must be a non-empty string")
        expected = _validate_expected_revision(req.get("expected_revision"))
        machine_id = machine_id.strip()
        try:
            target = resolve_registered_target(
                _srv().SYSTEM0_REGISTRY, machine_id)
        except RegisteredTargetError as exc:
            return {
                "ok": False,
                "scope": "next_task",
                "code": exc.code,
                "error": exc.message,
                "selection_error": _target_error(exc),
            }, exc.status
        with _srv().SYSTEM0_LOCK:
            state = _store().select(machine_id, expected)
            _remember_native_context(state)
        return _state_payload(state, target, None), 200
    except NativeContextError as exc:
        return exc.payload(), exc.status


def _native_context_clear_payload(req: dict) -> tuple[dict, int]:
    try:
        if not isinstance(req, Mapping):
            raise NativeContextError(
                400, "invalid_request", "request body must be an object")
        expected = _validate_expected_revision(req.get("expected_revision"))
        with _srv().SYSTEM0_LOCK:
            state = _store().clear(expected)
            _remember_native_context(state)
        return _state_payload(state, None, None), 200
    except NativeContextError as exc:
        return exc.payload(), exc.status


def _native_context_default_machine_id() -> str | None:
    """No separate "next task device" default: System0 主从 is the only switch.

    2026-11-14 用户定调：顶栏「下一任务执行设备」已删除，执行/观测/录制只跟随
    System0 面板的从端选择。这里保留同名访问器是为了兼容既有导入点（run
    admission、RAP、Home、独立录制）；返回 None 即沿用历史「按已选从端解析」
    路径，不再读取 system0.json 里的 native_context 遗留选择。
    """
    return None
