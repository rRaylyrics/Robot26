"""Application pacing for declared simulators; never changes physical control dt."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import time
import uuid

from data_sources.data_root import data_path


def _read(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}


def _write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex)
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    os.replace(temp, path)


def settings(system0):
    return _read(data_path('simulation_pacing.json')).get(system0, {'enabled': False, 'maximum': 1.0})


def validate(value):
    if set(value) != {'enabled', 'maximum'} or type(value['enabled']) is not bool:
        raise ValueError('需要 enabled 和 maximum')
    scale = value['maximum']
    if scale != 'unlimited' and (isinstance(scale, bool) or not isinstance(scale, (int, float))
                                or not math.isfinite(scale) or scale <= 0):
        raise ValueError('最高倍率必须为正数或 unlimited')
    return value


def hardware_profile(performance, quality, selected_scene=None):
    """A completed native physics probe, never an idle-render or paced-run guess."""
    initial = performance.get('initial') or {}
    latest = performance.get('latest') or {}
    settings = quality.get('effective_settings') or quality.get('settings') or {}
    levels = ('preview', 'standard', 'high')
    requirements = [settings.get(key) for key in ('preview', 'observation', 'recording')]
    selected = max((value for value in requirements if value in levels), key=levels.index, default='standard')
    pending = {'state': 'awaiting_physics_measurement', 'limit': 1.0, 'quality': selected,
               'reason': '当前场景尚无完整物理解算与渲染自测；空闲渲染或历史 RTC 节奏不能代替'}
    if (initial.get('mode') != 'initial_hold_physics' or not initial.get('fingerprint')
            or initial.get('physics_configuration_changed') is not False
            or latest.get('status') == 'not_measured_for_current_scene'):
        return pending
    hardware = initial.get('hardware') or {}
    if selected_scene and hardware.get('task') != selected_scene:
        return pending
    if (latest.get('hardware') or {}).get('task', hardware.get('task')) != hardware.get('task'):
        return pending
    def positive(value):
        return (isinstance(value, (int, float)) and not isinstance(value, bool)
                and math.isfinite(value) and value > 0)
    rows = [row for row in initial.get('rows') or [] if isinstance(row, dict)
            and row.get('quality') == selected and row.get('requested_time_scale') == 'unlimited'
            and all(positive(row.get(key)) for key in ('control_steps', 'simulated_s', 'wall_s',
                    'achieved_real_time_factor', 'completed_source_frames'))
            and row['control_steps'] >= 4
            and math.isclose(row['achieved_real_time_factor'], row['simulated_s'] / row['wall_s'], rel_tol=.01)]
    if not rows:
        return pending
    # A paced sample only establishes achieved throughput, not the ceiling.
    observed = min(row['achieved_real_time_factor'] for row in rows)
    return {'state': 'measured', 'limit': max(.000001, round(observed * .9, 6)), 'measured_maximum': observed,
            'quality': selected, 'fingerprint': initial['fingerprint'],
            'task': hardware.get('task'), 'sdk_revision': hardware.get('sdk_revision'),
            'measured_at_unix_ns': initial.get('measured_at_unix_ns'),
            'margin': '90% of the native physics + capture engineering sample; not a sustained-task guarantee'}


def read_hardware(profile, world):
    descriptor = profile.get('descriptor') or profile
    caps = {(c.get('instance_id'), c.get('capability')) for c in descriptor.get('rap_capabilities') or []}
    unknown = {'state': 'awaiting_physics_measurement', 'limit': 1.0,
               'reason': '没有当前设备与场景的完整物理自测，暂按最高 1× 配置'}
    address = (profile.get('connection') or {}).get('motion_addr')
    if not address or (world, 'performance_profile') not in caps or (world, 'render_quality') not in caps:
        return unknown
    try:
        from cerebellum_robot import platform_observations as pool
        from cerebellum_robot.rap_v3_protocol import rap_pb2 as pb
        from google.protobuf.json_format import MessageToDict
        request = pb.ReadRequest(targets=[pb.TargetRef(instance_id=world, capability=name)
            for name in ('performance_profile', 'render_quality')], max_age_ms=1000)
        result = pool.native_read(address, request, timeout=3)
        values = {sample.target.capability: MessageToDict(sample.values) for sample in result.samples}
        return hardware_profile(values.get('performance_profile') or {}, values.get('render_quality') or {},
                                descriptor.get('selected_scene'))
    except Exception as exc:
        return {**unknown, 'reason': f'物理自测结果暂不可读：{exc}'}


def budget(window_s, latencies, *, rtc, enabled, maximum, hardware=None):
    requested = maximum if enabled else 1.0
    if not rtc:
        effective = requested
        if hardware is not None:
            effective = hardware['limit'] if requested == 'unlimited' else min(float(requested), hardware['limit'])
        return {'requested': requested, 'effective': effective, 'rtc_limit': None,
                'speed_limit': hardware['limit'] if hardware is not None else None,
                'state': 'rtc_off', 'samples': 0, 'latency_p95_ms': None}
    samples = sorted(x for x in latencies if isinstance(x, (int, float))
                     and not isinstance(x, bool) and math.isfinite(x) and x > 0)
    # A capability-only handshake cannot certify inference throughput. Keep
    # initial acceleration at 1x until real observation->load samples exist.
    latency = samples[math.ceil(len(samples) * .95) - 1] if samples else None
    limit = window_s / (latency * 1.25 + .05) if latency and window_s else 1.0
    effective = limit if requested == 'unlimited' else min(float(requested), limit)
    combined = min(limit, hardware['limit']) if hardware is not None else limit
    effective = min(effective, combined)
    return {'requested': requested, 'effective': round(effective, 6), 'rtc_limit': round(limit, 6),
            'speed_limit': round(combined, 6),
            'state': 'measured' if latency and window_s else 'awaiting_measurement',
            'samples': len(samples), 'latency_p95_ms': round(latency * 1000, 2) if latency else None,
            'prefix_window_ms': round(window_s * 1000, 2) if window_s else None,
            'margin': 'p95 * 1.25 + 50ms; provisional estimate, not a throughput guarantee'}


def configuration(server, system0, rtc, backend):
    """Frozen device/model identity plus read-only model capability negotiation."""
    from system0_devices import execution_id
    if system0 != execution_id(getattr(server, '_system0', {}), server._system0_selected_id()):
        raise ValueError('System0 已改变，请刷新')
    profile = server.SYSTEM0_BY_ID.get(system0, {})
    option = server._vla_backends()['by_id'].get(backend) or {}
    from system0 import dense_rtc_supported
    rtc = bool(rtc and option and dense_rtc_supported(profile))
    return for_profile(system0, profile, rtc, option)


def paced_world(profile):
    descriptor = profile.get('descriptor') or profile
    caps = descriptor.get('rap_capabilities') or []
    declared = {(c.get('instance_id'), c.get('capability'), (c.get('definition') or {}).get('kind')) for c in caps}
    worlds = [d['instance_id'] for d in descriptor.get('rap_devices') or []
              if d.get('type') == 'simulation'
              and (d['instance_id'], 'set_time_scale', 'action') in declared
              and (d['instance_id'], 'clock', 'state') in declared]
    return worlds[0] if len(worlds) == 1 else None


def for_profile(system0, profile, rtc, option):
    world = paced_world(profile)
    if world is None:
        return None
    descriptor = profile.get('descriptor') or profile
    caps = descriptor.get('rap_capabilities') or []
    hardware = read_hardware(profile, world)
    identity = json.dumps(['capture_to_native_load/v1', system0, descriptor.get('runtime_id'),
                           [(c.get('instance_id'), c.get('capability'), c.get('binding_digest')) for c in caps],
                           option.get('id'), option.get('uri'), option.get('preset'), option.get('profile'),
                           hardware.get('fingerprint'), hardware.get('quality')],
                          sort_keys=True)
    key = hashlib.sha256(identity.encode()).hexdigest()
    window = None
    error = None
    if rtc:
        try:
            from action_models.rap import address
            from cerebellum_robot.action_rap import Client
            from cerebellum_robot.vla import warmup_vla_connection
            from data_sources.vla_registry import _rtc_declared
            from rtc_chunk import contract_from_metadata

            endpoint = address()
            if endpoint:
                client = Client(endpoint, option['id'])
                try:
                    metadata = client.warmup(timeout_s=3)
                finally:
                    client.close()
            else:
                metadata = warmup_vla_connection(option.get('uri') or '', timeout_s=3)
            if isinstance(metadata, dict):
                rtc = _rtc_declared(metadata)
                contract = contract_from_metadata(metadata) if rtc else {}
                if contract.get('action_dt_s') and contract.get('delay_limit'):
                    window = contract['action_dt_s'] * contract['delay_limit']
        except Exception as exc:
            error = str(exc)
    config = validate(settings(system0))
    telemetry_path = data_path('simulation_pacing_telemetry/' + key + '.json')
    history = _read(telemetry_path)
    latencies = history.get('latencies_s', []) if time.time() - history.get('updated_at', 0) < 3600 else []
    report = budget(window, latencies, rtc=rtc, hardware=hardware, **config)
    return {'system0': system0, 'simulation_instance': world, 'key': key, 'telemetry_path': telemetry_path,
            'settings': config, 'rtc': rtc, 'window_s': window, 'latencies_s': latencies, 'hardware': hardware,
            'report': report, 'negotiation_error': error,
            'last_run': {k: history.get(k) for k in ('updated_at', 'effective_scale', 'reanchors', 'replacement_handoffs', 'rtc')}}


def save(server, request):
    if (set(request) != {'system0', 'rtc', 'backend', 'enabled', 'maximum'}
            or type(request['rtc']) is not bool or not isinstance(request['system0'], str)
            or not isinstance(request['backend'], str)):
        return {'ok': False, 'error': '无效的仿真节奏配置'}, 400
    if not server._run_lock.acquire(blocking=False):
        return {'ok': False, 'error': '运行中不能修改仿真倍率'}, 409
    try:
        if server._active.get('instruction') is not None or server._teleop_state.get('active'):
            return {'ok': False, 'error': '执行层正在使用中'}, 409
        config = validate({k: request[k] for k in ('enabled', 'maximum')})
        result = configuration(server, request['system0'], request['rtc'], request['backend'])
        if result is None:
            return {'ok': False, 'error': '当前设备未声明世界时钟调节'}, 400
        result['settings'] = config
        result['report'] = budget(result['window_s'], result['latencies_s'], rtc=result['rtc'],
                                  hardware=result.get('hardware'), **config)
        # Saving is a configuration operation. The run applies this frozen
        # policy through its own admitted execution source before motion.
        path = data_path('simulation_pacing.json')
        saved = _read(path);saved[request['system0']] = config;_write(path, saved)
        return {'ok': True, **result}, 200
    except ValueError as exc:
        return {'ok': False, 'error': str(exc)}, 400
    finally:
        server._run_lock.release()


class RuntimePacing:
    def __init__(self, robot, config, log):
        self.robot, self.config, self.log = robot, config, log
        self.latencies = list(config.get('latencies_s') or [])[-64:]
        self.window = config.get('window_s')
        self.current = None
        self.pending = None
        self.reanchors = 0
        self.observations = 0
        self.handoffs = 0
        self.apply()

    def configure(self, window_s):
        self.window = window_s
        # A live, negotiated RTC contract supersedes the read-only launch probe.
        self.config['rtc'] = True
        # Called on fresh model negotiation, before a new RTC stream starts.
        self.apply()

    def apply(self):
        report = budget(self.window, self.latencies, rtc=self.config['rtc'],
                        hardware=self.config.get('hardware'), **self.config['settings'])
        scale = report['effective']
        # Within a run the automatic controller only reduces the pace. A later
        # run may re-evaluate the user's maximum with new measurements.
        if self.current is not None and self.current != 'unlimited':
            scale = min(float(self.current), float(scale))
        if scale != self.current:
            if self.current is not None or not self._already_configured(scale):
                self.robot.set_simulation_time_scale(scale)
            self.current = scale
            self.log('simulation_pacing_applied', effective_scale=scale, **report)
        self.pending = None

    def fit_first_prediction(self, policy):
        from cerebellum_robot.rtc_budget import fitting_simulation_scale
        scale = fitting_simulation_scale(policy) if self.config['rtc'] else None
        if scale is None or not isinstance(self.current, (int, float)) or scale >= self.current:
            return
        try:
            self.robot.set_simulation_time_scale(scale)
        except Exception as exc:
            self.log('simulation_rtc_pacing_unconfirmed', error=str(exc))
            return
        self.current = scale
        self.log('simulation_rtc_prefix_paced', effective_scale=scale,
                 measured_total_ms=policy['measured_total_ms'])

    def _already_configured(self, scale):
        """Skip a redundant Write only after a fresh, shared native clock read."""
        world = self.config.get('simulation_instance')
        address = getattr(self.robot, 'address', None)
        if not isinstance(world, str) or not isinstance(address, str):
            return False
        try:
            from cerebellum_robot import platform_observations as pool
            from cerebellum_robot.rap_v3_protocol import rap_pb2 as pb
            from google.protobuf.json_format import MessageToDict
            if not pool.configured():
                return False
            frame = pool.native_read(address, pb.ReadRequest(targets=[
                pb.TargetRef(instance_id=world, capability='clock')], max_age_ms=100), timeout=1)
            if len(frame.samples) != 1:
                return False
            sample = frame.samples[0]
            age = (time.time_ns()-sample.timestamp_unix_ns)/1e9
            if not 0 <= age <= .5 or sample.timestamp_source != 'native_clock_read_completed':
                return False
            if MessageToDict(sample.values).get('requested_time_scale') != scale:
                return False
            self.robot._stub._simulation_time_scale = scale
            self.log('simulation_pacing_unchanged', effective_scale=scale)
            return True
        except Exception:
            return False

    def observe(self, latency_s, *, rejected=False, accepted=None):
        if not self.config['rtc'] or not math.isfinite(latency_s) or latency_s <= 0:
            return
        self.latencies = [*self.latencies, latency_s][-64:]
        self.observations += 1
        self.handoffs += int((not rejected) if accepted is None else bool(accepted))
        if rejected:
            self.reanchors += 1
            report = budget(self.window, self.latencies, rtc=True, hardware=self.config.get('hardware'), **self.config['settings'])
            # A rare miss outside p95 still needs a corrective response.
            worst = budget(self.window, [max(self.latencies)], rtc=True, hardware=self.config.get('hardware'), **self.config['settings'])
            self.pending = min(report['effective'], worst['effective'])
            if isinstance(self.current, (int, float)):
                self.pending = min(self.pending, self.current * .8)
        if rejected or self.observations % 8 == 0:
            self.flush()

    def flush(self):
        try:
            _write(self.config['telemetry_path'], {'updated_at': time.time(), 'latencies_s': self.latencies,
                   'effective_scale': self.current, 'reanchors': self.reanchors,
                   'replacement_handoffs': self.handoffs, 'rtc': self.config['rtc']})
        except OSError as exc:
            self.log('simulation_pacing_telemetry_error', error=str(exc))

    def recover(self, *, force=False):
        if not self.config['rtc']:
            return
        if force and self.pending is None:
            report = budget(self.window, self.latencies, rtc=True, hardware=self.config.get('hardware'), **self.config['settings'])
            self.pending = report['effective']
            if isinstance(self.current, (int, float)):
                self.pending = min(self.pending, self.current * .8)
            self.reanchors += 1
        if self.pending is not None:
            # Called only after the old RTC session has stopped. set_time_scale
            # remains an ordinary declared RAP action with its own resource.
            scale = self.pending
            self.robot.set_simulation_time_scale(scale)
            self.current = scale
            self.pending = None
            self.log('simulation_pacing_reduced', effective_scale=scale, reanchors=self.reanchors)
            self.flush()

    def close(self):
        self.flush()
        # The RTC ceiling belongs to this run. Idle/Home and the next non-RTC
        # consumer use the user's world preference, not a leftover RTC cap.
        requested = budget(None, [], rtc=False, hardware=self.config.get('hardware'),
                           **self.config['settings'])['effective']
        if requested != self.current:
            try:
                self.robot.set_simulation_time_scale(requested)
                self.log('simulation_pacing_restored', requested_scale=requested)
            except Exception as exc:
                self.log('simulation_pacing_restore_failed', error=str(exc))
