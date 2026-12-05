#!/usr/bin/env python3
'''运行期热配置（RuntimeMixin）：core.runtime_overrides.json 白名单热加载。

从 watcher.py（2026-09 拆分）平移。平台在校验后写文件，子进程仍当不可信数据；endpoint/节奏/thinking/状态圈选/动作蓝图在判定边界生效，scheme 与进程变化只记元数据。
'''

import math
import os
import threading

from . import core
from .core import DEFAULT_STATE_ACTIONS

class RuntimeMixin:
    '''runtime_overrides 白名单应用（原 watcher.py 852-1015 段）。'''

    # ------------------ run-local VLA/Watcher overrides ------------------
    def _runtime_file_key(self):
        """Return an mtime/size fingerprint for ``core.runtime_overrides.json``."""
        path = getattr(self, "runtime_file", None)
        if not path:
            return None
        try:
            stat = os.stat(path)
            return (stat.st_mtime_ns, stat.st_size)
        except OSError:
            return None

    @staticmethod
    def _runtime_number(value, *, integer=False, minimum=None, maximum=None):
        """Best-effort bounded numeric conversion used for untrusted file data."""
        try:
            result = int(value) if integer else float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if isinstance(result, float) and not math.isfinite(result):
            return None
        if minimum is not None and result < minimum:
            return minimum
        if maximum is not None and result > maximum:
            return maximum
        return result

    def _apply_runtime_overrides(self, document):
        """Apply the safe subset of a runtime document to this watcher.

        The platform validates registry-backed VLA ids before writing the file;
        child processes still treat every value as untrusted.  Scheme/process
        changes intentionally remain metadata (next run); endpoint, cadence,
        thinking, state selection and enforcement are safe to take effect at a
        judge boundary.  This method runs under ``_runtime_lock``.
        """
        if not isinstance(document, dict):
            return
        params = document.get("watcher_params")
        params = params if isinstance(params, dict) else {}

        def value_for(name, *aliases):
            for key in (name, *aliases):
                if key in document:
                    return document[key]
            for key in (name, *aliases):
                if key in params:
                    return params[key]
            return None

        # Empty endpoint/model means "clear the override".  Falling back to
        # the launch value keeps a transient API clear operation from crashing
        # the judge; callers can still replace both fields in one CAS patch.
        for name in ("vlm_base_url", "vlm_model"):
            value = value_for(name)
            if isinstance(value, str) and value.strip():
                setattr(self.args, name, value.strip())
            elif value == "" and name in getattr(self, "_runtime_baseline", {}):
                setattr(self.args, name, self._runtime_baseline[name])

        for name in ("thinking", "thinking_judge", "enforce_stop"):
            value = value_for(name)
            if isinstance(value, bool):
                setattr(self.args, name, value)

        value = value_for("watcher_states", "states")
        if value is not None:
            if isinstance(value, str):
                states = {part.strip().lower() for part in value.split(",") if part.strip()}
            elif isinstance(value, (list, tuple, set)):
                states = {str(part).strip().lower() for part in value if str(part).strip()}
            else:
                states = None
            # 判定状态词表与注册表共享；unknown values are ignored
            # rather than widening a state-selection policy unexpectedly.
            allowed = self._judge_state_names()
            if states is not None:
                self.active_states = states & allowed or None
                setattr(self.args, "watcher_states", ",".join(sorted(self.active_states))
                        if self.active_states is not None else "")

        numeric = {
            "judge_interval_s": (False, 0.0, 10.0),
            "judge_hz": (False, 0.1, 10.0),
            "confirm_n": (True, 1, 20),
        }
        for name, (integer, low, high) in numeric.items():
            value = value_for(name)
            if value is None:
                continue
            converted = self._runtime_number(value, integer=integer,
                                             minimum=low, maximum=high)
            if converted is not None:
                setattr(self.args, name, converted)

        # 判据本体不再支持运行期替换（2026-09 取消预设层：Link 只有内置的一套
        # 判据）。热替换整段 prompt 的那条后门随之关闭——判据要改就走代码评审。
        #
        # State/action policy is intentionally runtime-editable.  The server
        # may validate this envelope before writing it; the child still applies
        # only the same small atomic-action vocabulary used by task presets.
        state_actions = value_for("state_actions")
        if isinstance(state_actions, dict):
            allowed_actions = {"silent", "end", "stop", "mail", "takeover", "advance", "correction"}
            parsed = {}
            for state, actions in state_actions.items():
                if (isinstance(state, str) and isinstance(actions, list)
                        and all(isinstance(action, str) and action in allowed_actions
                                for action in actions)):
                    parsed[state] = list(dict.fromkeys(actions))
            if parsed:
                for name, actions in DEFAULT_STATE_ACTIONS.items():
                    parsed.setdefault(name, list(actions))
                self.task.state_actions = parsed
                self.task.supported_states = tuple(parsed)

    def _refresh_runtime_overrides(self, *, force=False):
        """Reload a changed runtime override file, retaining last-known-good data."""
        path = getattr(self, "runtime_file", None)
        if not path or core.runtime_overrides is None:
            return False
        key = self._runtime_file_key()
        lock = getattr(self, "_runtime_lock", None)
        if lock is None:
            lock = self._runtime_lock = threading.RLock()
        with lock:
            if not force and (key is None or key == getattr(self, "_runtime_disk_key", None)):
                return False
            try:
                fresh = core.runtime_overrides.load(path)
            except Exception:
                fresh = None
            if fresh is None:
                # Keep the prior snapshot on a transient partial/corrupt write;
                # leave the key untouched so the next poll retries the read.
                return False
            self._runtime_doc = fresh
            self._runtime_disk_key = key
            self._apply_runtime_overrides(fresh)
            return True
