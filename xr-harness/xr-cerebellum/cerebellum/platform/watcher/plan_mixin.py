#!/usr/bin/env python3
'''指令清单读口（PlanMixin）：plan 热重载、状态词表、状态动作蓝图。

从 watcher.py（2026-09 拆分）平移。本进程是 plan 文件的单写者（_plan_lock 串行化）；原子替换保证读者看到完整文档，坏文件保留 last-known-good。
'''

import os

from . import core
from .core import DEFAULT_STATE_ACTIONS, JUDGE_STATES

class PlanMixin:
    '''指令清单读取与状态语义（原 watcher.py 1017-1138 段）。'''

    # ------------------ 指令清单 / 纠错（contract §4.2） ------------------
    def _plan_file_key(self):
        """Return an mtime/size fingerprint for the shared Plan file."""
        plan_file = getattr(self, "plan_file", None)
        if not plan_file:
            return None
        try:
            stat = os.stat(plan_file)
            return (stat.st_mtime_ns, stat.st_size)
        except OSError:
            return None

    def _refresh_plan_if_changed(self):
        """Hot-reload a Plan edited by the runtime API/another Agent.

        Atomic replacement means readers see a complete document.  A transient
        missing/corrupt file keeps the last known-good plan and retries on the
        next poll, so an edit cannot blank a motion instruction.
        """
        plan_file = getattr(self, "plan_file", None)
        if not plan_file:
            return
        key = self._plan_file_key()
        lock = getattr(self, "_plan_lock", None)
        if lock is None:
            return
        with lock:
            if key is None or key == getattr(self, "_plan_disk_key", None):
                return
            fresh = core.instruction_plan.load(plan_file)
            if fresh is not None:
                old_plan = getattr(self, "_plan", None)
                self._plan = fresh
                self._plan_disk_key = key
                # Runtime/API edits can replace the active target without going
                # through _advance_step or correction handlers.  Treat such an
                # identity change exactly like a boundary; retain known base
                # frames, but arm a fresh capture for a newly selected target.
                old_target = (
                    (old_plan.get("active"),
                     (old_plan.get("correction") or {}).get("episode")
                     if isinstance(old_plan, dict) and isinstance(old_plan.get("correction"), dict)
                     else None)
                    if isinstance(old_plan, dict) else None)
                new_target = (
                    (fresh.get("active"),
                     (fresh.get("correction") or {}).get("episode")
                     if isinstance(fresh.get("correction"), dict) else None))
                if old_target != new_target:
                    self._set_initial_target(*new_target, capture=True)

    def _correction_enabled(self):
        """纠错的运行时有效开关：请求开关 AND 统一停机权。影子模式（--no-enforce-stop）
        是纯观察者——不推进子步、也不注入纠偏指令，只记录，与契约的「停机权 = 判定对
        物理的任何影响」语义一致。"""
        return bool(getattr(self.args, "correction", False)) and bool(
            getattr(self.args, "enforce_stop", False))

    def _state_actions(self, state):
        """Configured atomic actions for a normalized judge state."""
        actions = getattr(self.task, "state_actions", None)
        if isinstance(actions, dict) and state in actions:
            return tuple(actions[state])
        return tuple(DEFAULT_STATE_ACTIONS.get(state, ("silent",)))

    def _judge_state_names(self):
        actions = getattr(self.task, "state_actions", None)
        return set(actions) if isinstance(actions, dict) else set(JUDGE_STATES)

    def _state_relations(self):
        raw = getattr(self.task, "state_relations", None)
        if not isinstance(raw, dict):
            return {"coexist": (), "exclusive": ()}
        return {
            kind: tuple(tuple(pair) for pair in (raw.get(kind, []) if isinstance(raw.get(kind, []), (list, tuple)) else [])
                        if isinstance(pair, (list, tuple)) and len(pair) == 2)
            for kind in ("coexist", "exclusive")
        }

    def _normalize_judge_states(self, value):
        """Normalize optional VLM multi-state output and enforce configured relations."""
        names = self._judge_state_names()
        if isinstance(value, list):
            states = [str(item).strip().lower() for item in value if str(item).strip()]
        else:
            states = [str(value or "ongoing").strip().lower()]
        if not states:
            states = ["ongoing"]
        if "incomplete" in states:
            states = ["ongoing" if state == "incomplete" else state for state in states]
        states = list(dict.fromkeys(state for state in states if state in names)) or ["ongoing"]
        relations = self._state_relations()
        exclusive = {frozenset(pair) for pair in relations.get("exclusive", ())}
        if any(pair.issubset(states) for pair in exclusive):
            conflict = next(pair for pair in exclusive if pair.issubset(states))
            return ["ongoing"], f"状态互斥冲突（{'、'.join(sorted(conflict))}），按 ongoing 继续观察"
        allowed = {frozenset(pair) for pair in relations.get("coexist", ())}
        if len(states) > 1:
            pairs = [frozenset((a, b)) for i, a in enumerate(states)
                     for b in states[i + 1:]]
            if any(pair not in allowed for pair in pairs):
                return ["ongoing"], "状态组合未声明为可共存，按 ongoing 继续观察"
        return states, ""

    def _state_policy_prompt(self, prompt):
        """Remove disabled correction prose and advertise the editable state vocabulary."""
        names = self._judge_state_names()
        if "mistake" not in names and not self._correction_enabled():
            prompt = "\n".join(line for line in prompt.splitlines()
                                  if "mistake" not in line.lower() and "correction" not in line.lower())
        states = "|".join(sorted(names))
        prompt = prompt.replace("complete|ongoing|mistake|error", states)
        relations = self._state_relations()
        coexist = [" + ".join(pair) for pair in relations.get("coexist", ())]
        exclusive = [" × ".join(pair) for pair in relations.get("exclusive", ())]
        relation_line = (f"\nStates may coexist (return them in optional states array): {', '.join(coexist)}."
                         if coexist else "\nNo state pairs are configured to coexist.")
        relation_line += (f" Mutually exclusive pairs: {', '.join(exclusive)}."
                          if exclusive else " No mutually exclusive state pairs are configured.")
        return (prompt + f"\nReturn JSON with primary state as exactly one of: {states}; "
                "you may also return states as an array for simultaneous states. "
                "Only the configured state/action blueprint is executable." + relation_line)
