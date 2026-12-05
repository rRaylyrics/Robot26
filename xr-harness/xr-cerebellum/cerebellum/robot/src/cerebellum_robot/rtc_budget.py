"""Shared scheduling inputs for Action contracts advertised over RAP."""

import math


def _number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def application_contract(metadata):
    contract = metadata.get('application_rtc')
    if not isinstance(contract, dict) or contract.get('enabled') is False or metadata.get('rtc') is False:
        return None
    if contract.get('execution_requires') != 'dense_rtc_v1':
        return None
    period = contract.get('action_dt_s')
    steps = contract.get('max_inference_delay')
    margin = contract.get('latency_margin_ms')
    trigger = contract.get('trigger_steps')
    if (not isinstance(contract.get('protocol'), str) or not contract['protocol']
            or not _number(period) or period <= 0
            or type(steps) is not int or not 0 < steps <= 256
            or not _number(margin) or not 0 <= margin < steps * period * 1000
            or type(trigger) is not int or not 0 < trigger <= 256):
        return None
    return contract


def measured_latency(result):
    fields = (result.get(key) for key in ('observation_to_prediction_ms',
                                          'application_roundtrip_ms', 'roundtrip_ms'))
    return max((value for value in fields if _number(value) and value >= 0), default=float('inf'))


def evaluate(roundtrip_ms, contract):
    steps = contract['max_inference_delay']
    period = contract['action_dt_s']
    margin = contract['latency_margin_ms']
    budget = steps * period * 1000
    effective_limit = budget - margin
    measured = _number(roundtrip_ms) and roundtrip_ms >= 0
    eligible = measured and roundtrip_ms <= effective_limit
    reason = ('latency_within_budget' if eligible else 'latency_exceeds_model_prefix_budget'
              if measured else 'latency_unmeasured')
    return dict(model_supported=True, protocol=contract['protocol'], max_delay_steps=steps,
                row_dt_s=period, budget_ms=budget, measured_total_ms=roundtrip_ms if measured else None,
                margin_ms=margin, effective_limit_ms=effective_limit, eligible=eligible, reason=reason)


def playback_limit(interpolation, device_limit):
    """Use explicit row timing only within the joint capability of the targets."""
    if type(device_limit) is not int or device_limit <= interpolation:
        return 0
    return device_limit


def evaluate_playback(measured_ms, contract, control_dt_s, row_tick_limit, *, simulation_scale=1.0):
    """Compare wall latency with the wall duration of a legal device prefix."""
    policy = evaluate(measured_ms, contract)
    if not row_tick_limit and simulation_scale == 1:
        return policy
    row_s = row_tick_limit * control_dt_s if row_tick_limit else contract['action_dt_s']
    playback_row_ms = row_s * 1000 / simulation_scale
    budget = contract['max_inference_delay'] * playback_row_ms
    eligible = _number(measured_ms) and 0 <= measured_ms <= budget - contract['latency_margin_ms']
    return {**policy, 'model_budget_ms': policy['budget_ms'], 'budget_ms': budget,
            'simulation_time_scale': simulation_scale,
            'playback_row_limit_ms': playback_row_ms, 'eligible': eligible,
            'effective_limit_ms': budget - contract['latency_margin_ms'],
            'reason': ('latency_within_playback_budget' if eligible else 'latency_exceeds_playback_budget')}


def fitting_simulation_scale(policy):
    """A proposed world pace. Admission still requires the device to accept it."""
    latency = policy['measured_total_ms']
    if policy['eligible'] or latency is None or latency <= 0:
        return None
    simulated_window_ms = policy['budget_ms'] * policy.get('simulation_time_scale', 1.0)
    return simulated_window_ms / (1.25 * latency + max(50.0, policy['margin_ms']))
