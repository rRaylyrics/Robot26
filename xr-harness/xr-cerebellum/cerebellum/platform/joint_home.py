"""Application Home composed from public RAP joint actions and measured references."""
import math
import time
from contextlib import contextmanager, ExitStack


@contextmanager
def _home_slot(action_ops, **kwargs):
    # The HTTP admission thread can still hold its run lock for a moment after
    # starting this background body. Only retry clean pre-dispatch contention.
    with ExitStack() as stack:
        for attempt in range(25):
            try:
                slot = stack.enter_context(action_ops._direct_motion_slot(**kwargs))
                break
            except action_ops.ActionError as exc:
                if exc.code not in {'run_busy', 'control_busy'} or attempt == 24:
                    raise
                time.sleep(.08)
        yield slot


def _numbers(values, n=None, positive=False):
    if (not isinstance(values, (list, tuple)) or not values or (n is not None and len(values) != n)
            or any(isinstance(v, bool) or not isinstance(v, (float, int)) or not math.isfinite(v)
                   or (positive and v <= 0) for v in values)):
        raise ValueError('invalid joint Home numeric facts')
    return list(values)


def rows(descriptor):
    caps = descriptor.get('rap_capabilities') or []
    states = {c.get('instance_id') for c in caps if c.get('capability') == 'state'
              and c.get('definition', {}).get('access') == 'read'}
    result = []
    for cap in caps:
        definition = cap.get('definition') or {}
        facts = definition.get('semantics', {}).get('joint_home')
        if not facts or cap.get('capability') != 'move_joints' or definition.get('access') != 'write':
            continue
        try:
            names = facts['joint_names']
            if (facts.get('unit') != 'rad' or facts.get('reference_kind') != 'episode_initial_measured'
                    or not isinstance(names, list) or not names or len(set(names)) != len(names)
                    or any(not isinstance(x, str) or not x for x in names)
                    or cap['instance_id'] not in states):
                continue
            _numbers(facts['velocity_limits_rad_s'], len(names), True)
            _numbers([facts['transition_dt_s'], definition['semantics']['control_dt_s']], 2, True)
            props = definition['input']['properties']
            _numbers([definition['semantics']['default_joint_tolerance_rad']], 1, True)
            if (facts.get('episode_input') not in props or 'joint_positions' not in props
                    or 'commands_sent' not in props.get('completion', {}).get('enum', [])
                    or not facts.get('reference_field') or not facts.get('position_field')):
                continue
            result.append(cap)
        except (ValueError, KeyError, TypeError):
            continue
    return sorted(result, key=lambda c: c['instance_id'])


def path(capabilities, states, duration_s):
    """Interpolate according to declared native transition time and asset velocity."""
    _numbers([duration_s], 1, True)
    plans, count, episodes = [], 1, set()
    for cap in capabilities:
        semantics = cap['definition']['semantics']
        facts = semantics['joint_home']
        state = states[cap['instance_id']]
        ref = state[facts['reference_field']]
        names = facts['joint_names']
        if ref.get('unit') != 'rad' or ref.get('joint_names') != names or not ref.get('source'):
            raise ValueError('joint Home reference has no matching units/order/source')
        episode = state.get('episode_id')
        if not episode or episode != ref.get('episode_id'):
            raise ValueError('joint Home reference episode changed')
        episodes.add(episode)
        start = _numbers(state[facts['position_field']], len(names))
        goal = _numbers(ref['joint_positions'], len(names))
        speeds = _numbers(facts['velocity_limits_rad_s'], len(names), True)
        transition, dt = facts['transition_dt_s'], semantics['control_dt_s']
        count = max(count, math.ceil(duration_s / dt),
                    *(math.ceil(abs(b-a) / (v*transition)) for a,b,v in zip(start, goal, speeds)))
        plans.append((cap, start, goal, episode))
    if not plans or len(episodes) != 1:
        raise ValueError('joint Home requires a complete same-episode reference')
    batches = [[dict(instance_id=cap['instance_id'], capability='move_joints', action={
        'joint_positions': [a+(b-a)*i/count for a,b in zip(start, goal)],
        'completion': 'commands_sent', cap['definition']['semantics']['joint_home']['episode_input']: episode})
        for cap,start,goal,episode in plans] for i in range(1,count+1)]
    return batches, {cap['instance_id']: goal for cap,_,goal,_ in plans}, next(iter(episodes))


def execute(host, task_id, source, duration_s=None):
    """One scoped command owner and one ordered Write; no retries or scene reset."""
    import grpc
    from google.protobuf.json_format import MessageToDict
    from cerebellum_robot.rap_transport import RapTransport
    from cerebellum_robot.rap_protocol import rap_pb2 as pb
    from domains import action_ops
    profile = source.profile_copy()
    caps = rows(profile.get('descriptor') or {})
    pin = source.operation_record()
    request_id = f'platform-home-{task_id}'
    with host._control_guarded(('run',)), action_ops._declared_home_owner(task_id), _home_slot(action_ops,
            address=source.motion_addr, request_id=request_id, purpose='joint_home',
            expected_sources={source.motion_addr: pin}) as slot:
        with grpc.insecure_channel(source.motion_addr) as channel:
            transport = RapTransport(channel, address=source.motion_addr, command_routing=(slot or {}).get('routing'))
            def read():
                frame = transport._once(transport.state.Read,
                    [pb.TargetRef(instance_id=c['instance_id'],capability='state') for c in caps],
                    5., max_age_ms=500, max_skew_ms=100)
                return {s.target.instance_id: MessageToDict(s.values) for s in frame.samples}
            initial = read()
            duration = duration_s if duration_s is not None else host._settings_snapshot().get('home_duration_s')
            batches, goals, episode = path(caps, initial, duration)
            status, elapsed, reason = transport.execute_batches(batches, request_id=request_id,
                timeout=max(60., len(batches)*max(c['definition']['semantics']['control_dt_s'] for c in caps)*2),
                preempt_check=action_ops._preempt_check())
            final = read()
            deadline = time.monotonic() + 5.
            # A resident cache may still contain the frame preceding the last
            # command. When RAP declares progress, wait for its actual applied
            # interval before claiming measured arrival.
            def fresh(states):
                for cap in caps:
                    facts = cap['definition']['semantics']['joint_home']
                    field = facts.get('progress_field')
                    if field:
                        expected = initial[cap['instance_id']][field] + len(batches)*facts['progress_per_interval']
                        if states[cap['instance_id']].get(field, -1) < expected:
                            return False
                return True
            while status.status == 'succeeded' and not fresh(final) and time.monotonic() < deadline:
                time.sleep(.02)
                final = read()
            arms = []
            for cap in caps:
                instance = cap['instance_id']
                state = final[instance]
                measured = _numbers(state[cap['definition']['semantics']['joint_home']['position_field']], len(goals[instance]))
                error = max(abs(a-b) for a,b in zip(measured, goals[instance]))
                tolerance = cap['definition']['semantics'].get('default_joint_tolerance_rad')
                _numbers([tolerance], 1, True)
                ok = status.status == 'succeeded' and fresh(final) and state.get('episode_id') == episode and error <= tolerance
                arms.append(dict(instance_id=instance, ok=ok, joint_error_rad=error, tolerance_rad=tolerance))
            return dict(ok=all(a['ok'] for a in arms), mode='platform_joint_home', arms=arms,
                machine_id=source.machine_id, request_id=request_id, elapsed_ms=elapsed,
                error=status.error or reason or ('' if all(a['ok'] for a in arms) else 'measured Home arrival not confirmed'),
                collision_checking=all(c['definition']['semantics']['joint_home'].get('collision_checking') is True for c in caps))
