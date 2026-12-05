"""Focused System1 direct-MCP catalog/profile and security checks.

No Harness server, DSH plugin, external preset directory, live robot, or motion
is involved.  The lock here is the contract that the Cerebellum HTTP MCP
surface advertises System1 embodied tools only and that each X-Tool-Profile is
an exact frozen allowlist.
"""
from concurrent.futures import ThreadPoolExecutor
import asyncio
import json
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

import agent_tool_profiles as profiles
import agent_mcp
import mcp_wire
import platform_mcp
import robot_tools
import system1_tool_profiles as store


@pytest.fixture
def live(monkeypatch):
    robot_tools.bridge()
    data = {'runtime': 'sim', 'endpoint': 'localhost:50055', 'tools': [
        {'name': name, 'status': 'ready', 'description': name,
         'inputSchema': {'type': 'object', 'properties': {}}}
        for name in profiles.ROBOT_TOOLS]}
    monkeypatch.setattr(robot_tools, 'bridge', lambda: SimpleNamespace(
        catalog=lambda **kwargs: data))
    return data


@pytest.fixture
def profile_root(tmp_path, monkeypatch):
    monkeypatch.setenv('CEREBELLUM_DATA_ROOT', str(tmp_path))
    return tmp_path


def _names(value):
    return [item['name'] for item in value['result']['tools']]


def test_catalog_is_truthful_and_has_one_row_per_mcp_name(live):
    data = profiles.catalog()
    assert data['selection'] is None
    assert data['selected_count'] == 0
    assert data['missing'] == [] and data['omitted'] == []
    assert len(data['tools']) == 26
    assert len({row['name'] for row in data['tools']}) == 26
    assert {row['source'] for row in data['tools']} == {'robot', 'platform'}
    assert not any(row['id'].startswith('dsh:') for row in data['tools'])
    assert all(not row['selected'] for row in data['tools'])
    assert data['mcp_path'] == '/mcp' and data['header_name'] == 'X-Tool-Profile'
    assert {item['id'] for item in data['profiles']} == {
        'system1-full-v1', 'system1-robot-v1', 'system1-observe-v1',
        'system1-operator-v1', 'system1-platform-v1', 'custom'}
    assert {item['id']: item['profile'] for item in data['aliases']} == {
        'robot-direct-v1': 'system1-robot-v1',
        'robot-direct-compute-v1': 'system1-robot-v1',
        'platform-operator-v1': 'system1-operator-v1',
        'legacy-compatible': 'system1-platform-v1',
    }
    assert 'bash' not in json.dumps(data, ensure_ascii=False)


def test_no_dsh_name_is_ever_advertised_or_authorized(live):
    for key in profiles.PROFILES:
        selection = {'profile': key}
        if key == 'custom':
            selection = {'profile': 'custom',
                         'tools': ['robot:robot_get_state', 'platform:platform_read']}
        frozen = profiles.resolve(selection)
        assert 'dsh' not in frozen['groups']
        allowed = set(profiles.ROBOT_TOOLS) | set(__import__('mcp_wire').WIRE_TOOL_NAMES)
        assert set(frozen['wire_names']) <= allowed
        assert not any(name in {'bash', 'read', 'ask_user_question', 'subagent',
                                'workflow', 'write'} for name in frozen['wire_names'])

    # Unprofiled /mcp is the ordinary ten platform tools (plus live RAP tools).
    import agent_mcp as mcp
    original = mcp._rap_tools
    mcp._rap_tools = lambda *a, **k: []
    try:
        result, _ = mcp.rpc({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        names = set(_names(result))
        assert names == {'platform', 'motion', 'look', 'rap', 'pipeline'}
        assert not any(name in {'bash', 'read', 'ask_user_question', 'subagent',
                                'workflow', 'write'} for name in names)
    finally:
        mcp._rap_tools = original


def test_server_never_authorizes_a_dsh_native_name(live, profile_root):
    prepared = store.prepare({'profile': 'system1-full-v1'})
    result, _ = agent_mcp.rpc({
        'id': 1, 'method': 'tools/call',
        'params': {'name': 'bash', 'arguments': {}}},
        tool_profile=prepared['header_value'])
    assert result['result']['isError'] is True
    assert 'PermissionError' in result['result']['content'][0]['text']
    # The unprofiled surface does not know the name either.
    result, _ = agent_mcp.rpc({
        'id': 2, 'method': 'tools/call',
        'params': {'name': 'ask_user_question', 'arguments': {}}})
    assert result['result']['isError'] is True
    assert 'unknown_tool' in json.dumps(result['result'], ensure_ascii=False)


def test_named_aliases_translate_and_dsh_custom_resets(live):
    assert profiles.normalize({'profile': 'robot-direct-v1'}) == {
        'profile': 'system1-robot-v1'}
    assert profiles.normalize({'profile': 'robot-direct-compute-v1'}) == {
        'profile': 'system1-robot-v1'}
    assert profiles.normalize({'profile': 'platform-operator-v1'}) == {
        'profile': 'system1-operator-v1'}
    assert profiles.normalize({'profile': 'legacy-compatible'}) == {
        'profile': 'system1-platform-v1'}
    assert profiles.normalize({'profile': 'custom', 'tools': [
        'dsh:bash', 'robot:robot_get_state']}) == {
        'profile': 'custom', 'tools': ['robot:robot_get_state']}
    assert profiles.normalize({'profile': 'custom', 'tools': ['dsh:bash']}) is None
    assert profiles.validate(None) == {'profile': 'system1-full-v1'}
    with pytest.raises(ValueError):
        profiles.validate({'profile': 'custom', 'tools': ['dsh:bash']})


@pytest.mark.parametrize('value', [
    {}, [], {'profile': 'unknown'}, {'profile': 'custom', 'tools': []},
    {'profile': 'custom', 'tools': ['robot:bash']},
    {'profile': 'custom', 'tools': ['robot:robot_get_state',
                                    'robot:robot_get_state']},
])
def test_invalid_selection_fails_closed(value):
    with pytest.raises(ValueError):
        profiles.validate(value)


def test_dsh_only_saved_setting_gracefully_resets(live, tmp_path, monkeypatch):
    from data_sources import settings_store
    selection = {'profile': 'custom', 'tools': ['dsh:bash', 'dsh:read']}
    assert settings_store._sanitize_settings({'agent_tools': selection})[
        'agent_tools'] is None
    path = tmp_path / 'settings.json'
    path.write_text(json.dumps({'agent_tools': selection, 'cycles': 10}))
    monkeypatch.setattr(settings_store, 'SETTINGS_PATH', str(path))
    loaded = settings_store._load_settings()
    assert loaded['agent_tools'] == selection
    data = profiles.catalog(loaded['agent_tools'])
    assert data['selection'] is None and data['selected_count'] == 0


def test_old_named_settings_read_and_map(live, tmp_path, monkeypatch):
    from data_sources import settings_store
    path = tmp_path / 'settings.json'
    path.write_text(json.dumps({'agent_tools': {'profile': 'robot-direct-v1'}}))
    monkeypatch.setattr(settings_store, 'SETTINGS_PATH', str(path))
    loaded = settings_store._load_settings()
    assert loaded['agent_tools'] == {'profile': 'robot-direct-v1'}
    assert settings_store._sanitize_settings(loaded)['agent_tools'] == {
        'profile': 'system1-robot-v1'}
    assert profiles.catalog(loaded['agent_tools'])['selection'] == {
        'profile': 'system1-robot-v1'}


def test_platform_profile_is_exact_frozen_allowlist(live, profile_root):
    frozen = profiles.resolve({'profile': 'system1-platform-v1'})
    assert frozen['groups']['robot'] == []
    assert set(frozen['groups']['platform']) == set(profiles.PLATFORM_TOOLS)
    assert frozen['wire_names'] == ['platform', 'motion', 'look', 'rap', 'pipeline']
    assert {spec['name'] for spec in frozen['specs']} == {
        'platform', 'motion', 'look', 'rap', 'pipeline'}


def test_two_distinct_frozen_profiles_run_at_the_same_time(live, profile_root):
    robot = store.prepare({'profile': 'system1-robot-v1'}, base_url='http://mcp.test:5006')
    platform = store.prepare({'profile': 'system1-platform-v1'}, base_url='http://mcp.test:5006')
    assert robot['header_value'] != platform['header_value']
    assert robot['connection'] == {
        'url': 'http://mcp.test:5006/mcp',
        'headers': {'X-Tool-Profile': robot['header_value']}}
    assert platform['connection']['headers']['X-Tool-Profile'] == platform['header_value']

    by_robot, _ = agent_mcp.rpc({'id': 1, 'method': 'tools/list'},
                                tool_profile=robot['header_value'])
    by_platform, _ = agent_mcp.rpc({'id': 2, 'method': 'tools/list'},
                                   tool_profile=platform['header_value'])
    assert set(_names(by_robot)) == set(profiles.ROBOT_TOOLS)
    assert set(_names(by_platform)) == {
        'platform', 'motion', 'look', 'rap', 'pipeline'}
    assert set(_names(by_robot)).isdisjoint(set(_names(by_platform)))
    # A second explicit prepare of the same runtime is content-addressed and
    # therefore reuses the same immutable manifest.
    assert store.prepare({'profile': 'system1-robot-v1'})['header_value'] == \
        robot['header_value']


def test_two_custom_ui_drafts_bind_independent_immutable_sessions(live, profile_root):
    first = store.prepare({'profile': 'custom', 'tools': [
        'robot:robot_get_state', 'platform:platform_read']})
    second = store.prepare({'profile': 'custom', 'tools': [
        'robot:robot_get_obs', 'platform:look']})
    assert first['header_value'] != second['header_value']
    assert first['header_value'].startswith('system1-tools-')
    assert second['header_value'].startswith('system1-tools-')
    assert first['connection']['headers'] == {
        'X-Tool-Profile': first['header_value']}
    assert second['connection']['headers'] == {
        'X-Tool-Profile': second['header_value']}
    by_first, _ = agent_mcp.rpc({'id': 11, 'method': 'tools/list'},
                                tool_profile=first['header_value'])
    by_second, _ = agent_mcp.rpc({'id': 12, 'method': 'tools/list'},
                                 tool_profile=second['header_value'])
    assert set(_names(by_first)) == {'robot_get_state', 'platform'}
    assert set(_names(by_second)) == {'robot_get_obs', 'look'}
    assert set(_names(by_first)).isdisjoint(set(_names(by_second)))
    # Neither preparation created a named pointer or changed the other file.
    assert not (profile_root / 'mcp_tool_profiles' / 'profiles').exists()


def test_named_profile_re_resolves_each_explicit_prepare(live, profile_root):
    before = store.prepare({'profile': 'system1-robot-v1'})
    live['runtime'] = 'sim-changed'
    live['endpoint'] = 'localhost:50056'
    after = store.prepare({'profile': 'system1-robot-v1'})
    assert after['header_value'] != before['header_value']
    # The earlier session stays bound to its original frozen runtime.
    assert store.load_manifest(before['header_value'])['runtime'] == 'sim'
    assert store.load_manifest(after['header_value'])['runtime'] == 'sim-changed'
    assert store.load_manifest(before['header_value'])['endpoint'] == 'localhost:50055'
    assert store.load_manifest(after['header_value'])['endpoint'] == 'localhost:50056'
    assert not (profile_root / 'mcp_tool_profiles' / 'profiles').exists()


def test_manifest_is_immutable_validated_and_path_safe(live, profile_root):
    prepared = store.prepare({'profile': 'system1-observe-v1'})
    identifier = prepared['header_value']
    assert identifier.startswith('system1-tools-')
    path = profile_root / 'mcp_tool_profiles' / f'{identifier}.json'
    assert path.exists()
    assert path.stat().st_mode & 0o222 == 0
    assert store.load_manifest(identifier)['sha256'] == prepared['manifest_sha256']
    with pytest.raises(ValueError, match='Named tool profiles'):
        store.load_manifest('system1-observe-v1')
    assert not (profile_root / 'mcp_tool_profiles' / 'profiles').exists()

    for bad in ('../../etc/passwd', 'system1-tools-../../x', '/tmp/x',
                'system1-tools-' + 'g' * 24, 'platform-tools-' + 'a' * 24):
        with pytest.raises(ValueError):
            store.load_manifest(bad)
    response, _ = agent_mcp.rpc({'id': 3, 'method': 'tools/list'},
                                tool_profile='../../other')
    assert response['error']['code'] == -32602
    assert str(profile_root) not in response['error']['message']

    # Tampering with the persisted file fails validation, not widening.
    path.chmod(0o644)
    manifest = json.loads(path.read_text())
    manifest['wire_names'].append('bash')
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='invalid'):
        store.load_manifest(identifier)


def test_hash_must_match_the_filename_and_shape_must_be_clean(live, profile_root):
    prepared = store.prepare({'profile': 'system1-platform-v1'})
    identifier = prepared['header_value']
    root = profile_root / 'mcp_tool_profiles'
    original = json.loads((root / f'{identifier}.json').read_text())

    # A valid manifest copied under a different well-formed hash name is not
    # accepted: the identifier is part of the immutable commitment.
    renamed = 'system1-tools-' + '0' * 24
    (root / f'{renamed}.json').write_text(json.dumps(original))

    malformed = []
    for mutate in (
        lambda value: value.pop('selection'),
        lambda value: value.__setitem__('groups', {'robot': [], 'platform': []}),
        lambda value: value['groups'].__setitem__('robot', 'robot_get_state'),
        lambda value: value['groups'].__setitem__('robot', ['no_such_tool']),
        lambda value: value['wire_names'].append('bash'),
        lambda value: value['specs'][0].__setitem__('extra', True),
        lambda value: value['specs'][0].__setitem__('inputSchema', []),
        lambda value: value.__setitem__('provider_schema_hashes', {}),
        lambda value: value.__setitem__('selection', None),
        lambda value: value.__setitem__('selection', {
            'profile': 'custom', 'tools': ['robot:robot_get_obs']}),
    ):
        value = json.loads(json.dumps(original))
        mutate(value)
        malformed.append(value)
    malformed.append({'version': 1, 'sha256': '0' * 64})
    malformed.append([1, 2, 3])

    for index, value in enumerate(malformed):
        path = root / f'system1-tools-{index:024x}.json'
        path.write_text(json.dumps(value))
        with pytest.raises(ValueError, match='invalid'):
            store.load_manifest(path.stem)

    with pytest.raises(ValueError, match='invalid'):
        store.load_manifest(renamed)


def test_immutable_writes_are_atomic_and_never_overwrite(live, profile_root):
    payload = store.prepare({'profile': 'custom', 'tools': [
        'robot:robot_get_state']})['header_value']
    path = profile_root / 'mcp_tool_profiles' / f'{payload}.json'
    original = path.read_text()
    manifest = store.load_manifest(payload)

    def write(_index):
        store._write_immutable(path, manifest)

    with ThreadPoolExecutor(12) as pool:
        assert list(pool.map(write, range(48))) == [None] * 48
    assert path.read_text() == original

    changed = json.loads(original)
    changed['runtime'] = 'other-runtime'
    with pytest.raises(RuntimeError, match='changed after preparation'):
        store._write_immutable(path, changed)
    assert path.read_text() == original


def test_public_origin_is_explicit_or_relative(live, profile_root, monkeypatch):
    monkeypatch.delenv('CEREBELLUM_SELF_URL', raising=False)
    default = store.prepare(None)
    assert default['mcp_url'] == '/mcp'
    assert default['connection'] == {'url': '/mcp', 'headers': {}}
    secured = store.prepare({'profile': 'system1-platform-v1'},
                            base_url='https://workbench.example:8443/')
    assert secured['mcp_url'] == 'https://workbench.example:8443/mcp'
    assert secured['connection']['url'] == 'https://workbench.example:8443/mcp'
    monkeypatch.setenv('CEREBELLUM_SELF_URL', 'https://proxy.example/cerebellum')
    assert store.prepare(None)['mcp_url'] == '/mcp'
    for bad in ('http://127.0.0.1:5006/other', 'ftp://proxy.example',
                'https://user:pass@proxy.example', 'https://proxy.example?x=1'):
        with pytest.raises(ValueError, match='public origin'):
            store.prepare(None, base_url=bad)


def test_immutable_write_ignores_object_key_order_but_not_values(tmp_path):
    path = tmp_path / 'profile.json'
    payload = {'schema': {'type': 'object', 'required': ['x', 'y']}, 'enabled': True}
    original = json.dumps(payload, indent=4)
    path.write_text(original)
    reordered = {'enabled': True, 'schema': {'required': ['x', 'y'], 'type': 'object'}}
    store._write_immutable(path, reordered)
    assert path.read_text() == original
    for changed in (
        {'enabled': 1, 'schema': payload['schema']},
        {'enabled': True, 'schema': {'type': 'object', 'required': ['y', 'x']}},
    ):
        with pytest.raises(RuntimeError, match='changed after preparation'):
            store._write_immutable(path, changed)
        assert path.read_text() == original


def test_no_profile_prepare_returns_ordinary_mcp_connection(live, profile_root):
    prepared = store.prepare(None)
    assert prepared['selection'] is None
    assert prepared['header_value'] == ''
    assert prepared['connection'] == {'url': prepared['mcp_url'], 'headers': {}}
    assert prepared['tools'] == []
    assert prepared['unprofiled_tools'] == ['platform', 'motion', 'look', 'rap', 'pipeline']
    assert prepared['unprofiled_tool_ids'] == list(mcp_wire.UNPROFILED_TOOL_IDS)


@pytest.mark.parametrize('path', [
    ' settings.agent_tools', '\tsettings.agent_tools', '\nsettings.agent_tools',
    'settings.agent_tools ', '  system0', '\tsystem0.select',
    ' policy.agent_mutations_locked', ' rap.register', '  xr.set',
    'rap.set', 'rap.dynamic_tools', 'rap.refresh',
])
def test_platform_write_guard_uses_dispatch_normalized_path(path):
    groups = {'robot': [], 'platform': ['platform_write']}
    with pytest.raises(PermissionError):
        profiles.operation_allowed('platform_write',
                                   {'changes': [{'path': path, 'value': {}}]}, groups)


@pytest.mark.parametrize('changes', [
    {'path': ' settings.agent_tools', 'value': {}},
    {'path': '\tpolicy.agent_mutations_locked', 'value': {}},
])
def test_platform_write_guard_accepts_dispatch_wrapped_change(changes):
    groups = {'robot': [], 'platform': ['platform_write']}
    with pytest.raises(PermissionError):
        profiles.operation_allowed('platform_write', {'changes': changes}, groups)


def test_platform_write_guard_still_allows_ordinary_trimmed_paths():
    groups = {'robot': [], 'platform': ['platform_write']}
    profiles.operation_allowed('platform_write', {'changes': [
        {'path': 'settings.cycles', 'value': 2},
        {'path': ' cards.save ', 'value': {}},
    ]}, groups)


def test_nested_pipeline_guard_uses_normalized_step_and_change_paths():
    groups = {'robot': [], 'platform': ['pipeline', 'platform_write', 'platform_read']}
    for step in [
        {'op': 'platform_write',
         'changes': [{'path': '\tsettings.agent_tools', 'value': {}}]},
        {'op': ' platform_write',
         'changes': {'path': ' system0.select', 'value': {}}},
    ]:
        with pytest.raises(PermissionError):
            profiles.operation_allowed('pipeline', {'steps': [step]}, groups)
    profiles.operation_allowed('pipeline', {'steps': [
        {'op': ' platform_read', 'sections': 'overview'},
        {'op': 'platform_write', 'changes': [{'path': ' settings.cycles', 'value': 2}]},
    ]}, groups)


@pytest.mark.parametrize('op', [
    'register', 'REGISTER', ' register', '\tregister', 'set', ' SET ',
    'unregister', 'UNREGISTER', 'disable', 'dynamic_tools', 'DYNAMIC-TOOLS',
    'tools', 'refresh', 'RELOAD', ' reload ',
])
def test_rap_guard_uses_dispatch_normalized_operation_and_aliases(op):
    groups = {'robot': [], 'platform': ['rap']}
    with pytest.raises(PermissionError):
        profiles.operation_allowed('rap', {'op': op}, groups)


@pytest.mark.parametrize('op', ['profiles', 'GET', 'state', 'obs', 'call', 'action_status'])
def test_rap_guard_keeps_read_operations_available(op):
    groups = {'robot': [], 'platform': ['rap']}
    profiles.operation_allowed('rap', {'op': op}, groups)


def test_identity_runtime_and_control_alias_spoof_are_denied():
    groups = {'robot': ['execute_action'], 'platform': ['platform_control']}
    with pytest.raises(PermissionError):
        profiles.operation_allowed('execute_action', {'actor': 'operator'}, groups)
    with pytest.raises(PermissionError):
        profiles.operation_allowed('execute_action', {'runtime': 'other'}, groups)
    with pytest.raises(PermissionError):
        profiles.operation_allowed('platform_control', {
            'domain': 'system0', 'operation': 'activate',
            'payload': {'owner': 'operator'}}, groups)
    with pytest.raises(PermissionError):
        profiles.operation_allowed('platform_control', {
            'domain': 'rap', 'operation': 'call'}, groups)
    profiles.operation_allowed('platform_control', {'domain': 'run', 'operation': 'get'}, groups)
    profiles.operation_allowed('platform_control', {'domain': 'run', 'operation': 'stop'}, groups)


def test_profile_guard_rejects_whitespace_write_before_dispatch(live, profile_root, monkeypatch):
    reply = store.prepare({'profile': 'custom', 'tools': ['platform:platform_write']})

    def must_not_call(*args, **kw):
        pytest.fail('guarded write reached the executor')

    monkeypatch.setattr(agent_mcp, '_call_tool', must_not_call)
    result, _ = agent_mcp.rpc(
        {'id': 1, 'method': 'tools/call',
         'params': {'name': 'platform_write', 'arguments': {
             'changes': [{'path': ' settings.agent_tools',
                          'value': {'profile': 'system1-robot-v1'}}],
             'validate_only': True}}},
        tool_profile=reply['header_value'])
    assert result['result']['isError'] is True
    assert 'PermissionError' in result['result']['content'][0]['text']


def test_client_binding_is_request_local():
    gate = threading.Barrier(2)

    def task(value):
        with platform_mcp.request_client(value):
            gate.wait()
            return platform_mcp._client()

    with ThreadPoolExecutor(2) as pool:
        a = pool.submit(task, 'a')
        b = pool.submit(task, 'b')
        assert (a.result(), b.result()) == ('a', 'b')


def test_no_new_run_lifecycle():
    root = Path(__file__).resolve().parents[1]
    assert not (root / 'agent_tasks.py').exists()
    from data_sources import settings_store
    # Observe is an existing platform mode and remains available after V3 migration.
    assert settings_store.EXECUTION_SCHEMES == ('model', 'manual', 'observe')


def test_tool_selection_is_a_persisted_setting():
    from data_sources import settings_store
    assert 'agent_tools' in settings_store.SETTINGS_KEYS
    assert settings_store._sanitize_settings({'agent_tools': {
        'profile': 'system1-robot-v1'}})['agent_tools'] == {
            'profile': 'system1-robot-v1'}


def test_agent_tools_persist_and_keep_revision_cas(tmp_path, monkeypatch):
    from data_sources import settings_store
    monkeypatch.setattr(settings_store, 'SETTINGS_PATH', str(tmp_path / 'settings.json'))
    monkeypatch.setattr(settings_store, 'SETTINGS_SECRETS_PATH', str(tmp_path / 'secrets.json'))
    monkeypatch.setattr(settings_store, '_settings', {})
    monkeypatch.setattr(settings_store, '_settings_secrets', {})
    monkeypatch.setattr(settings_store, '_settings_revision', 0)
    selection = {'profile': 'custom', 'tools': ['robot:robot_get_state', 'platform:look']}
    expected = {'profile': 'custom', 'tools': sorted(selection['tools'])}
    reply, code = settings_store._post_settings({'agent_tools': selection})
    assert code == 200 and reply['ok'] is True
    assert settings_store._settings_snapshot()['agent_tools'] == expected
    assert settings_store._settings_public_snapshot()['agent_tools'] == expected
    stale, stale_code = settings_store._post_settings({
        'agent_tools': {'profile': 'system1-robot-v1'}, 'expected_revision': 0})
    assert stale_code == 409 and stale['ok'] is False
    assert settings_store._settings_snapshot()['agent_tools'] == expected
    bad, bad_code = settings_store._post_settings({
        'agent_tools': {'profile': 'custom', 'tools': ['robot:no_such_tool']}})
    assert bad_code == 400


def test_optional_recording_absence_keeps_profile_usable(live):
    for row in live['tools']:
        if row['name'] == 'robot_get_recording':
            row['status'] = 'unsupported'
            row['reason'] = '未配置录像目录'
    frozen = profiles.resolve({'profile': 'system1-robot-v1'})
    assert 'robot_get_recording' not in frozen['groups']['robot']
    assert 'robot_safe_stop' in frozen['groups']['robot']
    assert any(item['name'] == 'robot_get_recording' for item in frozen['omitted'])
    with pytest.raises(PermissionError):
        profiles.operation_allowed('robot_get_recording', {}, frozen['groups'])


def test_profile_omits_env_only_tools_on_envless_runtime(live):
    frozen = profiles.resolve({'profile': 'system1-full-v1'})
    assert {'robot_env_describe', 'robot_env_state', 'robot_env_score'} <= \
        set(frozen['groups']['robot'])
    for row in live['tools']:
        if row['name'] in {'robot_env_describe', 'robot_env_state', 'robot_env_score'}:
            row['status'] = 'unsupported'
            row['reason'] = '当前 RAP 后端或部署模式不提供此工具'
    frozen = profiles.resolve({'profile': 'system1-full-v1'})
    assert not ({'robot_env_describe', 'robot_env_state', 'robot_env_score'}
                & set(frozen['groups']['robot']))
    assert {'robot_get_state', 'robot_get_obs', 'execute_action',
            'robot_safe_stop'} <= set(frozen['groups']['robot'])
    omitted = {item['name']: item['reason'] for item in frozen['omitted']}
    assert {'robot_env_describe', 'robot_env_state', 'robot_env_score'} <= set(omitted)
    with pytest.raises(RuntimeError, match='robot_env_state'):
        profiles.resolve({'profile': 'custom', 'tools': ['robot:robot_env_state']})


def test_unprofiled_catalog_does_not_gain_robot_tools(monkeypatch):
    monkeypatch.setattr(agent_mcp, '_rap_tools', lambda *a, **k: [])
    monkeypatch.setattr(platform_mcp, 'robot_tool_specs',
                        lambda *a, **k: [{'name': 'execute_action', 'description': '',
                                          'inputSchema': {'type': 'object'}}])
    names = {t['name'] for t in agent_mcp.tool_catalog(include_robot=False)}
    assert 'execute_action' not in names
    assert 'motion' in names


class _StubRobotClient:
    def __init__(self, rows):
        self.rows = rows

    def get(self, path):
        assert path == '/robot-tools'
        return {'tools': self.rows}


_PREVIEW_ROWS = [
    {'name': 'robot_get_state', 'exposed': True, 'status': 'ready', 'preview': True,
     'description': 'read state', 'inputSchema': {'type': 'object', 'properties': {}}},
    {'name': 'robot_safe_stop', 'exposed': True, 'status': 'ready', 'preview': True,
     'description': 'stop', 'inputSchema': {'type': 'object', 'properties': {}}},
    {'name': 'execute_action', 'exposed': True, 'status': 'ready', 'preview': True,
     'description': 'Preview or execute batches.',
     'inputSchema': {'type': 'object',
                     'properties': {'batches': {'type': 'array'},
                                    'confirm_motion': {'type': 'boolean', 'default': False}},
                     'required': ['batches']}},
    {'name': 'robot_reset', 'exposed': True, 'status': 'ready', 'preview': False,
     'description': 'write', 'inputSchema': {'type': 'object', 'properties': {}}},
    {'name': 'robot_env_state', 'exposed': False, 'status': 'unsupported', 'preview': True,
     'description': 'no env', 'inputSchema': None},
]


def test_stdio_robot_tools_without_profile_advertise_callable_reads_only(monkeypatch):
    monkeypatch.delenv('CEREBELLUM_TOOL_PROFILE', raising=False)
    tools = platform_mcp.robot_tool_specs(_StubRobotClient(_PREVIEW_ROWS))
    assert {t['name'] for t in tools} == {
        'robot_get_state', 'robot_safe_stop', 'execute_action'}
    action = next(t for t in tools if t['name'] == 'execute_action')
    assert 'confirm_motion' not in action['inputSchema']['properties']
    assert action['inputSchema']['required'] == ['batches']
    assert 'PREVIEW ONLY' in action['description']


def test_stdio_robot_tools_require_an_immutable_hash_profile(live, profile_root,
                                                              monkeypatch):
    prepared = store.prepare({'profile': 'custom', 'tools': ['robot:robot_get_state']})
    monkeypatch.setenv('CEREBELLUM_TOOL_PROFILE', 'system1-robot-v1')
    with pytest.raises(RuntimeError, match='Named tool profiles'):
        platform_mcp.robot_tool_specs(_StubRobotClient(_PREVIEW_ROWS))
    monkeypatch.setenv('CEREBELLUM_TOOL_PROFILE', prepared['header_value'])
    tools = platform_mcp.robot_tool_specs(_StubRobotClient(_PREVIEW_ROWS))
    assert [t['name'] for t in tools] == ['robot_get_state']
    assert tools[0]['description'] == 'robot_get_state'


class _RecordingClient:
    def __init__(self):
        self.calls = []

    def read(self, params, **kw):
        self.calls.append(('read', params))
        return {'ok': True, 'sections': {}}

    def write(self, body, **kw):
        self.calls.append(('write', body))
        return {'ok': True, 'changed': []}

    def call(self, domain, operation, body, **kw):
        self.calls.append(('call', domain, operation, body))
        return {'ok': True}

    def rap(self, op, params, **kw):
        self.calls.append(('rap', op, params))
        return {'ok': True, 'tools': []}

    def request(self, *args, **kwargs):
        self.calls.append(('request', args, kwargs))
        return {'content': [{'type': 'text', 'text': '{}'}], 'isError': False}


@pytest.mark.parametrize('selection', [
    {'profile': 'custom', 'tools': ['robot:robot_status', 'robot:robot_get_obs']},
    {'profile': 'custom', 'tools': ['platform:platform_read', 'platform:look',
                                    'platform:platform_write']},
    {'profile': 'system1-robot-v1'},
])
def test_stdio_profile_publishes_exactly_the_frozen_tools(live, profile_root,
                                                          monkeypatch, selection):
    reply = store.prepare(selection)
    manifest = store.load_manifest(reply['header_value'])
    monkeypatch.setenv('CEREBELLUM_TOOL_PROFILE', reply['header_value'])
    mcp = platform_mcp.build_mcp(_RecordingClient(), rap_tools=True,
                                 robot_tools=False, compat=True)
    names = [tool.name for tool in asyncio.run(mcp.list_tools())]
    assert names == [spec['name'] for spec in manifest['specs']]
    assert 'platform_control' not in names
    assert not any(name.startswith('rap_') for name in names)


def test_stdio_profile_calls_enforce_the_same_operation_gates(live, profile_root,
                                                              monkeypatch):
    reply = store.prepare({'profile': 'custom', 'tools': [
        'platform:platform_write', 'platform:platform_control',
        'platform:rap', 'platform:pipeline']})
    monkeypatch.setenv('CEREBELLUM_TOOL_PROFILE', reply['header_value'])
    client = _RecordingClient()
    mcp = platform_mcp.build_mcp(client, rap_tools=True, compat=True)

    def call(name, arguments):
        return asyncio.run(mcp.call_tool(name, arguments))

    for name, arguments in [
        ('platform', {'op': 'write', 'params': {
            'changes': [{'path': ' settings.agent_tools', 'value': {}}],
            'validate_only': True}}),
        ('platform', {'op': 'write', 'params': {
            'changes': {'path': '\tsystem0.select', 'value': {}}}}),
        ('platform', {'op': 'control', 'params': {
            'domain': 'system0', 'operation': 'activate'}}),
        ('rap', {'op': 'REGISTER'}),
        ('rap', {'op': 'set'}),
        ('pipeline', {'steps': [{'op': ' platform_write',
                                 'changes': {'path': ' settings.agent_tools',
                                             'value': {}}}]}),
    ]:
        result = call(name, arguments)
        assert result.isError is True
        assert ('PermissionError' in result.content[0].text
                or 'invalid_arguments' in result.content[0].text)
    assert client.calls == []
    # A compact v2 manifest does not publish hidden flat aliases at all.
    from mcp.server.fastmcp.exceptions import ToolError
    with pytest.raises(ToolError, match='Unknown tool'):
        call('platform_write', {'changes': [{'path': 'settings.cycles', 'value': 2}]})
    assert client.calls == []

    allowed = call('platform', {'op': 'write', 'params': {
        'changes': [{'path': 'settings.cycles', 'value': 2}]}})
    assert allowed.isError is False
    assert client.calls == [('write', {'changes': [{'path': 'settings.cycles',
                                                    'value': 2}]})]


def test_stdio_profile_robot_call_uses_the_frozen_robot_spec(live, profile_root,
                                                             monkeypatch):
    reply = store.prepare({'profile': 'custom', 'tools': ['robot:robot_status']})
    monkeypatch.setenv('CEREBELLUM_TOOL_PROFILE', reply['header_value'])
    seen = []

    def fake_call(client, name, arguments):
        seen.append((name, arguments))
        return {'content': [{'type': 'text', 'text': '{}'}], 'isError': False}

    monkeypatch.setattr(platform_mcp, 'call_robot_tool', fake_call)
    mcp = platform_mcp.build_mcp(_RecordingClient(), robot_tools=False)
    result = asyncio.run(mcp.call_tool('robot_status', {}))
    assert result.isError is False
    assert seen == [('robot_status', {})]
    with pytest.raises(Exception, match='Unknown tool'):
        asyncio.run(mcp.call_tool('robot_get_obs', {}))


def test_stdio_invalid_profile_fails_without_leaking_paths(live, profile_root,
                                                           monkeypatch):
    monkeypatch.setenv('CEREBELLUM_TOOL_PROFILE', 'system1-tools-' + '0' * 24)
    with pytest.raises(RuntimeError, match='Tool profile not found') as missing:
        platform_mcp.build_mcp(_RecordingClient())
    assert str(profile_root) not in str(missing.value)

    monkeypatch.setenv('CEREBELLUM_TOOL_PROFILE', 'platform-tools-' + 'a' * 24)
    with pytest.raises(RuntimeError, match='Legacy Harness tool profile'):
        platform_mcp.build_mcp(_RecordingClient())

    monkeypatch.setenv('CEREBELLUM_TOOL_PROFILE', '../../etc')
    with pytest.raises(RuntimeError, match='Invalid tool profile ID'):
        platform_mcp.build_mcp(_RecordingClient())


def test_unprofiled_stdio_keeps_the_compact_wire_five(monkeypatch):
    monkeypatch.delenv('CEREBELLUM_TOOL_PROFILE', raising=False)
    mcp = platform_mcp.build_mcp(_RecordingClient(), rap_tools=False, compat=False)
    names = [tool.name for tool in asyncio.run(mcp.list_tools())]
    assert tuple(names) == ('platform', 'motion', 'look', 'rap', 'pipeline')
    assert not any(name in names for name in platform_mcp.CORE_TOOL_SPECS)


def test_unknown_profile_error_does_not_leak_the_data_root(live, profile_root):
    result, _ = agent_mcp.rpc(
        {'id': 1, 'method': 'tools/list'},
        tool_profile='system1-tools-' + '0' * 24)
    assert result['error']['code'] == -32602
    assert 'Tool profile not found' in result['error']['message']
    assert str(profile_root) not in result['error']['message']
