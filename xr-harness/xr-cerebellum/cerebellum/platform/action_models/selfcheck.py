"""Read-only RTC admission check using the production observation and model paths."""

import math
import statistics
import time

import grpc

import rtc_stream
from simulation_pacing import paced_world
from cerebellum_robot import action_public, rtc_budget
from cerebellum_robot.platform_observations import ObservationClientError
from cerebellum_robot.robot_rpc import VLAInferenceError, model_observation_snapshot
from cerebellum_robot.vla import model_probe_scope
from data_sources.vla_registry import _rtc_declared
from domains.action_ops import (
    ActionError, _action_backend_payload, _open_rpc, _release_rpc, _srv,
)


def _millis(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
        return value
    return None


def _sample(result, capture_ms, total_ms):
    timing = result.get('server_timing') or {}
    upstream = _millis(result.get('roundtrip_ms'))
    infer = _millis(timing.get('infer_ms'))
    rap = _millis(result.get('application_roundtrip_ms'))
    return {
        'observation_to_prediction_ms': total_ms,
        'capture_ms': capture_ms,
        'application_rap_ms': rap,
        'upstream_roundtrip_ms': upstream,
        'application_overhead_ms': _millis(rap - upstream) if rap is not None and upstream is not None else None,
        'server_infer_ms': infer,
        'server_queue_ms': _millis(timing.get('queue_wait_ms', timing.get('queue_ms'))),
        'upstream_unattributed_ms': _millis(upstream - infer) if upstream is not None and infer is not None else None,
    }


def _rtc_report(metadata, system0_supported, samples, *, device_limit=0, minimum_dt=.005, can_pace=False):
    model_supported = _rtc_declared(metadata)
    contract = rtc_budget.application_contract(metadata)
    measured = max(row['observation_to_prediction_ms'] for row in samples)
    policy = rtc_budget.evaluate(measured, contract) if contract else {}
    if contract and device_limit:
        from rtc_chunk import command_timing
        _, interpolation, control_dt = command_timing(contract['action_dt_s'], min_control_dt_s=minimum_dt)
        limit = rtc_budget.playback_limit(interpolation, device_limit)
        policy = rtc_budget.evaluate_playback(measured, contract, control_dt, limit)
    if not model_supported:
        status, reason = 'serial', 'model_rtc_not_declared'
    elif not system0_supported:
        status, reason = 'serial', 'system0_dense_rtc_unavailable'
    elif contract and can_pace and rtc_budget.fitting_simulation_scale(policy) is not None:
        # A read-only check cannot apply a world clock change or certify a handoff.
        status, reason = 'runtime_check_required', 'simulation_pacing_requires_confirmation'
        policy['proposed_simulation_scale'] = rtc_budget.fitting_simulation_scale(policy)
    elif contract:
        status = 'eligible' if policy['eligible'] else 'serial'
        reason = policy['reason']
    elif metadata.get('application_rtc') and not rtc_stream.supports_continuous_rtc(metadata):
        status, reason = 'serial', 'model_rtc_contract_unavailable'
    else:
        status, reason = 'runtime_check_required', 'runtime_prefix_check_required'
    return {
        **policy, 'status': status, 'reason': reason,
        'eligible': None if status == 'runtime_check_required' else status == 'eligible',
        'model_supported': model_supported, 'system0_supported': system0_supported,
        'measured_total_ms': measured, 'sample_count': len(samples),
    }


def check(payload):
    srv = _srv()

    def selected():
        return srv._system0_execution_id(), srv._system0_motion_addr()

    source = selected()
    backend, option = _action_backend_payload(payload.get('backend'), prediction_only=True)
    rpc = None
    samples = []
    try:
        if srv._run_lock.locked():
            raise ActionError('任务正在运行，空闲时再做 RTC 自检', status=409, code='rtc_check_busy')
        if option.get('transport') == action_public.TRANSPORT:
            # This test submits a real paired observation through the production
            # binding. Detect a known binding conflict before capturing or
            # contacting MaaS, and share the same diagnosis as run admission.
            report = next((r for r in srv._system0_vla_compatibility(source[0])
                           if r['backend_id'] == backend), {})
            binding_error = next((reason['message'] for reason in report.get('reasons', [])
                                  if reason['code'] in ('model_observation_binding_missing',
                                                        'desktop_binding_scoped')), None)
            if binding_error:
                raise ActionError(f'当前 System0 缺少该动作模型需要的观测绑定。{binding_error}',
                                  status=409, code='rtc_check_observation_binding_missing')
        rpc = _open_rpc(option)
        if not rpc.action_model_rap_address:
            raise ActionError('Action 模型 RAP 未就绪', status=503, code='application_rap_unavailable')
        rtc_supported = rpc.supports_continuous_rtc()
        rpc.warmup_action_model(8)
        probe_image_policy = rpc.action_model_image_policy
        if probe_image_policy.get('image_width') == 0:
            from cerebellum_robot.action_rap import model_image_policy
            probe_image_policy = model_image_policy(rpc.action_model_contract, rtc=True)
        with model_probe_scope() as scope:
            # The first prediction opens the private upstream socket. Evaluate
            # the worst of three warm predictions against the negotiated playback budget.
            for index in range(4):
                if selected() != source or rpc.address != source[1] or srv._run_lock.locked():
                    raise ActionError('自检期间执行端或任务状态已改变', status=409, code='rtc_check_source_changed')
                started = time.monotonic()
                observation, state = model_observation_snapshot(rpc._stub, rpc.address,
                    timeout=rpc.timeout_s, image_policy=probe_image_policy)
                captured = time.monotonic()
                result = rpc.send_vla_request('Hold the current pose.', views=observation['jpeg_views'],
                    state=state, timeout_s=12, max_action_steps=32,
                    skip_first_step=bool(option.get('skip_first_step', True)), use_rtc=False,
                    connection_scope=scope)
                if index:
                    samples.append(_sample(result, (captured - started) * 1000,
                                           (time.monotonic() - started) * 1000))
        if selected() != source:
            raise ActionError('自检期间执行端已切换', status=409, code='rtc_check_source_changed')
        limit = getattr(rpc, 'rtc_row_tick_limit', 0)
        if type(limit) is not int:
            limit = 0
        report = _rtc_report(result.get('metadata') or {}, rtc_supported, samples, device_limit=limit,
                             minimum_dt=rpc.rtc_minimum_control_dt_s() if limit else .005,
                             can_pace=bool(paced_world(getattr(srv, "SYSTEM0_BY_ID", {}).get(source[0], {}))))
        stages = {key: [row[key] for row in samples if row[key] is not None] for key in samples[0]}
        return {
            'ok': True, 'backend': backend, 'system0': source[0],
            'robot_executed': False, 'capture_source': observation.get('capture_source'),
            'action_count': result['action_count'], 'model': (result.get('metadata') or {}).get('model'),
            'rtc_check': report,
            'source_embodiment': result.get('source_embodiment'),
            'embodiment_mapping': result.get('embodiment_mapping'),
            'p50_ms': {key: statistics.median(values) if values else None for key, values in stages.items()},
        }
    except (ObservationClientError, VLAInferenceError, grpc.RpcError, TimeoutError) as exc:
        raise ActionError(f'RTC 自检失败：{type(exc).__name__}', status=502, code='rtc_check_failed') from exc
    finally:
        if rpc is not None:
            _release_rpc(rpc)
