# -*- coding: utf-8 -*-
"""Explicit launch data handed to trusted provider builders.

The host (``domains.run_launch``) owns run admission, sentinels, files, env,
process lifecycle and bindings.  A provider only receives the values it needs to
render one argv; it never receives the host module, ``locals()``, live
subprocess handles, credentials beyond the already-admitted per-run VLM key, or
device-write capabilities.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence
from output_language import DEFAULT_OUTPUT_LOCALE
from watcher_registry import DEFAULT_LINK_PROMPT_PROFILE


@dataclass(frozen=True)
class MonitorLaunchContext:
    """Inputs for the independent monitor process (observation only)."""

    python: str
    examples: str
    display: str
    instruction: str
    task: str
    task_id: str
    stop_file: str
    pause_file: str
    monitor_inbox: str
    monitor_params: Mapping[str, Any]
    mid_term_s: float
    monitor_vlm_base_url: str
    monitor_vlm_model: str
    monitor_vlm_api_key: str
    mail_outbox: str
    brain_url: str
    brain_id: str
    watcher_scheme: str
    mail_identity_name: str
    mail_identity_addr: str
    long_memory_builtin: bool
    long_term_midterms: int
    instance_id: str
    output_locale: str = DEFAULT_OUTPUT_LOCALE


@dataclass(frozen=True)
class WatcherLaunchContext:
    """Inputs for one built-in judge process.

    Fields are flat and explicit on purpose: the three shipped heads have
    different wire surfaces, and a builder reads only its own section.
    """

    python: str
    examples: str
    display: str
    task: str
    task_id: str
    watcher_scheme: str
    watcher_type: str
    watcher_states: Sequence[str] | None
    watcher_params: Mapping[str, Any] | None
    # Sentinels / per-run artifacts (host-owned bindings).
    stop_file: str
    pause_file: str
    verdict_file: str
    result_marker: str
    exit_path: str
    log_path: str
    hold_file: str
    takeover_file: str
    takeover_request_file: str
    human_assist_file: str
    correction_file: str
    plan_path: str | None
    run_dir: str
    # Envelope / task metadata.
    brain_url: str
    brain_id: str
    mail_outbox: str
    group_id: str | None
    card_id: str | None
    operator_id: str | None
    # Judge selection / behaviour.
    with_vla: bool
    execution_scheme: str
    takeover_on_error: bool
    enforce_stop: bool | None
    vlm_base_url: str
    vlm_model: str
    vlm_api_key: str
    thinking: bool
    thinking_judge: bool | None
    judge_interval_s: float
    watcher_only_start_delay_s: float
    eff_link_confirm_n: int | None
    eff_link_confirm_window: int | None
    eff_human_confirm_n: int | None
    judge_initial_frame: Any
    long_memory_bridge: bool
    memory_scope: str
    long_memory_root: str
    frames_on: bool
    step_mail: bool
    monitor_inbox: str | None
    correction: bool | None
    mistake_confirm_n: int
    correction_cycles: int
    max_corrections_per_step: int
    home_judge_enabled: bool
    home_judge_tolerance_deg: float
    home_judge_settle_s: float
    home_judge_ref_pos: Sequence[float] | None
    home_judge_pos_tol_m: float
    motion_judge_enabled: bool
    motion_judge_timeout_s: float
    output_locale: str = DEFAULT_OUTPUT_LOCALE
    link_prompt_profile: str = DEFAULT_LINK_PROMPT_PROFILE
