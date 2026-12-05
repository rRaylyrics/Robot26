"""Canonical five-name System1 wire API, v2 manifests and legacy v1 safety.

These tests are deliberately fake-only: no robot, no live platform, no motion.
They freeze the translation boundary (op -> exact legacy function), the bounded
one-call reads, and the fact that compact names never widen a frozen grant.
"""
from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
from types import SimpleNamespace

import pytest

import agent_mcp
import agent_tool_profiles as profiles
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
    monkeypatch.setattr(agent_mcp, '_rap_tools', lambda *args, **kwargs: [])
    return data


@pytest.fixture
def profile_root(tmp_path, monkeypatch):
    monkeypatch.setenv('CEREBELLUM_DATA_ROOT', str(tmp_path))
    return tmp_path


class FakeClient:
    def __init__(self):
        self.calls = []

    def read(self, params, **kwargs):
        self.calls.append(('read', dict(params), kwargs))
        return {'ok': True, 'sections': {}}

    def write(self, body, **kwargs):
        self.calls.append(('write', dict(body), kwargs))
        return {'ok': True, 'changed': []}

    def call(self, domain, operation='get', payload=None, **kwargs):
        self.calls.append(('call', domain, operation, dict(payload or {}), kwargs))
        return {'ok': True, 'domain': domain, 'operation': operation}

    def cards(self, **kwargs):
        self.calls.append(('cards', dict(kwargs), {}))
        return {'ok': True, 'op': kwargs.get('op', 'list')}

    def attachment(self, ref, **kwargs):
        self.calls.append(('attachment', ref, kwargs))
        return {'ok': True, 'ref': ref}

    def motion_run(self, body, **kwargs):
        self.calls.append(('motion_run', dict(body), kwargs))
        return {'ok': True, 'mode': body.get('mode')}

    def motion_action(self, action, params=None, **kwargs):
        self.calls.append(('motion_action', action, dict(params or {}), kwargs))
        return {'ok': True, 'action': action}

    def look(self, params, **kwargs):
        self.calls.append(('look', dict(params), kwargs))
        return {'ok': True, 'sections': {}}

    def rap(self, op, params, **kwargs):
        self.calls.append(('rap', op, dict(params or {}), kwargs))
        return {'ok': True, 'op': op, 'tools': []}

    def pipeline(self, steps, **kwargs):
        self.calls.append(('pipeline', list(steps or []), kwargs))
        return {'ok': True}


def _fake_client(monkeypatch, client):
    monkeypatch.setattr(agent_mcp, '_in_process_client', lambda actor='': client)


def _rpc(name, arguments, *, tool_profile=''):
    response, status = agent_mcp.rpc({
        'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
        'params': {'name': name, 'arguments': arguments}},
        tool_profile=tool_profile)
    assert status == 200
    return response['result']


def _payload(result):
    text = result['content'][0]['text']
    return json.loads(text)


def _legacy_v1(selection_tools):
    old_specs = {spec['name']: spec for spec in platform_mcp.CORE_TOOL_SPECS}
    names = [item.split(':', 1)[1] for item in selection_tools]
    frozen = {
        'version': 1,
        'selection': {'profile': 'custom', 'tools': sorted(selection_tools)},
        'groups': {'robot': [], 'platform': names},
        'wire_names': sorted(names),
        'specs': [{'name': name, 'description': old_specs[name]['fn'].__doc__ or name,
                   'inputSchema': copy.deepcopy(old_specs[name]['schema'])}
                  for name in names],
        'provider_schema_hashes': {},
        'runtime': None, 'endpoint': None, 'omitted': [],
    }
    frozen['sha256'] = hashlib.sha256(json.dumps(
        frozen, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return store._save(frozen)


def test_unprofiled_catalog_is_exactly_the_five_wire_names(live, profile_root):
    catalog = agent_mcp.tool_catalog()
    assert [item['name'] for item in catalog] == list(mcp_wire.WIRE_TOOL_NAMES)
    assert not any(item['name'] == 'platform_read' for item in catalog)

    data = profiles.catalog()
    assert data['unprofiled_tools'] == list(mcp_wire.WIRE_TOOL_NAMES)
    assert data['unprofiled_tool_ids'] == list(mcp_wire.UNPROFILED_TOOL_IDS)
    assert data['unprofiled_tool_ids'] == [
        f'platform:{name}' for name in profiles.PLATFORM_TOOLS]

    prepared = store.prepare(None)
    assert prepared['tools'] == []
    assert prepared['unprofiled_tools'] == list(mcp_wire.WIRE_TOOL_NAMES)
    assert prepared['unprofiled_tool_ids'] == list(mcp_wire.UNPROFILED_TOOL_IDS)


def test_catalog_rows_and_named_profiles_use_the_shared_wire_projection(live):
    data = profiles.catalog()
    rows = {row['id']: row for row in data['tools']}
    # Platform permissions collapse to the wire tool that dispatch uses.
    for legacy, wire in (
        ('platform_read', 'platform'), ('platform_write', 'platform'),
        ('platform_control', 'platform'), ('cards', 'platform'),
        ('attachment', 'platform'), ('motion_run', 'motion'),
        ('motion_action', 'motion'), ('look', 'look'), ('rap', 'rap'),
        ('pipeline', 'pipeline'),
    ):
        assert rows[f'platform:{legacy}']['wire_name'] == wire
        assert rows[f'platform:{legacy}']['wire_name'] == mcp_wire.wire_name_for(legacy)
    # Robot rows keep their identity; no second name table exists in the UI.
    for name in profiles.ROBOT_TOOLS:
        assert rows[f'robot:{name}']['wire_name'] == name

    named = {item['id']: item for item in data['profiles']}
    assert named['system1-full-v1']['wire_tools'] == (
        list(profiles.ROBOT_TOOLS) + list(mcp_wire.WIRE_TOOL_NAMES))
    assert named['system1-robot-v1']['wire_tools'] == list(profiles.ROBOT_TOOLS)
    assert named['system1-observe-v1']['wire_tools'] == (
        list(profiles.OBSERVE_ROBOT_TOOLS) + ['platform', 'look'])
    assert named['system1-operator-v1']['wire_tools'] == [
        'platform', 'look', 'pipeline']
    assert named['system1-platform-v1']['wire_tools'] == list(mcp_wire.WIRE_TOOL_NAMES)
    assert 'wire_tools' not in named['custom']
    # Permission IDs stay stable, prefixed and separate from the wire names.
    assert data['unprofiled_tool_ids'] == [
        f'platform:{name}' for name in profiles.PLATFORM_TOOLS]
    assert all(item.startswith('platform:') for item in data['unprofiled_tool_ids'])


def test_compact_http_receipt_roundtrip_carrier_and_nested_validation(
        tmp_path, monkeypatch):
    raw = base64.b64encode(b'CARRIER-PIXELS').decode()
    original = {'ok': True, 'sections': {'archive': {
        'base64': 'A' * 5000, 'content_type': 'application/octet-stream',
        'name': 'dump.bin'}}}
    read_spec = next(item for item in platform_mcp.CORE_TOOL_SPECS
                     if item['name'] == 'platform_read')
    write_spec = next(item for item in platform_mcp.CORE_TOOL_SPECS
                      if item['name'] == 'platform_write')
    attachment_spec = next(item for item in platform_mcp.CORE_TOOL_SPECS
                           if item['name'] == 'attachment')
    rap_spec = next(item for item in platform_mcp.CORE_TOOL_SPECS
                    if item['name'] == 'rap')
    monkeypatch.setitem(read_spec, 'fn', lambda **_: copy.deepcopy(original))
    monkeypatch.setitem(write_spec, 'fn', lambda **_: (_ for _ in ()).throw(
        AssertionError('invalid nested platform_write was dispatched')))
    monkeypatch.setitem(attachment_spec, 'fn',
                        lambda ref, format='meta', inline=False, actor='':
                        (_ for _ in ()).throw(
                            AssertionError('receipt lookup replayed attachment')))
    carrier = {
        '_rap_inline_images': [{'base64': raw, 'mimeType': 'image/png',
                                'frame_id': 'carrier-7'}],
        '_rap_payload': {'ok': True, 'op': 'obs', 'frame': {'samples': [
            {'frame_id': 'carrier-7', 'encoding': 'png', 'image_block': True}]}},
    }
    rap_calls = []

    def rap(**kwargs):
        rap_calls.append(copy.deepcopy(kwargs))
        return copy.deepcopy(carrier)

    monkeypatch.setitem(rap_spec, 'fn', rap)
    monkeypatch.setattr(platform_mcp, '_image_block', lambda payload: None)
    monkeypatch.setattr(agent_mcp, '_in_process_client', lambda actor='': object())
    monkeypatch.setenv('CEREBELLUM_MCP_RESULT_DETAIL', 'compact')
    monkeypatch.setenv('CEREBELLUM_MCP_RECEIPT_DIR', str(tmp_path))

    # Compact platform read archives the unmodified JSON and exposes the ref.
    reduced = _rpc('platform', {'op': 'read', 'params': {'sections': 'archive'}})
    assert reduced['isError'] is False
    payload = _payload(reduced)
    assert payload['sections']['archive']['base64'].startswith(
        '[binary field archived:')
    receipt = payload['full_receipt']
    assert receipt.startswith('receipt:')

    # JSON and text are the archived payload, returned as one exact block.
    as_json = _rpc('platform', {'op': 'attachment', 'params': {
        'ref': receipt, 'format': 'json'}})
    as_text = _rpc('platform', {'op': 'attachment', 'params': {
        'ref': receipt, 'format': 'text'}})
    assert as_json['isError'] is False and as_text['isError'] is False
    assert as_json['content'] == as_text['content']
    assert json.loads(as_json['content'][0]['text']) == original

    # Compact RAP obs keeps the native pixel and archives the carrier JSON.
    obs = _rpc('rap', {'op': 'obs'})
    image = next(block for block in obs['content'] if block['type'] == 'image')
    assert image['data'] == raw and image['mimeType'] == 'image/png'
    obs_payload = json.loads(next(
        block['text'] for block in obs['content'] if block['type'] == 'text'))
    assert raw not in json.dumps(obs_payload)
    restored = _rpc('platform', {'op': 'attachment', 'params': {
        'ref': obs_payload['full_receipt'], 'format': 'json'}})
    assert json.loads(restored['content'][0]['text']) == carrier
    assert rap_calls == [{'op': 'obs'}]

    # The original nested schema still validates compact params, and compact
    # params cannot spoof transport identity.
    invalid = _rpc('platform', {'op': 'write', 'params': {
        'changes': [{'value': 2}]}})
    assert invalid['isError'] is True
    assert 'invalid_arguments' in invalid['content'][0]['text']
    forged = _rpc('motion', {'op': 'run', 'params': {
        'mode': 'infer', 'actor': 'operator'}})
    assert forged['isError'] is True
    assert 'PermissionError' in forged['content'][0]['text']


def test_snapshot_and_run_context_are_bounded_fixed_section_reads(
        live, profile_root, monkeypatch):
    client = FakeClient()
    # Use the translation directly so this also covers the stdio handler.
    monkeypatch.setattr(agent_mcp, '_in_process_client', lambda actor='': client)
    try:
        snap = _rpc('platform', {'op': 'snapshot'})
        assert not snap['isError']
        kind, params, _kwargs = client.calls[-1]
        assert kind == 'read'
        assert params['sections'] == 'snapshot'
        assert params['include_frames'] == 'refs'
        assert 0 < params['budget_bytes'] <= mcp_wire.WIRE_MAX_BUDGET_BYTES

        run = _rpc('platform', {'op': 'run_context', 'params': {'task_id': 'run-1'}})
        assert not run['isError']
        kind, params, _kwargs = client.calls[-1]
        assert kind == 'read'
        assert params['sections'] == 'run_context'
        assert params['include_frames'] == 'none'
        assert params['task_id'] == 'run-1'
        assert 0 < params['budget_bytes'] <= mcp_wire.WIRE_MAX_BUDGET_BYTES

        huge = _rpc('platform', {'op': 'snapshot', 'params': {
            'budget_bytes': 10**9, 'include_frames': 'inline'}})
        assert not huge['isError']
        _kind, params, _kwargs = client.calls[-1]
        assert params['budget_bytes'] == mcp_wire.WIRE_MAX_BUDGET_BYTES
        assert params['include_frames'] == 'inline'

        fixed = _rpc('platform', {'op': 'snapshot', 'params': {'sections': 'all'}})
        assert fixed['isError'] is True
        assert 'fixes sections' in fixed['content'][0]['text']
        before = len(client.calls)
        extra = _rpc('platform', {'op': 'read', 'params': {}, 'sections': 'all'})
        assert extra['isError'] is True
        assert len(client.calls) == before
    finally:
        monkeypatch.undo()


def test_compact_read_results_drop_the_legacy_cross_tool_hint(live, profile_root,
                                                               monkeypatch):
    """Compact reads must not suggest hidden legacy write/motion tools.

    Real-session regression (2026-11-09 /mcp): ``platform(op="snapshot")``
    reached its target, but the outermost hint still advised the hidden
    legacy ``platform_write`` / ``motion_run`` / ``attachment`` names, which
    a five-tool read-only frozen grant can neither call nor needs to call.
    """
    client = FakeClient()

    def envelope(params, **kwargs):
        client.calls.append(('read', dict(params), kwargs))
        return {
            'ok': True,
            'sections': {'snapshot': {'status': {'state': 'idle'}}},
            'revisions': {'settings': 4},
            'warnings': [], 'refs': [], 'truncated': False,
            'hint': ('写配置用 platform_write(changes=[...])；跑动作用 motion_run；'
                     'RAP 原子能力用 rap/rap_* 工具；取图用 attachment(ref=...)。'),
        }

    client.read = envelope
    _fake_client(monkeypatch, client)
    for op, extra in (('snapshot', {}), ('run_context', {'task_id': 'run-1'}),
                      ('read', {'sections': 'settings'})):
        result = _rpc('platform', {'op': op, 'params': extra})
        assert not result['isError']
        payload = _payload(result)
        assert 'hint' not in payload
        text = json.dumps(payload, ensure_ascii=False)
        assert 'platform_write' not in text
        assert 'motion_run' not in text
        assert 'attachment(ref=' not in text
        # Only the hint is dropped: the legacy read payload is unchanged.
        assert payload['sections'] == {'snapshot': {'status': {'state': 'idle'}}}
        assert payload['revisions'] == {'settings': 4}
        assert payload['truncated'] is False
    assert [call[0] for call in client.calls] == ['read'] * 3

    # The hidden flat name is the legacy REST/v1 contract: its hint stays.
    legacy = _payload(_rpc('platform_read', {'sections': 'snapshot'}))
    assert 'platform_write' in legacy['hint']
    assert 'motion_run' in legacy['hint']
    assert 'attachment(ref=' in legacy['hint']


def test_mcp_wire_call_platform_reads_lose_the_legacy_hint(monkeypatch):
    """The FastMCP v2 wire proxies use the same read projection."""
    envelope = {
        'ok': True, 'sections': {'snapshot': {'status': {'state': 'idle'}}},
        'hint': ('写配置用 platform_write(changes=[...])；跑动作用 motion_run；'
                 'RAP 原子能力用 rap/rap_* 工具；取图用 attachment(ref=...)。'),
    }
    monkeypatch.setattr(platform_mcp, '_core_read',
                        lambda **kwargs: copy.deepcopy(envelope))
    assert mcp_wire.call('platform', {'op': 'snapshot'}) == {
        'ok': True, 'sections': {'snapshot': {'status': {'state': 'idle'}}}}
    # The projection copies; the legacy envelope is never mutated in place.
    assert 'hint' in envelope
    # Non-read platform ops are not projected: their result passes through.
    monkeypatch.setattr(platform_mcp, '_core_cards',
                        lambda **kwargs: {'ok': True, 'op': 'list'})
    assert mcp_wire.call('platform', {'op': 'cards', 'params': {'op': 'list'}}) == {
        'ok': True, 'op': 'list'}


def test_compact_look_drops_the_legacy_cross_tool_hint(live, profile_root,
                                                       monkeypatch):
    """Wire look keeps frames/refs/time but not the hidden-name advice.

    Real Claude Mock trial (2026-11-09): ``look`` rides the legacy
    /agent-surface read envelope, whose top-level hint still named the hidden
    ``platform_write`` / ``motion_run`` / ``attachment`` tools.
    """
    client = FakeClient()
    row = {'stream_id': 'camera_front', 'frame_id': 'f-1',
           'timestamp_unix_ms': 1762600000000, 'byte_length': 2048,
           'ref': 'attachment://frame/camera_front/f-1'}
    envelope = {
        'ok': True,
        'as_of_unix_ms': 1762600000000,
        'sections': {'frames': {
            'what': 'current',
            'status': {'busy': False, 'task_id': None},
            'frames': {
                'observation_id': 'obs-1',
                'captured_at_unix_ms': 1762600000000,
                'cache': {}, 'error': None, 'images': None,
                'frames': [dict(row)],
            },
        }},
        'revisions': {'settings': 4},
        'warnings': [], 'refs': [dict(row)],
        'truncated': False,
        'hint': ('写配置用 platform_write(changes=[...])；跑动作用 motion_run；'
                 'RAP 原子能力用 rap/rap_* 工具；取图用 attachment(ref=...)。'),
    }

    def look(params, **kwargs):
        client.calls.append(('look', dict(params), kwargs))
        return copy.deepcopy(envelope)

    client.look = look
    _fake_client(monkeypatch, client)
    result = _rpc('look', {'what': 'current', 'return_images': 'refs'})
    assert not result['isError']
    payload = _payload(result)
    assert 'hint' not in payload
    text = json.dumps(payload, ensure_ascii=False)
    assert 'platform_write' not in text
    assert 'motion_run' not in text
    assert 'attachment(ref=' not in text
    # Only the hint is dropped: frame refs, timestamps, status and the pixel
    # mode all survive, and the call itself asked for refs, not pixels.
    assert payload['refs'] == [row]
    assert payload['sections']['frames']['frames']['frames'] == [row]
    assert payload['sections']['frames']['status'] == {'busy': False,
                                                       'task_id': None}
    assert payload['sections']['frames']['what'] == 'current'
    assert payload['as_of_unix_ms'] == 1762600000000
    assert payload['revisions'] == {'settings': 4}
    assert client.calls[0][1]['include_frames'] == 'refs'
    # The projection copies; the legacy envelope (and the REST face behind
    # it) is never mutated in place.
    assert 'hint' in envelope

    # A version-1 frozen manifest keeps the historical contract verbatim.
    identifier = _legacy_v1({'platform:look'})
    legacy = _payload(_rpc('look', {'what': 'current'}, tool_profile=identifier))
    assert 'platform_write' in legacy['hint']
    assert 'motion_run' in legacy['hint']


def test_compact_rap_profiles_hides_the_local_registry_path(live, profile_root,
                                                            monkeypatch):
    """Wire rap(op="profiles") keeps every capability, drops the local path.

    The REST/registry faces keep reporting ``registry_path`` for operators;
    an MCP agent has no use for a platform-local filesystem path.
    """
    client = FakeClient()
    registry_path = '/data/cerebellum/rap-registry.json'
    profiles_body = {
        'ok': True, 'op': 'profiles', 'generated_at_unix_ms': 1762600000000,
        'registry': {'enabled': False, 'dynamic_tool_limit': 8},
        'dynamic_tools': {
            'ok': True, 'enabled': False, 'limit': 8,
            'tools': [{'name': 'rap_move_eef', 'capability': 'move_eef',
                       'profile': 'eef',
                       'instances': [{'instance_id': 'left'}]}],
            'candidate_count': 1, 'not_exposed': [],
            'runtimes': [{'id': 'robot', 'connected': True, 'delivered': False,
                          'error': '', 'capability_count': 1}],
            'registry_path': registry_path,
        },
        'runtimes': [],
    }

    def rap(op, params, **kwargs):
        client.calls.append(('rap', op, dict(params or {}), kwargs))
        if op == 'profiles':
            return copy.deepcopy(profiles_body)
        return {'ok': True, 'op': op, 'description': {'runtime_id': 'robot'}}

    client.rap = rap
    _fake_client(monkeypatch, client)
    result = _rpc('rap', {'op': 'profiles'})
    assert not result['isError']
    payload = _payload(result)
    tools = payload['dynamic_tools']
    assert 'registry_path' not in tools
    assert registry_path not in json.dumps(payload, ensure_ascii=False)
    # Everything an agent needs survives: registry policy, capability rows,
    # limits and runtimes.
    assert tools['tools'] == [{'name': 'rap_move_eef', 'capability': 'move_eef',
                               'profile': 'eef',
                               'instances': [{'instance_id': 'left'}]}]
    assert tools['limit'] == 8 and tools['candidate_count'] == 1
    assert tools['runtimes'] == [{'id': 'robot', 'connected': True,
                                  'delivered': False, 'error': '',
                                  'capability_count': 1}]
    assert payload['registry'] == {'enabled': False, 'dynamic_tool_limit': 8}
    # Describe stays the full, untouched contract.
    assert _payload(_rpc('rap', {'op': 'describe'})) == {
        'ok': True, 'op': 'describe', 'description': {'runtime_id': 'robot'}}
    # The projection copies; the legacy result is never mutated in place.
    assert profiles_body['dynamic_tools']['registry_path'] == registry_path
    # A version-1 frozen manifest keeps the historical contract verbatim.
    identifier = _legacy_v1({'platform:rap'})
    legacy = _payload(_rpc('rap', {'op': 'profiles'}, tool_profile=identifier))
    assert legacy['dynamic_tools']['registry_path'] == registry_path


def test_mcp_wire_call_look_pipeline_and_rap_profiles_projections(monkeypatch):
    """The FastMCP v2 wire proxies share the look/rap/pipeline projections."""
    envelope = {
        'ok': True, 'refs': ['attachment://frame/camera_front/f-1'],
        'sections': {'frames': {'frames': [{'frame_id': 'f-1'}]}},
        'hint': ('写配置用 platform_write(changes=[...])；跑动作用 motion_run；'
                 'RAP 原子能力用 rap/rap_* 工具；取图用 attachment(ref=...)。'),
    }
    expected = {'ok': True, 'refs': ['attachment://frame/camera_front/f-1'],
                'sections': {'frames': {'frames': [{'frame_id': 'f-1'}]}}}
    monkeypatch.setattr(platform_mcp, '_core_look',
                        lambda **kwargs: copy.deepcopy(envelope))
    assert mcp_wire.call('look', {'what': 'current'}) == expected
    # Image-block carriers pass through untouched; only the JSON payload is
    # projected.
    block = object()
    monkeypatch.setattr(platform_mcp, '_core_look',
                        lambda **kwargs: [block, copy.deepcopy(envelope)])
    assert mcp_wire.call('look', {'what': 'recent'}) == [block, expected]
    # The legacy envelope is never mutated in place.
    assert 'hint' in envelope

    # A pipeline look step's trace output gets the same projection; other
    # steps (including their own legitimate op hints) stay byte-for-byte.
    pipeline_result = {
        'ok': True, 'steps_total': 2, 'steps_completed': 2,
        'trace': [
            {'index': 0, 'op': 'look', 'ok': True,
             'output': copy.deepcopy(envelope)},
            {'index': 1, 'op': 'rap', 'ok': True,
             'output': {'ok': True, 'op': 'obs',
                        'hint': '重新执行 rap(op="obs", return_mode="refs") '
                                '获取新引用；'}},
        ],
    }
    monkeypatch.setattr(platform_mcp, '_core_pipeline',
                        lambda **kwargs: copy.deepcopy(pipeline_result))
    ran = mcp_wire.call('pipeline', {'steps': [{'op': 'look'}, {'op': 'rap'}]})
    assert 'hint' not in ran['trace'][0]['output']
    assert ran['trace'][0]['output']['refs'] == [
        'attachment://frame/camera_front/f-1']
    assert ran['trace'][1]['output']['hint'].startswith('重新执行 rap(op="obs"')
    # The legacy trace is never mutated in place.
    assert 'hint' in pipeline_result['trace'][0]['output']

    # rap(op="profiles") loses only the local registry path; the odd casing
    # the legacy parser accepts cannot slip the path past the projection.
    profiles = {
        'ok': True, 'op': 'profiles', 'registry': {'enabled': False},
        'dynamic_tools': {'ok': True, 'tools': [],
                          'registry_path': '/data/cerebellum/rap-registry.json'},
    }
    monkeypatch.setattr(platform_mcp, '_core_rap',
                        lambda **kwargs: copy.deepcopy(profiles))
    assert mcp_wire.call('rap', {'op': 'profiles'}) == {
        'ok': True, 'op': 'profiles', 'registry': {'enabled': False},
        'dynamic_tools': {'ok': True, 'tools': []}}
    assert mcp_wire.call('rap', {'op': ' Profiles '}) == {
        'ok': True, 'op': 'profiles', 'registry': {'enabled': False},
        'dynamic_tools': {'ok': True, 'tools': []}}
    assert profiles['dynamic_tools']['registry_path'] == (
        '/data/cerebellum/rap-registry.json')
    # Describe and other rap ops are not projected.
    monkeypatch.setattr(platform_mcp, '_core_rap',
                        lambda **kwargs: {'ok': True, 'op': 'describe'})
    assert mcp_wire.call('rap', {'op': 'describe'}) == {
        'ok': True, 'op': 'describe'}


def test_unprofiled_stdio_look_routes_through_the_wire_projection(
        live, profile_root, monkeypatch):
    """The unprofiled FastMCP surface no longer binds _core_look directly.

    ``look``/``rap``/``pipeline`` used to bypass ``mcp_wire.call`` here, so
    the wire-only projections never ran on this published surface.
    """
    client = FakeClient()
    row = {'stream_id': 'camera_front', 'frame_id': 'f-1',
           'timestamp_unix_ms': 1762600000000, 'byte_length': 2048,
           'ref': 'attachment://frame/camera_front/f-1'}
    envelope = {
        'ok': True, 'as_of_unix_ms': 1762600000000,
        'sections': {'frames': {
            'what': 'current',
            'status': {'busy': False, 'task_id': None},
            'frames': {
                'observation_id': 'obs-1',
                'captured_at_unix_ms': 1762600000000,
                'cache': {}, 'error': None, 'images': None,
                'frames': [dict(row)],
            },
        }},
        'refs': [dict(row)],
        'hint': ('写配置用 platform_write(changes=[...])；跑动作用 motion_run；'
                 'RAP 原子能力用 rap/rap_* 工具；取图用 attachment(ref=...)。'),
    }

    def look(params, **kwargs):
        client.calls.append(('look', dict(params), kwargs))
        return copy.deepcopy(envelope)

    client.look = look
    mcp = platform_mcp.build_mcp(client, rap_tools=False)
    result = asyncio.run(mcp.call_tool('look', {'what': 'current'}))
    # FastMCP returns a CallToolResult for frozen profile proxies but the
    # plain content sequence for the unprofiled stdio surface; both must work.
    if isinstance(result, (list, tuple)):
        text = result[0].text
    else:
        assert result.isError is False
        text = result.content[0].text
    payload = json.loads(text)
    assert 'hint' not in payload
    assert 'platform_write' not in json.dumps(payload, ensure_ascii=False)
    assert payload['refs'] == [row]
    assert payload['sections']['frames']['frames']['frames'] == [row]
    assert client.calls[-1][0] == 'look'
    assert client.calls[-1][1]['include_frames'] == 'inline'


def test_reads_writes_control_cards_attachment_and_motion_forward_exactly(monkeypatch):
    seen = []

    def rec(name):
        def call(**kwargs):
            seen.append((name, kwargs))
            return {'ok': True, 'target': name}
        return call

    for old, wire_name in (
        ('_core_read', 'platform_read'), ('_core_write', 'platform_write'),
        ('_core_control', 'platform_control'), ('_core_cards', 'cards'),
        ('_core_attachment', 'attachment'), ('_core_motion_run', 'motion_run'),
        ('_core_motion_action', 'motion_action'), ('_core_look', 'look'),
        ('_core_rap', 'rap'), ('_core_pipeline', 'pipeline'),
    ):
        monkeypatch.setattr(platform_mcp, old, rec(wire_name))

    cases = [
        ('platform', {'op': 'read', 'params': {'sections': 'settings'}}, 'platform_read',
         {'sections': 'settings'}),
        ('platform', {'op': 'write', 'params': {'changes': [{'path': 'settings.cycles',
                                                             'value': 2}]}},
         'platform_write', {'changes': [{'path': 'settings.cycles', 'value': 2}]}),
        ('platform', {'op': 'control', 'params': {'domain': 'run',
                                                  'operation': 'stop'}},
         'platform_control', {'domain': 'run', 'operation': 'stop'}),
        ('platform', {'op': 'cards', 'params': {'op': 'list'}}, 'cards', {'op': 'list'}),
        ('platform', {'op': 'attachment', 'params': {'ref': 'act:abc',
                                                     'format': 'json'}},
         'attachment', {'ref': 'act:abc', 'format': 'json'}),
        ('motion', {'op': 'run', 'params': {'mode': 'infer', 'instruction': 'pick'}},
         'motion_run', {'mode': 'infer', 'instruction': 'pick'}),
        ('motion', {'op': 'action', 'params': {'action': 'stop'}},
         'motion_action', {'action': 'stop'}),
        ('look', {'what': 'current'}, 'look', {'what': 'current'}),
        ('rap', {'op': 'profiles'}, 'rap', {'op': 'profiles'}),
        ('pipeline', {'steps': [{'op': 'look'}]}, 'pipeline',
         {'steps': [{'op': 'look'}]}),
    ]
    for name, args, expected_name, expected_kwargs in cases:
        assert mcp_wire.call(name, args)['target'] == expected_name
        assert seen[-1] == (expected_name, expected_kwargs)
    with pytest.raises(ValueError, match='unknown platform op'):
        mcp_wire.call('platform', {'op': 'nope'})
    with pytest.raises(ValueError, match='requires op'):
        mcp_wire.call('motion', {'params': {}})


def test_observe_v2_manifest_never_gains_write_cards_or_motion(live, profile_root,
                                                               monkeypatch):
    frozen = profiles.resolve({'profile': 'system1-observe-v1'})
    assert frozen['version'] == 2
    assert {'look', 'platform'} <= set(frozen['wire_names'])
    assert 'motion' not in frozen['wire_names']
    platform_spec = next(spec for spec in frozen['specs'] if spec['name'] == 'platform')
    assert set(platform_spec['inputSchema']['properties']['op']['enum']) == {
        'snapshot', 'run_context', 'read', 'attachment', 'recording_status'}
    assert not any(spec['name'] in {'motion', 'cards'} for spec in frozen['specs'])
    # Old groups are still the internal grants.
    assert 'platform_write' not in frozen['groups']['platform']
    assert 'cards' not in frozen['groups']['platform']
    assert 'motion_run' not in frozen['groups']['platform']

    prepared = store.prepare({'profile': 'system1-observe-v1'})
    calls = []
    monkeypatch.setattr(agent_mcp, '_call_tool',
                        lambda *args, **kwargs: calls.append((args, kwargs)))
    write = _rpc('platform', {'op': 'write', 'params': {
        'changes': [{'path': 'settings.cycles', 'value': 2}]}},
        tool_profile=prepared['header_value'])
    assert write['isError'] is True
    assert 'PermissionError' in write['content'][0]['text']
    cards = _rpc('platform', {'op': 'cards', 'params': {'op': 'list'}},
                 tool_profile=prepared['header_value'])
    assert cards['isError'] is True
    motion = _rpc('motion', {'op': 'run', 'params': {'mode': 'infer'}},
                  tool_profile=prepared['header_value'])
    assert motion['isError'] is True
    forged = _rpc('platform', {'op': 'read', 'params': {'actor': 'operator'}},
                  tool_profile=prepared['header_value'])
    assert forged['isError'] is True
    assert 'PermissionError' in forged['content'][0]['text']
    assert calls == []


def test_v2_wire_does_not_forge_credentials_or_skip_confirm(live, profile_root,
                                                            monkeypatch):
    prepared = store.prepare({'profile': 'custom', 'tools': [
        'platform:platform_read', 'platform:platform_control',
        'platform:motion_run']})
    calls = []
    monkeypatch.setattr(agent_mcp, '_call_tool',
                        lambda *args, **kwargs: calls.append((args, kwargs)))
    forged = _rpc('platform', {'op': 'control', 'params': {
        'domain': 'run', 'operation': 'get', 'payload': {'owner': 'operator'}}},
        tool_profile=prepared['header_value'])
    assert forged['isError'] is True
    assert 'PermissionError' in forged['content'][0]['text']
    # A granted motion_run still forwards confirmation itself; the compact
    # layer never invents or removes confirm=true.
    seen = {}
    monkeypatch.setattr(platform_mcp, '_core_motion_run',
                        lambda **kwargs: seen.update(kwargs) or {'ok': True})
    mcp_wire.call('motion', {'op': 'run', 'params': {
        'mode': 'execute', 'chunks': [[0.0] * 14], 'confirm': True}})
    assert seen['confirm'] is True and seen['mode'] == 'execute'
    assert calls == []


def test_v2_pipeline_children_stay_old_names_and_flat_aliases_are_denied(
        live, profile_root, monkeypatch):
    frozen = profiles.resolve({'profile': 'custom', 'tools': [
        'platform:platform_read', 'platform:platform_write', 'platform:pipeline']})
    pipeline = next(spec for spec in frozen['specs'] if spec['name'] == 'pipeline')
    assert set(pipeline['inputSchema']['properties']['steps']['items'][
        'properties']['op']['enum']) == {'platform_read', 'platform_write'}
    assert '旧名' in pipeline['description']

    prepared = store.prepare({'profile': 'custom', 'tools': [
        'platform:platform_read', 'platform:platform_write', 'platform:pipeline']})
    calls = []
    monkeypatch.setattr(agent_mcp, '_call_tool',
                        lambda *args, **kwargs: calls.append((args, kwargs)))
    denied = _rpc('pipeline', {'steps': [{'op': 'platform_control',
                                          'domain': 'run', 'operation': 'stop'}]},
                  tool_profile=prepared['header_value'])
    assert denied['isError'] is True
    assert 'PermissionError' in denied['content'][0]['text']
    flat = _rpc('platform_write', {'changes': [{'path': 'settings.cycles',
                                                'value': 2}]},
                tool_profile=prepared['header_value'])
    assert flat['isError'] is True
    assert 'PermissionError' in flat['content'][0]['text']
    assert calls == []


def test_v2_manifest_integrity_rejects_widened_enums(live, profile_root):
    prepared = store.prepare({'profile': 'system1-observe-v1'})
    manifest = store.load_manifest(prepared['header_value'])
    tampered = copy.deepcopy(manifest)
    platform_spec = next(spec for spec in tampered['specs']
                         if spec['name'] == 'platform')
    platform_spec['inputSchema']['properties']['op']['enum'].append('write')
    tampered['sha256'] = hashlib.sha256(json.dumps(
        {key: value for key, value in tampered.items() if key != 'sha256'},
        sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    with pytest.raises(ValueError, match='invalid'):
        store._validate(tampered)

    # Pipeline child enum is also committed: a v2 manifest cannot widen it.
    pipeline_prepared = store.prepare({'profile': 'custom', 'tools': [
        'platform:platform_read', 'platform:platform_write', 'platform:pipeline']})
    pipeline_manifest = store.load_manifest(pipeline_prepared['header_value'])
    pipeline = next(spec for spec in pipeline_manifest['specs']
                    if spec['name'] == 'pipeline')
    pipeline['inputSchema']['properties']['steps']['items'][
        'properties']['op']['enum'].append('platform_control')
    pipeline_manifest['sha256'] = hashlib.sha256(json.dumps(
        {key: value for key, value in pipeline_manifest.items()
         if key != 'sha256'}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    with pytest.raises(ValueError, match='invalid'):
        store._validate(pipeline_manifest)


def test_v1_manifest_keeps_exact_flat_names_and_specs(live, profile_root, monkeypatch):
    identifier = _legacy_v1(['platform:platform_read'])
    manifest = store.load_manifest(identifier)
    assert manifest['version'] == 1
    assert manifest['wire_names'] == ['platform_read']

    listing, _ = agent_mcp.rpc({'id': 1, 'method': 'tools/list'},
                               tool_profile=identifier)
    assert [item['name'] for item in listing['result']['tools']] == ['platform_read']

    client = FakeClient()
    _fake_client(monkeypatch, client)
    result = _rpc('platform_read', {'sections': 'settings'}, tool_profile=identifier)
    assert not result['isError']
    assert client.calls[-1][0] == 'read'
    assert client.calls[-1][1]['sections'] == 'settings'

    # V1 keeps its exact flat names/specs/IDs; only the dynamic workflow prose
    # is refreshed, and it must use the names this frozen scope advertises.
    initialized, _ = agent_mcp.rpc({'jsonrpc': '2.0', 'id': 2,
                                    'method': 'initialize', 'params': {}},
                                   tool_profile=identifier)
    instructions = initialized['result']['instructions']
    assert 'platform_read(sections="snapshot")' in instructions
    assert 'exactly ONE' in instructions
    assert 'permission or ability to command motion' in instructions
    assert 'platform(op=' not in instructions
    assert 'run_context' not in instructions


def test_frozen_v1_motion_guidance_uses_queue_without_compact_leak(live, profile_root):
    identifier = _legacy_v1(['platform:platform_read', 'platform:motion_run'])
    manifest = store.load_manifest(identifier)
    assert manifest['wire_names'] == ['motion_run', 'platform_read']

    initialized, _ = agent_mcp.rpc({'jsonrpc': '2.0', 'id': 2,
                                    'method': 'initialize', 'params': {}},
                                   tool_profile=identifier)
    instructions = initialized['result']['instructions']
    assert 'platform_read(sections="snapshot")' in instructions
    assert 'motion_run(mode="queue", instruction="..." or plan=[...])' in instructions
    assert 'confirm=true' in instructions
    assert 'requires_confirmation' in instructions
    assert 'Do not run mode="infer"' in instructions
    assert 'cards/registries/global settings edits' not in instructions
    assert 'card/registry/global settings edits' in instructions
    assert 'check the run receipt/task_id before retrying' in instructions
    assert 'platform(op=' not in instructions and 'motion(op=' not in instructions
    assert 'run_context' not in instructions


def test_plain_direct_client_keeps_hidden_flat_alias(monkeypatch):
    client = FakeClient()
    _fake_client(monkeypatch, client)
    listing, _ = agent_mcp.rpc({'id': 1, 'method': 'tools/list'})
    assert 'platform_read' not in {item['name'] for item in listing['result']['tools']}
    result = _rpc('platform_read', {'sections': 'settings'})
    assert not result['isError']
    assert client.calls[-1][1]['sections'] == 'settings'


def test_default_compact_guidance_is_snapshot_and_queue_first():
    text = platform_mcp.MCP_INSTRUCTIONS
    assert '不要跳过预览' not in text
    assert '先且只做一次' in text and 'platform(op="snapshot")' in text
    assert '只有用户明确要像素或额外状态' in text
    assert '平台可达' in text and '权限控制' in text
    assert 'motion(op="run", params={"mode": "queue", "instruction": "…"})' in text
    assert 'confirm=true' in text and 'requires_confirmation' in text
    assert '不要先跑 mode="infer"' in text
    assert 'task_id/run 回执' in text
    assert 'cards/registries' in text and '全局 settings' in text
    assert 'dry_run/confirm 语义' in text


def test_v2_stdio_proxy_translates_snapshot_before_legacy_call(live, profile_root,
                                                               monkeypatch):
    prepared = store.prepare({'profile': 'custom', 'tools': [
        'platform:platform_read']})
    monkeypatch.setenv('CEREBELLUM_TOOL_PROFILE', prepared['header_value'])
    client = FakeClient()
    mcp = platform_mcp.build_mcp(client, rap_tools=False)
    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    assert tuple(tools) == ('platform',)
    result = asyncio.run(mcp.call_tool('platform', {'op': 'snapshot'}))
    assert result.isError is False
    kind, params, _kwargs = client.calls[-1]
    assert kind == 'read'
    assert params['sections'] == 'snapshot' and params['include_frames'] == 'refs'
    assert 0 < params['budget_bytes'] <= mcp_wire.WIRE_MAX_BUDGET_BYTES


def test_observe_v2_descriptions_and_instructions_route_only_granted_ops(
        live, profile_root, monkeypatch):
    frozen = profiles.resolve({'profile': 'system1-observe-v1'})
    platform = next(spec for spec in frozen['specs'] if spec['name'] == 'platform')
    schema = platform['inputSchema']
    assert schema['properties']['op']['enum'] == [
        'snapshot', 'run_context', 'read', 'attachment', 'recording_status']
    assert [example['op'] for example in schema['examples']] == [
        'snapshot', 'run_context', 'read', 'attachment', 'recording_status']
    description = platform['description']
    assert (description.index('platform(op="snapshot")')
            < description.index('platform(op="run_context"')
            < description.index('platform(op="read"'))
    assert '"sections":"cards"' in description and '"limit":5' in description
    assert 'rec:<id>/manifest' in description
    assert '先且只做一次 snapshot' in description
    assert '控制准入分开' in description
    assert '不要用读取结果推断可以发车' in description
    assert 'op="write"' not in description
    assert 'op="control"' not in description
    assert 'op="cards"' not in description
    assert 'runs' in schema['properties']['params']['description']
    assert all(example['op'] in schema['properties']['op']['enum']
               for example in schema['examples'])

    # The wording changed; the old grants did not.  A card read through the
    # granted read op is allowed, while the cards/write operations stay denied.
    profiles.operation_allowed('platform', {
        'op': 'read', 'params': {'sections': 'cards', 'limit': 5}},
        frozen['groups'])
    for denied in (
        {'op': 'cards', 'params': {'op': 'list'}},
        {'op': 'write', 'params': {'changes': [
            {'path': 'settings.cycles', 'value': 2}]}},
    ):
        with pytest.raises(PermissionError):
            profiles.operation_allowed('platform', denied, frozen['groups'])

    text = profiles.instructions(frozen)
    assert 'platform(op="snapshot")' in text
    assert 'exactly ONE platform(op="snapshot")' in text
    assert 'Report platform/robot reachability and frame readability separately' in text
    assert 'run_context' in text and 'read(sections="runs")' in text
    assert '"sections":"cards","limit":5' in text
    assert 'rec:<id>/manifest' in text
    assert 'format="json"' in text
    assert 'motion(op="run"' not in text

    # The card route is not just prose: one read call succeeds under the
    # unchanged platform_read grant, with no cards grant added.
    prepared = store.prepare({'profile': 'system1-observe-v1'})
    client = FakeClient()
    monkeypatch.setattr(agent_mcp, '_in_process_client', lambda actor='': client)
    result = _rpc('platform', {'op': 'read', 'params': {
        'sections': 'cards', 'limit': 5}}, tool_profile=prepared['header_value'])
    assert not result['isError']
    assert client.calls[-1][0] == 'read'
    assert client.calls[-1][1]['sections'] == 'cards'
    assert client.calls[-1][1]['limit'] == 5


def test_frozen_motion_descriptions_only_advertise_granted_ops():
    run_only = mcp_wire.spec_for('motion', {'platform': ['motion_run']})
    run_schema = run_only['inputSchema']
    assert run_schema['properties']['op']['enum'] == ['run']
    assert {example['op'] for example in run_schema['examples']} == {'run'}
    assert 'action' not in run_schema['properties']['op']['description']
    run_text = run_only['description']
    assert 'mode":"queue"' in run_text and 'confirm=true' in run_text
    assert 'requires_confirmation' in run_text
    assert '不要先跑 mode="infer" 或独立 VLA 推理做预检' in run_text
    assert 'cards/registries/全局 settings 编辑' in run_text
    assert '核对 run 回执/task_id' in run_text
    assert 'mode=queue' in run_schema['properties']['params']['description']

    action_only = mcp_wire.spec_for('motion', {'platform': ['motion_action']})
    action_schema = action_only['inputSchema']
    assert action_schema['properties']['op']['enum'] == ['action']
    assert {example['op'] for example in action_schema['examples']} == {'action'}
    assert 'queue' not in action_schema['properties']['params']['description']
    assert 'mode="queue"' not in action_only['description']


def test_snapshot_boolean_frames_and_read_runs_alias_are_narrow(
        live, profile_root, monkeypatch):
    from domains import agent_surface

    client = FakeClient()
    monkeypatch.setattr(agent_mcp, '_in_process_client', lambda actor='': client)
    for value, expected in ((True, 'refs'), (False, 'none')):
        result = _rpc('platform', {'op': 'snapshot',
                                   'params': {'include_frames': value}})
        assert not result['isError']
        assert client.calls[-1][1]['include_frames'] == expected
        assert client.calls[-1][1]['sections'] == 'snapshot'

    # ``runs`` is accepted as a natural alias only at section selection; the
    # advertised schema and payload key remain ``tasks``.
    assert agent_surface._select_sections('runs') == ['tasks']
    assert agent_surface._select_sections('overview,runs') == ['overview', 'tasks']
    assert 'runs' not in agent_surface.READ_SECTIONS


def test_canonical_manifest_meta_keeps_legacy_flat_and_json_full(monkeypatch):
    manifest = {
        'schema_version': 1,
        'task_id': 'run-rec',
        'status': 'ready',
        'package_bytes': 987654,
        'duration_s': 12.5,
        'instruction': 'full manifest text must stay behind explicit json',
        'videos': {'front': {'file': 'front.mp4', 'bytes': 5000}},
        'errors': [],
    }
    attachment_spec = next(item for item in platform_mcp.CORE_TOOL_SPECS
                           if item['name'] == 'attachment')
    monkeypatch.setitem(attachment_spec, 'fn',
                        lambda **_: copy.deepcopy(manifest))
    monkeypatch.setattr(agent_mcp, '_in_process_client', lambda actor='': object())

    ref = 'rec:run-rec/manifest'
    # Flat/v1 attachment and canonical explicit json preserve the exact manifest.
    for result in (
        _rpc('attachment', {'ref': ref}),
        _rpc('attachment', {'ref': ref, 'format': 'meta'}),
        _rpc('platform', {'op': 'attachment',
                          'params': {'ref': ref, 'format': 'json'}}),
    ):
        assert result['isError'] is False
        assert _payload(result) == manifest

    # Canonical absent/meta format projects only the already fetched manifest.
    omitted = _payload(_rpc('platform', {
        'op': 'attachment', 'params': {'ref': ref}}))
    explicit = _payload(_rpc('platform', {
        'op': 'attachment', 'params': {'ref': ref, 'format': 'meta'}}))
    assert omitted == explicit
    meta = explicit
    assert meta['kind'] == 'recording_manifest'
    assert meta['ref'] == ref and meta['reference'] == ref
    assert meta['task_id'] == 'run-rec'
    assert meta['content_type'] == 'application/json'
    assert meta['status'] == 'ready' and meta['playable'] is True
    assert meta['package_bytes'] == manifest['package_bytes']
    expected = len(json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                              separators=(',', ':')).encode('utf-8'))
    assert meta['byte_length'] == expected
    assert meta['byte_length'] != len(json.dumps(
        meta, ensure_ascii=False, sort_keys=True, separators=(',', ':')))
    assert 'resolved original manifest' in meta['byte_length_scope']
    for leaked in ('videos', 'instruction', 'errors', 'duration_s',
                   'schema_version'):
        assert leaked not in meta

    # The stdio path uses the same helper; flat names and explicit json do not.
    monkeypatch.setattr(platform_mcp, '_core_attachment',
                        lambda **_: copy.deepcopy(manifest))
    assert mcp_wire.call('platform', {
        'op': 'attachment', 'params': {'ref': ref}}) == meta
    assert mcp_wire.call('attachment', {'ref': ref}) == manifest
    assert mcp_wire.call('platform', {
        'op': 'attachment', 'params': {'ref': ref,
                                       'format': 'json'}}) == manifest
    assert mcp_wire.call('platform', {
        'op': 'attachment',
        'params': {'ref': 'rec:run-rec/download'}}) == manifest


def test_native_pipeline_matches_direct_rap_motion_and_context(monkeypatch):
    client = FakeClient()
    _fake_client(monkeypatch, client)
    calls = [
        {'tool': 'platform', 'arguments': {'op': 'snapshot', 'params': {'include_frames': False}}},
        {'tool': 'rap', 'arguments': {'op': 'status', 'params': {'machine_id': 'sim'}}},
        {'tool': 'motion', 'arguments': {'op': 'run', 'params': {'mode': 'infer', 'execute': False}}},
    ]
    direct = [_payload(_rpc(step['tool'], step['arguments'])) for step in calls]
    direct_calls = list(client.calls)
    client.calls.clear()
    result = _payload(_rpc('pipeline', {'steps': calls}))
    assert result['ok'] is True
    assert [row['output'] for row in result['trace']] == direct
    assert client.calls == direct_calls


@pytest.mark.parametrize('transport', ['http', 'stdio'])
def test_frozen_pipeline_checks_resolved_objects_before_call(transport, live, profile_root, monkeypatch):
    prepared = store.prepare({'profile': 'custom', 'tools': [
        'platform:platform_read', 'platform:platform_write', 'platform:pipeline']})
    client = FakeClient()
    # Two fixture results represent ordinary and restricted settings. Only the
    # granted, schema-valid, resolved write may reach the fake write handler.
    def read(params, **kwargs):
        return {'ok': True, 'allowed': [{'path': 'settings.cycles', 'value': 2}],
                'restricted': [{'path': 'settings.agent_tools', 'value': {}}]}
    client.read = read
    args = {'steps': [
        {'tool': 'platform', 'arguments': {'op': 'read', 'params': {'sections': 'settings'}}},
        {'tool': 'platform', 'arguments': {'op': 'write', 'params': {'changes': '$1.allowed'}}},
        {'tool': 'platform', 'arguments': {'op': 'write', 'params': {'changes': '$1.restricted'}}},
    ]}
    if transport == 'http':
        _fake_client(monkeypatch, client)
        result = _rpc('pipeline', args, tool_profile=prepared['header_value'])
        assert result['isError'] is True
        payload = _payload(result)
    else:
        monkeypatch.setenv('CEREBELLUM_TOOL_PROFILE', prepared['header_value'])
        server = platform_mcp.build_mcp(client, rap_tools=False)
        result = asyncio.run(server.call_tool('pipeline', args))
        assert result.isError is True
        payload = json.loads(result.content[0].text)
    assert payload['steps_failed'] == 1 and payload['steps_completed'] == 3
    assert 'PermissionError' in payload['trace'][2]['error']
    assert [call[0] for call in client.calls] == ['write']
    assert client.calls[0][1]['changes'] == [{'path': 'settings.cycles', 'value': 2}]


def test_pipeline_preserves_historical_frozen_schema(live, profile_root, monkeypatch):
    selection = {'profile': 'custom', 'tools': ['platform:look', 'platform:pipeline']}
    snapshot = profiles.resolve(selection)
    schema = next(spec['inputSchema'] for spec in snapshot['specs'] if spec['name'] == 'pipeline')
    old_item = {'type': 'object', 'properties': {'op': {'type': 'string', 'enum': ['look']}},
                'required': ['op']}
    schema['properties']['steps']['items'] = old_item
    snapshot.pop('sha256')
    snapshot['sha256'] = hashlib.sha256(json.dumps(
        snapshot, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    token = store._save(snapshot)
    _fake_client(monkeypatch, FakeClient())
    assert _payload(_rpc('pipeline', {'steps': [{'op': 'look'}]}, tool_profile=token))['ok']
    assert _rpc('pipeline', {'steps': [{'tool': 'look', 'arguments': {}}]}, tool_profile=token)['isError']


def test_recording_status_grant_is_composable_without_any_flat_step(live):
    import jsonschema

    manifest = profiles.resolve({'profile': 'custom', 'tools': [
        'platform:recording_status', 'platform:pipeline']})
    spec = next(spec for spec in manifest['specs'] if spec['name'] == 'pipeline')
    item = spec['inputSchema']['properties']['steps']['items']
    assert item['properties']['tool']['enum'] == ['platform']
    assert 'op' not in item['properties']
    jsonschema.Draft202012Validator.check_schema(spec['inputSchema'])
    store._validate(manifest)


@pytest.mark.parametrize('no_sdk', [False, True])
@pytest.mark.parametrize('detail', ['compact', 'full'])
def test_pipeline_media_order_caps_rows_and_failed_child(monkeypatch, tmp_path, no_sdk, detail):
    if no_sdk:
        monkeypatch.setattr(platform_mcp, '_image_block', lambda payload: None)
    monkeypatch.setenv('CEREBELLUM_MCP_RESULT_DETAIL', detail)
    monkeypatch.setenv('CEREBELLUM_MCP_RECEIPT_DIR', str(tmp_path))
    client = FakeClient()
    _fake_client(monkeypatch, client)
    images = [
        {'frame_id': 'refs-only', 'ref': 'attachment://frame/no-pixels'},
        {'frame_id': 'f1', 'base64': 'QQ==', 'media_type': 'image/png'},
        {'frame_id': 'f2', 'base64': 'Qg==', 'media_type': 'image/jpeg'},
    ]
    def look(params, **kwargs):
        return {'ok': True, 'sections': {'frames': {'frames': {'images': copy.deepcopy(images)}}}}
    client.look = look
    steps = [{'tool': 'look', 'arguments': {}}, {'tool': 'look', 'arguments': {}},
             {'tool': 'platform', 'arguments': {'op': 'read', 'params': {'wait_s': 'bad'}}}]
    result = _rpc('pipeline', {'steps': steps, 'collect_images': 3})
    assert result['isError'] is True
    assert [(block['data'], block['mimeType']) for block in result['content'] if block['type'] == 'image'] == [
        ('QQ==', 'image/png'), ('Qg==', 'image/jpeg'), ('QQ==', 'image/png')]
    payload = json.loads(result['content'][-1]['text'])
    assert payload['steps_failed'] == 1
    assert payload['trace'][-1]['output']['code'] == 'invalid_arguments'
    assert [(row['image_offset'], row['image_count']) for row in payload['trace']] == [(0, 2), (2, 1), (3, 0)]
    assert [[frame.get('image_index') for frame in row['output']['sections']['frames']['frames']['images']]
            for row in payload['trace'][:2]] == [[None, 0, 1], [None, 2, None]]
    assert 'base64' not in json.dumps(payload)
    zero = _rpc('pipeline', {'steps': steps[:2], 'collect_images': 0})
    assert len(zero['content']) == 1 and _payload(zero)['images_returned'] == 0
    assert 'base64' not in zero['content'][0]['text']


@pytest.mark.parametrize('detail', ['full', 'compact'])
def test_unprofiled_stdio_pipeline_reports_an_aborted_child(detail, tmp_path):
    client = FakeClient()
    server = platform_mcp.build_mcp(client, rap_tools=False, result_detail=detail, receipt_dir=str(tmp_path))
    result = asyncio.run(server.call_tool('pipeline', {'steps': [
        {'tool': 'rap', 'arguments': {'op': 'status'}},
        {'tool': 'platform', 'arguments': {'op': 'read', 'params': {'wait_s': 'bad'}}},
    ]}))
    assert result.isError and json.loads(result.content[-1].text)['steps_failed'] == 1
    assert [call[0] for call in client.calls] == ['rap']


def test_pipeline_attachment_reads_the_same_compact_receipt_as_a_direct_call(tmp_path, monkeypatch):
    from mcp_result_view import native_result_view

    monkeypatch.setenv('CEREBELLUM_MCP_RESULT_DETAIL', 'compact')
    monkeypatch.setenv('CEREBELLUM_MCP_RECEIPT_DIR', str(tmp_path))
    _fake_client(monkeypatch, FakeClient())
    archived = [{'ok': True}, {'sections': {'frames': {'frames': {'images': [
        {'content_type': 'image/png', 'base64': 'QQ=='},
    ]}}}}]
    params = {'op': 'attachment', 'params': {'ref': native_result_view().store.save(archived), 'format': 'json'}}
    direct = _payload(_rpc('platform', params))
    result = _payload(_rpc('pipeline', {'steps': [{'tool': 'platform', 'arguments': params}]}))
    assert result['trace'][0]['output'] == direct == archived
    assert result['images_returned'] == 0
