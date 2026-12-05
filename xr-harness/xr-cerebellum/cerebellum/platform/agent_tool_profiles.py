"""Task tool selection; tool implementations and backend schemas remain provider-owned."""
from __future__ import annotations

import copy
import hashlib
import json

import mcp_wire

ROBOT_TOOLS = (
    'toolset_health', 'robot_describe', 'robot_status', 'robot_get_state',
    'robot_get_obs', 'execute_action', 'robot_get_action_status',
    'robot_env_describe', 'robot_env_state', 'robot_env_score',
    'robot_get_recording', 'execute_policy', 'robot_safe_stop',
)
ROBOT_ROUTES = {
    'toolset_health': 'RAP State / 已配置扩展服务',
    'robot_describe': 'RAP Describe 缓存', 'robot_status': 'RAP State',
    'robot_get_state': 'RAP State', 'robot_get_obs': 'RAP State + MCP 图片',
    'execute_action': 'RAP Motion', 'robot_get_action_status': 'RAP State',
    'robot_env_describe': 'RAP Env Describe 缓存',
    'robot_env_state': 'RAP Env', 'robot_env_score': 'RAP Env',
    'robot_get_recording': '录像只读目录', 'execute_policy': '受限 Python → 已启用机器人工具',
    'robot_safe_stop': '平台安全停止（网关确认，免确认、绕过运行锁）',
}
PLATFORM_TOOLS = (
    'platform_read', 'platform_write', 'platform_control', 'cards', 'attachment',
    'motion_run', 'pipeline', 'look', 'rap', 'motion_action',
    'recording_start', 'recording_stop', 'recording_status',
)
#: System 1 is the embodied surface.  The fine-grained platform grants remain
#: internal grants; the default wire surface is compacted to five names.  Robot
#: tools exist only inside an explicitly frozen profile.
#: DSH/Harness-native tools (bash/read/subagent/...) are intentionally absent:
#: they are System 2 tools and the Cerebellum catalog never advertises or
#: authorizes them.
OBSERVE_ROBOT_TOOLS = (
    'toolset_health', 'robot_describe', 'robot_status', 'robot_get_state',
    'robot_get_obs', 'robot_get_action_status', 'robot_env_describe',
    'robot_env_state', 'robot_env_score', 'robot_get_recording',
)
OBSERVE_PLATFORM_TOOLS = ('platform_read', 'look', 'attachment',
                          'recording_status')
OPERATOR_PLATFORM_TOOLS = (
    'platform_read', 'platform_write', 'platform_control', 'cards',
    'attachment', 'look', 'pipeline',
    'recording_start', 'recording_stop', 'recording_status',
)
PROFILES = {
    'system1-full-v1': ('System1 全量 · 26 工具',
                        {'robot': ROBOT_TOOLS, 'platform': PLATFORM_TOOLS}),
    'system1-robot-v1': ('System1 机器人 · 13 工具', {'robot': ROBOT_TOOLS}),
    'system1-observe-v1': ('System1 观测 · 14 工具',
                           {'robot': OBSERVE_ROBOT_TOOLS,
                            'platform': OBSERVE_PLATFORM_TOOLS}),
    'system1-operator-v1': ('System1 平台操作 · 10 工具',
                            {'platform': OPERATOR_PLATFORM_TOOLS}),
    'system1-platform-v1': ('System1 平台 · 13 工具',
                            {'platform': PLATFORM_TOOLS}),
    'custom': ('自定义', {}),
}
#: Old persisted selections keep working, but only through a System 1 profile.
#: DSH-only instructions are stripped by :func:`normalize` and collapse to the
#: ordinary unprofiled MCP surface.
ALIASES = {
    'robot-direct-v1': 'system1-robot-v1',
    'robot-direct-compute-v1': 'system1-robot-v1',
    'platform-operator-v1': 'system1-operator-v1',
    'legacy-compatible': 'system1-platform-v1',
}
DEFAULT_PROFILE = 'system1-full-v1'
UNIVERSE = {f'{source}:{name}' for source, names in
            (('robot', ROBOT_TOOLS), ('platform', PLATFORM_TOOLS))
            for name in names}
TOOL_NAMES = frozenset(name for _source, name in
                       (identifier.split(':', 1) for identifier in UNIVERSE))

#: Tools whose absence must not make an otherwise safe profile unusable.
#: They stay visible with the provider's reason, but are omitted from the
#: frozen callable set instead of failing the whole task before a model call.
OPTIONAL_ROBOT_TOOLS = frozenset({'robot_get_recording', 'execute_policy'})
#: Env-only reads: the upstream gateway registers them only when the selected
#: RAP backend has an Env (RoboDojo does, a real Desktop does not).  A profile
#: that includes them may omit them on an Env-less runtime with a reason, like
#: the optional recording tool; a custom selection that names one explicitly
#: still fails instead of silently losing it.
ENV_ONLY_ROBOT_TOOLS = frozenset({'robot_env_describe', 'robot_env_state',
                                  'robot_env_score'})
READ_OPS = frozenset({'get', 'list', 'status', 'snapshot', 'describe', 'read', 'show',
                      'health', 'recordings', 'monitor', 'monitor-now',
                      'teleop-status', 'replay-status', 'tasks', 'tasks-list'})
IDENTITY_KEYS = frozenset({'actor', 'owner', 'lock_token', 'runtime', 'runtime_id',
                           'endpoint', 'motion_addr'})


def normalize(value=None):
    """Return a canonical System 1 selection, or ``None`` for the default MCP.

    This is the compatibility boundary for old persisted settings.  Named DSH
    era profiles translate to their System 1 equivalent; ``dsh:*`` IDs are
    stripped from custom selections; a selection made only of DSH tools resets
    to the ordinary unprofiled MCP surface instead of advertising any of them.
    """
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {'profile', 'tools'}:
        raise ValueError('agent_tools 需要 profile 和可选 tools')
    profile = value.get('profile')
    if not isinstance(profile, str) or not profile.strip():
        raise ValueError('未知工具配置')
    profile = ALIASES.get(profile.strip(), profile.strip())
    if profile not in PROFILES:
        raise ValueError('未知工具配置')
    if profile != 'custom':
        if 'tools' in value:
            raise ValueError('逐个选择工具请使用 custom 配置')
        return {'profile': profile}
    names = value.get('tools')
    if not isinstance(names, list) or not names or any(not isinstance(n, str) for n in names):
        raise ValueError('自定义工具需要非空的工具 ID 数组')
    clean = [name for name in names if not name.startswith('dsh:')]
    if not clean:
        # DSH-only configuration: reset to the ordinary MCP default.
        return None
    if len(clean) != len(set(clean)):
        raise ValueError('工具 ID 重复或未知')
    if set(clean) - UNIVERSE:
        raise ValueError('工具 ID 重复或未知')
    return {'profile': 'custom', 'tools': sorted(clean)}


def validate(value=None):
    """Return a canonical selection; custom selections never silently gain tools."""
    if value is None:
        return {'profile': DEFAULT_PROFILE}
    selection = normalize(value)
    if selection is None:
        raise ValueError('该配置只包含面向 System 2 的本地工具；System1 不提供这些工具')
    return selection


def selected_ids(value=None):
    selection = validate(value)
    if selection['profile'] == 'custom':
        return selection['tools']
    return sorted(f'{source}:{name}' for source, names
                  in PROFILES[selection['profile']][1].items() for name in names)


def split_selection(value=None):
    groups = {'robot': [], 'platform': []}
    for identifier in selected_ids(value):
        source, name = identifier.split(':', 1)
        groups[source].append(name)
    return groups


def wire_names(value=None):
    """The exact advertised MCP names; no DSH plugin namespace is applied."""
    groups = split_selection(value)
    return sorted(groups['robot'] + groups['platform'])


def _profile_wire_tools(key):
    """Project one named profile's grants onto the exact advertised names.

    Robot tools keep their identity; platform grants collapse to the same wire
    names ``mcp_wire`` uses for dispatch and for per-row ``wire_name``.  The
    order matches :func:`resolve`: robots first, then compact platform tools.
    """
    groups = PROFILES[key][1]
    return list(groups.get('robot', ())) + mcp_wire.wire_names_for_groups(groups)


def catalog(selection=None, *, refresh=False):
    import platform_mcp
    import robot_tools
    # No saved selection is a real state of its own: the ordinary /mcp surface
    # advertises the five compact wire tools and no profile is in force.  Report
    # that truthfully instead of pretending a profile was selected.
    saved = normalize(selection)
    selection = saved
    profile_defaults = selection is not None and selection['profile'] != 'custom'
    selected = set() if selection is None else set(selected_ids(selection))
    robot = robot_tools.bridge().catalog(refresh=refresh)
    live = {t['name']: t for t in robot.get('tools', [])}
    rows = []
    for name in ROBOT_TOOLS:
        item = live.get(name, {})
        optional_always = bool(item.get('optional')) or name in OPTIONAL_ROBOT_TOOLS
        optional_profile = name in ENV_ONLY_ROBOT_TOOLS
        optional = optional_always or (profile_defaults and optional_profile)
        reason = item.get('reason', '当前执行端未提供')
        if name in ENV_ONLY_ROBOT_TOOLS and item.get('status') in {'disabled', 'unsupported'}:
            reason = '该执行端未提供 Env 后端；环境读取仅环境型执行端（如 RoboDojo）提供'
        rows.append({'id': 'robot:' + name, 'name': name, 'source': 'robot',
                     'wire_name': mcp_wire.wire_name_for(name),
                     'group': '机器人工具', 'label': item.get('label', name),
                     'route': ROBOT_ROUTES[name], 'status': item.get('status', 'unsupported'),
                     'reason': reason,
                     'description': item.get('description', ''),
                     'inputSchema': item.get('inputSchema'),
                     'optional': optional, 'optional_always': optional_always,
                     'optional_profile': optional_profile})
    for spec in platform_mcp.CORE_TOOL_SPECS:
        if spec['name'] not in PLATFORM_TOOLS:
            continue
        rows.append({'id': 'platform:' + spec['name'], 'name': spec['name'], 'source': 'platform',
                     'wire_name': mcp_wire.wire_name_for(spec['name']),
                     'group': '平台工具', 'label': spec['name'], 'route': 'Cerebellum 平台',
                     'status': 'ready', 'reason': 'System1 平台入口；具体操作仍需执行端支持',
                     'description': (spec['fn'].__doc__ or '').strip(), 'inputSchema': spec['schema'],
                     'optional': False})
    # One canonical row per actual MCP name.  Robot and platform names are
    # disjoint by construction and duplicate provider rows are never appended.
    names = [row['name'] for row in rows]
    if len(names) != len(set(names)):
        raise RuntimeError('工具目录出现重复的 MCP 名称')
    for row in rows:
        row['selected'] = row['id'] in selected
    usable = {'ready'}
    missing = [r['id'] for r in rows
               if r['selected'] and r['status'] not in usable and not r['optional']]
    omitted = [{'id': r['id'], 'name': r['name'], 'reason': r['reason'] or '当前执行端未提供'}
               for r in rows
               if r['selected'] and r['status'] not in usable and r['optional']]
    return {'selection': selection,
            'profiles': [
                {'id': key, 'label': label,
                 'tools': selected_ids({'profile': key}) if key != 'custom' else [],
                 **({'wire_tools': _profile_wire_tools(key)} if key != 'custom' else {})}
                for key, (label, _) in PROFILES.items()],
            'aliases': [{'id': key, 'profile': value, 'status': 'mapped'}
                        for key, value in ALIASES.items()],
            'tools': rows,
            'selected_count': len(selected),
            'available_count': sum(1 for r in rows if r['selected'] and r['status'] in usable),
            'missing': missing, 'omitted': omitted,
            'mcp_path': '/mcp', 'header_name': 'X-Tool-Profile',
            # Canonical names an actual header-free /mcp client sees.
            'unprofiled_tools': list(mcp_wire.WIRE_TOOL_NAMES),
            # Stable fine-grained permission IDs remain the UI/selection truth;
            # do not confuse them with the wire names above.
            'unprofiled_tool_ids': list(mcp_wire.UNPROFILED_TOOL_IDS),
            'wire_tools': list(mcp_wire.WIRE_TOOL_NAMES),
            'runtime': robot.get('runtime'), 'endpoint': robot.get('endpoint'),
            'error': robot.get('error', ''), 'applies': 'direct',
            'tool_call_timeout_ms': robot.get('tool_call_timeout_ms')}


def resolve(selection=None):
    """Freeze provider schemas for this task, failing before any model call or motion.

    Version 2 keeps the historical ``groups`` as internal grants and projects an
    independent compact wire list.  Optional provider tools (recording/policy)
    that the selected runtime does not expose are omitted with their reason;
    they are *not* callable because they never enter the frozen groups.
    """
    selection = validate(selection)
    data = catalog(selection)
    if data['missing']:
        raise RuntimeError('所选工具不可用：' + ', '.join(data['missing']))
    usable = {'ready'}
    selected_rows = [r for r in data['tools']
                     if r['selected'] and r['status'] in usable]
    groups = {'robot': [], 'platform': []}
    for row in selected_rows:
        groups[row['source']].append(row['name'])
    robot_specs = [{'name': r['name'], 'description': r['description'],
                    'inputSchema': r['inputSchema']}
                   for r in selected_rows if r['source'] == 'robot']
    provider_hashes = {
        s['name']: hashlib.sha256(json.dumps(s, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        for s in robot_specs
    }
    # Describe concrete callable children, without rewriting provider contracts.
    for spec in robot_specs:
        if spec['name'] == 'execute_policy':
            from robot_toolset_mcp.code_policy import POLICY_TOOLS
            children = sorted(set(groups['robot']) & POLICY_TOOLS)
            import re
            spec['description'] = re.sub(
                r"Use rap\.<tool>\(keyword_arguments\).*?Returns each tool's structured JSON to code\.",
                "Use rap.<tool>(keyword_arguments) with the SAME arguments as these enabled tools: "
                + ', '.join(children) + ". Returns each tool's structured JSON to code.",
                spec['description'], flags=re.S)
    if 'pipeline' in groups['platform']:
        children = [name for name in mcp_wire.wire_names_for_groups(groups) if name != 'pipeline']
        if not children:
            raise RuntimeError('pipeline 需要至少选择一个可编排的平台工具')
    wire_specs = mcp_wire.wire_specs(groups)
    specs = robot_specs + wire_specs
    wire = [spec['name'] for spec in specs]
    frozen = {'version': 2, 'selection': selection, 'groups': groups,
              'wire_names': wire,
              'specs': copy.deepcopy(specs),
              'provider_schema_hashes': provider_hashes,
              'runtime': data['runtime'], 'endpoint': data['endpoint'],
              'omitted': list(data.get('omitted') or [])}
    frozen['sha256'] = hashlib.sha256(json.dumps(frozen, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return frozen


def _norm(value):
    return str(value or '').strip().lower().replace('_', '-').replace(' ', '-')


def _reject_identity_fields(arguments):
    """Reject identity/runtime spoofing, including nested control payloads."""
    for key in IDENTITY_KEYS:
        if key in arguments:
            raise PermissionError(f'Task identity/runtime is assigned by the platform: {key}')
    for container in ('payload', 'params', 'arguments', 'request', 'options'):
        nested = arguments.get(container)
        if isinstance(nested, dict):
            for key in IDENTITY_KEYS:
                if key in nested:
                    raise PermissionError(
                        f'Task identity/runtime is assigned by the platform: {container}.{key}')


def _platform_control_allowed(arguments):
    """Fail closed for control-plane aliases that change execution authority.

    Reads remain available.  ``run.stop`` is the one safety write allowed; all
    runtime/connection/model/policy/lock/catalog mutations must go through the
    operator surface, not an Agent task profile.
    """
    payload = arguments.get('payload') if isinstance(arguments.get('payload'), dict) else {}
    domain = _norm(arguments.get('domain') or arguments.get('resource')
                   or payload.get('domain') or payload.get('resource'))
    operation = _norm(arguments.get('operation') or arguments.get('op')
                      or arguments.get('action') or payload.get('operation')
                      or payload.get('op') or payload.get('action') or 'get')
    if not domain:
        # Empty domain is the lock envelope.  Reads are safe; lease changes are not.
        if operation not in READ_OPS:
            raise PermissionError('The active task cannot change the control-plane lease')
        return
    if operation in READ_OPS:
        return
    if domain == 'watcher' and operation in {
            'observe', 'context', 'judge', 'decide', 'decision'}:
        # The one narrow write an Agent task may perform: submit its own run's
        # watcher judgement.  The control-plane operation itself verifies the
        # run-scoped credential before any reducer mutation; observe/context are
        # the canonical read form of the same domain.
        return
    if domain == 'run' and operation == 'stop':
        # Emergency stop is explicitly allowed and bypasses the run lock.
        return
    raise PermissionError(
        'platform_control cannot change execution authority, runtime, catalog, '
        f'policy or leases from an Agent task (domain={domain}, operation={operation})')


def _canonical_write_path(value):
    """Dispatch's exact platform_write path normalization (see agent_surface)."""
    from domains import agent_surface
    return agent_surface.canonical_write_path(value)


def _canonical_rap_operation(value):
    """Dispatch's exact RAP operation normalization/alias resolution."""
    from domains import rap as rap_domain
    return rap_domain.canonical_rap_operation(value)


def _restricted_write_path(path: str) -> bool:
    return (path in {'system0', 'rap', 'xr', 'agent_tools', 'settings.agent_tools', 'policy'}
            or path.startswith(('system0.', 'rap.', 'xr.', 'agent_tools',
                                'settings.agent_tools', 'policy.')))


def operation_allowed(name, arguments, groups):
    """Constrain platform multiplexers as well as their top-level tool names."""
    # A compact wire call is authorized against the exact legacy tool it maps
    # to.  Translation happens before dispatch, so identity/path/control/rap/
    # pipeline checks below cannot be skipped by using the compact name.
    if name in mcp_wire.MULTIPLEXED_WIRE_TOOLS:
        target, params = mcp_wire.route(name, arguments)
        return operation_allowed(target, params, groups)
    enabled = set(groups.get('platform', [])) | set(groups.get('robot', []))
    if name not in enabled:
        raise PermissionError(f'Tool not enabled for this Agent task: {name}')
    if not isinstance(arguments, dict):
        raise ValueError('Tool arguments must be an object')
    _reject_identity_fields(arguments)
    if name == 'platform_write':
        changes = arguments.get('changes', [])
        # Dispatch accepts one wrapped change object as well as an array.
        if isinstance(changes, dict):
            changes = [changes]
        if not isinstance(changes, list):
            raise ValueError('platform_write.changes must be an object or array')
        for change in changes:
            if not isinstance(change, dict):
                raise ValueError('platform_write.changes entries must be objects')
            raw_path = str(change.get('path') or '')
            path = _canonical_write_path(raw_path)
            if not path:
                raise ValueError('platform_write change requires path')
            if _restricted_write_path(path):
                raise PermissionError(
                    'The active task cannot replace its execution connection, '
                    'tool selection, policy or Harness configuration')
    if name == 'platform_control':
        _platform_control_allowed(arguments)
    if name == 'rap':
        op = _canonical_rap_operation(arguments.get('op'))
        if op in {'register', 'unregister', 'dynamic_tools', 'refresh'}:
            raise PermissionError('The active task cannot change its RAP tool catalog')
    if name == 'pipeline':
        steps = arguments.get('steps', [])
        if not isinstance(steps, list):
            raise ValueError('pipeline.steps must be an array')
        for step in steps:
            step_name, step_args = mcp_wire.pipeline_step(step)
            if mcp_wire.has_pipeline_reference(step_args):
                # Validate the selected tool now. Values from earlier steps are
                # authorized in full immediately before the actual child call.
                names = set(mcp_wire.wire_names_for_groups(groups)) if 'tool' in step else enabled
                if step_name not in names:
                    raise PermissionError(f'Tool not enabled for this Agent task: {step_name}')
                if step_name in mcp_wire.MULTIPLEXED_WIRE_TOOLS:
                    op = step_args.get('op')
                    if not mcp_wire.has_pipeline_reference(op):
                        # Validate the static operation grant even if some params
                        # depend on a previous result. Resolve those params later.
                        target, _ = mcp_wire.route(step_name, {'op': op, 'params': {}})
                        if target not in enabled:
                            raise PermissionError(f'Tool not enabled for this Agent task: {target}')
                _reject_identity_fields(step_args)
            else:
                operation_allowed(step_name, step_args, groups)


def _platform_instructions_v2(groups):
    """Task→op choices for a frozen v2 compact platform tool.

    The schema already restricts the enum; this prose only has to make the two
    one-call reads (snapshot/run_context), the grant-specific card/attachment
    routes, and the direct-queue path obvious before the model starts probing.
    """
    ops = mcp_wire.platform_ops(groups)
    motion_ops = mcp_wire.motion_ops(groups)
    chunks = ["Platform calls: one task per call. Allowed ops: " + ", ".join(ops) + "."]
    if "snapshot" in ops:
        chunks.append(
            'For an access/connectivity question ("can you reach or see the '
            'robot?") or current state, make exactly ONE platform(op="snapshot") '
            'call with no params; it returns frame refs by default. Do not add '
            'look/read/inline pixels unless the user asks for pixels or extra '
            'state, and do not probe cards/registries/settings for a connectivity '
            'question. Report platform/robot reachability and frame readability '
            'separately from permission or ability to command motion.')
    if "run_context" in ops:
        chunks.append(
            'For the latest or a specific task, including recording status and '
            'errors, call platform(op="run_context", params={"task_id": "<id>"}); '
            'omit task_id for the active/latest task. Do not use '
            'read(sections="runs") for this.')
    if "read" in ops:
        chunks.append(
            'For status, task context and current images together, call platform(op="read", '
            'params={"sections":"snapshot,run_context,frames","include_frames":"inline"}) once.')
        if "cards" not in ops:
            chunks.append(
                'For card reads, call platform(op="read", '
                'params={"sections":"cards","limit":5}); cards writes are not '
                'granted.')
        else:
            chunks.append(
                'For card reads, use read(sections="cards"); card management '
                'uses platform(op="cards", ...).')
    if "attachment" in ops:
        chunks.append(
            'For recording package metadata, call platform(op="attachment", '
            'params={"ref":"rec:<id>/manifest","format":"meta"}); omitting format '
            'also defaults to compact meta. Use format="json" only when the full '
            'manifest is required.')
    if any(op in ops for op in
           ("recording_start", "recording_stop", "recording_status")):
        chunks.append(
            'Independent platform recording does not depend on a run: use '
            'platform(op="recording_status") for the current device time window, '
            'platform(op="recording_start", params={"skip_action_wait":true}) to '
            'start (default true=action window only; explicit false=continuous; '
            'optional name), and platform(op="recording_stop", '
            'params={"session_id":"rec-..."}) to stop (session_id optional). '
            'It never starts/stops a run, VLA or robot. '
            'motion(op="action", params={"action":"record_start|record_stop"}) '
            'is RAP device recording, not platform-independent recording.')
    if "run" in motion_ops:
        chunks.append(
            'For an explicit queue-task request, call motion(op="run", '
            'params={"mode":"queue","instruction":"..."}) (use plan for multiple '
            'steps) once with confirm=true when the user has already authorized '
            'it. Omit confirm only when the user asked for a preview, '
            'authorization is unclear, or client policy requires it; the server '
            'then returns requires_confirmation. When the user limits this run '
            'to N cycles, put cycles=N (1-2000) in the same params; an explicit '
            'legacy rounds=N is normalized to the same budget, and conflicting/'
            'non-integer/out-of-range budgets are rejected before dispatch. Do '
            'not edit global settings.cycles for a one-run limit; the receipt\'s '
            'effective.cycles is the budget actually handed to the worker. A '
            'human Watcher reports watcher_backend=null (no model backend), '
            'which is not Kimi judging. Do not run mode="infer" or a separate '
            'VLA inference first, and do not infer card/registry/global settings '
            'edits from the queue request. Direct action rounds and infer '
            'preview_runs keep their existing meanings. Submission remains '
            'subject to the profile grants and current server admission; on an '
            'unknown dispatch outcome, check the run receipt/task_id before '
            'retrying. Existing dry_run/confirm, preview modes and safety-stop '
            'semantics are unchanged.')
    elif "action" in motion_ops:
        chunks.append(
            'motion(op="action", ...) keeps its existing preview/confirm and '
            'safety-stop semantics; queue execution is not granted.')
    return " ".join(chunks)


def _platform_instructions_v1(groups):
    """Grant-aware workflow using the fine-grained names a v1 task advertises.

    Names, specs and permission IDs stay frozen; only this dynamic prose is
    updated so an already-frozen scope does not have to guess the old routes.
    """
    granted = set(groups.get('platform') or ())
    chunks = ["Platform calls: one task per call. Use only the advertised tool names and grants."]
    if "platform_read" in granted:
        chunks.append(
            'For an access/connectivity question ("can you reach or see the '
            'robot?") or current state, make exactly ONE '
            'platform_read(sections="snapshot") call; it returns frame refs by '
            'default. Do not switch to inline pixels or read extra sections '
            'unless the user asks for pixels or extra state, and do not probe '
            'cards/registries/settings for a connectivity question. Report '
            'platform/robot reachability and frame readability separately from '
            'permission or ability to command motion.')
    if "motion_run" in granted:
        chunks.append(
            'For an explicit queue-task request, call motion_run(mode="queue", '
            'instruction="..." or plan=[...]) once with confirm=true when the '
            'user has already authorized it. Omit confirm only when the user '
            'asked for a preview, authorization is unclear, or client policy '
            'requires it; the server then returns requires_confirmation. When '
            'the user limits this run to N cycles, pass the explicit legacy '
            'field rounds=N (1-2000) in the same call; queue mode normalizes it '
            'to the same cycles budget (this frozen v1 schema does not widen). '
            'Conflicting/non-integer/out-of-range budgets are rejected before '
            'dispatch, and the receipt\'s effective.cycles is the budget actually '
            'handed to the worker. Do not edit global settings.cycles for a '
            'one-run limit. A human Watcher reports watcher_backend=null (no '
            'model backend), which is not Kimi judging. Do not run mode="infer" '
            'or a separate VLA inference first, and do not infer card/registry/'
            'global settings edits from the queue request. Direct action rounds '
            'and infer preview_runs keep their existing meanings. Submission '
            'remains subject to this profile\'s grants and current server '
            'admission; on an unknown dispatch outcome, check the run receipt/'
            'task_id before retrying. Existing dry_run/confirm, preview modes '
            'and safety-stop semantics are unchanged.')
    return " ".join(chunks)


def instructions(frozen):
    """Only include provider instructions for tools this task actually offers."""
    groups = frozen['groups']
    chunks = []
    if groups['robot']:
        # The embedded upstream package is added to sys.path by robot_tools
        # (lazy on first import).  A persisted profile/session may initialize
        # /mcp before any catalog call after a restart, so ensure that path
        # exists before importing the provider instruction text.
        import robot_tools
        robot_tools.bridge()
        from robot_toolset_mcp.rap_server import INSTRUCTIONS
        text = INSTRUCTIONS
        # Provider variants mention auxiliary shells that are not Robot MCP tools.
        start = text.find('Use task_shell for repeated')
        end = text.find('Use execute_policy', start)
        if start >= 0 and end >= 0:
            text = text[:start] + text[end:]
        text = text.replace('File and Shell tools remain available for analysis and programming. ', '')
        if set(groups['robot']) != set(ROBOT_TOOLS):
            # This selection uses schema descriptions, not prose suggesting a disabled executor.
            text = 'Read the advertised capability, units and coordinate contracts before acting. Verify measured state and images after motion. Tool transport success is not task success.'
        chunks.append(text)
    if groups['platform']:
        if frozen.get('version') == 2:
            chunks.append(_platform_instructions_v2(groups))
        else:
            # V1 keeps its exact names, specs and permission IDs; only the
            # dynamic workflow prose is refreshed for already-frozen scopes.
            chunks.append(_platform_instructions_v1(groups))
    chunks.append('Available tools for this task: ' + ', '.join(frozen['wire_names']) + '.')
    return '\n\n'.join(chunks)
