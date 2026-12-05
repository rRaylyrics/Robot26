"""Opt-in projection through the native tools, with full-result recovery."""
import asyncio
import base64
import copy
import json
import stat

import pytest

import platform_mcp
from mcp_result_view import ModelResultView, ReceiptStore


def action_result():
    return {
        "ok": True, "op": "call", "executed": True, "status": "succeeded",
        "action_id": "action-1", "request_id": "request-1",
        "result": {
            "status": "succeeded", "action_id": "action-1", "request_id": "request-1",
            "result": {
                "completion": "commands_sent", "target_reached": False,
                "feedback": {"left": {"position_error": 0.081, "measured_pose": [1, 2, 3],
                                      "collision": {"contact": "table", "margin": -0.01}}},
                "executed_steps": 35, "remaining_steps": 415,
                "recording": {"status": "succeeded", "keyframe_error": "partial",
                              "directory": "/recordings/action-1", "manifest": "/manifest.json",
                              "files": [{"path": "/video" * 100, "sha256": "a" * 64,
                                         "error": "disk full", "camera": "left"}],
                              "keyframes": [{"path": "/frame" * 100}]},
                "new_feedback_field": {"confidence": 0.1},
            },
        },
    }


def test_action_keeps_physical_failure_and_restores_original(tmp_path):
    view = ModelResultView(str(tmp_path))
    original = action_result()
    saved = copy.deepcopy(original)
    result = view.project(original)
    assert original == saved
    assert result["status"] == "succeeded"
    feedback = result["result"]["result"]
    assert feedback["target_reached"] is False
    assert feedback["feedback"] == saved["result"]["result"]["feedback"]
    assert feedback["completion"] == "commands_sent"
    assert feedback["new_feedback_field"] == {"confidence": 0.1}
    assert feedback["recording"]["keyframe_error"] == "partial"
    assert feedback["recording"]["files_issues"][0]["value"] == "disk full"
    assert "files" not in feedback["recording"]
    assert view.store.read(result["full_receipt"]) == saved
    assert stat.S_IMODE(next(tmp_path.glob('*.json')).stat().st_mode) == 0o600


def test_no_masking_of_contradictory_or_partial_status(tmp_path):
    original = action_result()
    original["result"]["status"] = "cancelled"
    original["result"]["error"] = "partially executed before disconnect"
    result = ModelResultView(str(tmp_path)).project(original)
    assert result["status"] == "succeeded"
    assert result["result"]["status"] == "cancelled"
    assert result["result"]["error"] == original["result"]["error"]


def test_archive_failure_returns_full_execution_feedback(tmp_path, monkeypatch):
    view = ModelResultView(str(tmp_path))
    monkeypatch.setattr(view.store, 'save', lambda _: (_ for _ in ()).throw(OSError('disk full')))
    original = action_result()
    result = view.project(original)
    assert result.pop('result_view_warning')
    assert result == original


def test_receipt_reference_cannot_escape_and_tamper_is_detected(tmp_path):
    store = ReceiptStore(str(tmp_path))
    with pytest.raises(ValueError):
        store.read('receipt:../../other')
    ref = store.save({'ok': True})
    next(tmp_path.glob('*.json')).write_text('{}')
    with pytest.raises(ValueError):
        store.read(ref)


def description():
    definition = {"kind": "action", "profile": "eef.v1", "summary": "Move end effector",
                  "input": {"type": "object", "properties": {"steps": {"type": "integer"}}},
                  "output": {"recording": {"status": "schema", "files": {"type": "array"}}},
                  "semantics": {"duration": "fixed control budget", "default_steps": 10,
                                "reference_frame": "environment_world", "position_unit": "m",
                                "pose_format": "xyz_xyzw", "notes": "contract" * 60}}
    return {"protocol_version": "2", "capabilities": [
        {"instance_id": side, "capability": "move_eef", "definition": copy.deepcopy(definition),
         "verification": "simulated"} for side in ['left', 'right']]}


def test_describe_contracts_are_exact_and_distinct_semantics_remain_distinct(tmp_path):
    from domains.rap import _capability_rows
    desc = description()
    original = {"ok": True, "op": "describe", "description": desc,
                "capabilities": _capability_rows(desc)}
    result = ModelResultView(str(tmp_path)).project(original)
    assert 'capabilities' not in result
    compact = result['description']
    assert len(compact['capability_definitions']) == 1
    for new, old in zip(compact['capabilities'], desc['capabilities']):
        assert compact['capability_definitions'][new['definition_ref']] == old['definition']
    original['description']['capabilities'][1]['definition']['semantics']['default_steps'] = 20
    original['capabilities'] = _capability_rows(original['description'])
    result = ModelResultView(str(tmp_path)).project(original)
    assert len(result['description']['capability_definitions']) == 2


def test_profiles_preserves_delivery_and_all_contract_fields(tmp_path):
    from domains.rap import _capability_rows
    rows = _capability_rows(description())
    for row in rows:
        row.update(exposed=False, expose_reason='simulated')
    original = {'ok': True, 'op': 'profiles', 'runtimes': [{'id': 'robot', 'capabilities': rows}],
                'dynamic_tools': {'tools': [{'name': 'rap_move_eef',
                                            'input_schema': rows[0]['input_schema']}],
                                  'not_exposed': [{'reason': 'simulated'}]}}
    result = ModelResultView(str(tmp_path)).project(original)
    for old, row in zip(rows, result['runtimes'][0]['capabilities']):
        contract = result['capability_definitions'][row['contract_ref']]
        restored = {**row, **contract}; restored.pop('contract_ref')
        assert restored == old
    assert result['dynamic_tools']['not_exposed'] == original['dynamic_tools']['not_exposed']


def test_images_and_temporal_identity_are_not_replaced(tmp_path):
    image = object()
    metadata = {'ok': True, 'images': [{'camera': 'left', 'frame_id': '42',
                 'observation_id': 'obs', 't_ms': 1000, 'width': 640,
                 'ref': 'attachment://frame/left/42', 'path': '/long' * 100,
                 'sha256': 'a' * 64, 'bytes': 90000}]}
    result = ModelResultView(str(tmp_path)).project([image, metadata])
    assert result[0] is image
    expected = {k:v for k,v in metadata['images'][0].items() if k not in {'path', 'sha256', 'bytes'}}
    assert result[1]['images'][0] == expected


def test_rap_observation_exact_refs_survive_compact(tmp_path):
    observation = {
        'ok': True, 'op': 'obs', 'runtime': 'robot', 'request': {'targets': []},
        'frame': {'samples': [{
            'target': {'instance_id': 'camera.front', 'capability': 'rgb'},
            'timestamp_unix_ns': 1234567000, 'clock_id': 'source-clock',
            'frame_id': 'frame-42', 'encoding': 'jpeg', 'media_type': 'image/jpeg',
            'byte_length': 90000, 'ref': 'attachment://rap-observation/opaque-token',
            'ref_kind': 'rap_observation', 'ref_expires_at_unix_ms': 9999999999999,
            'ref_note': 'exact source sample; never a newer frame',
            'base64': 'A' * 5000}]},
    }
    view = ModelResultView(str(tmp_path))
    result = view.project(observation)
    sample = result['frame']['samples'][0]
    assert sample['ref'] == 'attachment://rap-observation/opaque-token'
    assert sample['frame_id'] == 'frame-42'
    assert sample['ref_expires_at_unix_ms'] == 9999999999999
    assert view.store.read(result['full_receipt']) == observation


def test_inline_rap_carrier_keeps_native_images(tmp_path, monkeypatch):
    carrier = {
        '_rap_inline_images': [{'base64': 'YWJj', 'mimeType': 'image/png',
                                'frame_id': 'frame-42'}],
        '_rap_payload': {'ok': True, 'op': 'obs', 'frame': {'samples': [
            {'frame_id': 'frame-42', 'encoding': 'png', 'byte_length': 3,
             'image_block': True}]}},
    }
    monkeypatch.setattr(platform_mcp, '_image_block',
                        lambda payload: ('image', payload['base64'], payload.get('frame_id')))
    wrapped = ModelResultView(str(tmp_path)).wrap(lambda: carrier, 'rap', native=True)
    result = wrapped()
    assert result[0] == ('image', 'YWJj', 'frame-42')
    assert result[1]['full_receipt'].startswith('receipt:')
    assert result[1]['frame']['samples'][0]['frame_id'] == 'frame-42'


class Client(platform_mcp.ControlPlaneClient):
    def __init__(self):
        super().__init__('http://127.0.0.1:1')
        self.calls = []

    def rap(self, op, params, **kwargs):
        self.calls.append((op, copy.deepcopy(params), kwargs))
        if op == 'dynamic_tools':
            return {'ok': True, 'tools': []}
        return action_result()


def call(server, name, arguments):
    blocks = asyncio.run(server.call_tool(name, arguments))
    if hasattr(blocks, 'content'):
        blocks = blocks.content
    if isinstance(blocks, tuple):
        blocks = blocks[0]
    return json.loads(blocks[0].text)


def test_native_mcp_schema_and_single_execution_unchanged(tmp_path):
    full_client = Client()
    full = platform_mcp.build_mcp(full_client, rap_tools=False)
    schemas = [t.model_dump(mode='json') for t in asyncio.run(full.list_tools())]
    args = {'op': 'call', 'params': {'targets': [{'instance_id': 'left', 'capability': 'move_eef',
            'action': {'target_pose': [0,0,1,0,0,0,1], 'steps': 100}}]}, 'confirm': True}
    raw = call(full, 'rap', args)
    assert raw == action_result()
    compact_client = Client()
    compact = platform_mcp.build_mcp(compact_client, rap_tools=False,
                                     result_detail='compact', receipt_dir=str(tmp_path))
    assert [t.model_dump(mode='json') for t in asyncio.run(compact.list_tools())] == schemas
    reduced = call(compact, 'rap', args)
    assert compact_client.calls == full_client.calls
    assert len(compact_client.calls) == 1
    recovered = call(compact, 'platform', {'op': 'attachment', 'params': {
        'ref': reduced['full_receipt'], 'format': 'json'}})
    assert recovered == raw
    assert len(compact_client.calls) == 1


def test_default_small_results_and_preview_are_unmodified(tmp_path):
    view = ModelResultView(str(tmp_path))
    for result in [{'ok': True}, {'ok': False, 'execution_unknown': True, 'request_id': 'r'},
                   {'ok': True, 'preview': True, 'executed': False,
                    'semantics_warning': 'schema validation only'}]:
        assert view.project(result) is result
    assert not list(tmp_path.iterdir())


def test_compact_requires_archive_and_valid_mode():
    with pytest.raises(ValueError):
        platform_mcp.build_mcp(Client(), rap_tools=False, result_detail='compact')
    with pytest.raises(ValueError):
        platform_mcp.build_mcp(Client(), rap_tools=False, result_detail='other')


def test_native_describe_returns_all_rules_in_one_backend_query(tmp_path):
    from domains.rap import _capability_rows
    desc = description()
    desc['capabilities'][0]['definition']['future_execution_rule'] = {'mode': 'required'}
    raw = {'ok': True, 'op': 'describe', 'description': desc, 'capabilities': _capability_rows(desc)}

    class DescribeClient(Client):
        def rap(self, op, params, **kwargs):
            self.calls.append((op, copy.deepcopy(params), kwargs))
            return copy.deepcopy(raw)

    client = DescribeClient()
    original_client = DescribeClient()
    original_server = platform_mcp.build_mcp(original_client, rap_tools=False)
    assert call(original_server, 'rap', {'op': 'describe'}) == raw
    server = platform_mcp.build_mcp(client, rap_tools=False,
                                    result_detail='compact', receipt_dir=str(tmp_path))
    wire = asyncio.run(server.call_tool('rap', {'op': 'describe'}))
    text = wire.content[0].text if hasattr(wire, 'content') else wire[0].text
    result = json.loads(text)
    if hasattr(wire, 'structuredContent'):
        assert wire.structuredContent == result
    assert '\n' not in text  # JSON string newlines remain escaped, formatting does not add any.
    assert len(client.calls) == 1
    assert client.calls == original_client.calls
    assert 'next' not in result
    assert result.get('contracts_included') is not False
    for old, row in zip(desc['capabilities'], result['description']['capabilities'], strict=True):
        definition = result['description']['capability_definitions'][row['definition_ref']]
        assert definition == old['definition']
    assert call(server, 'platform', {'op': 'attachment', 'params': {
        'ref': result['full_receipt'], 'format': 'json'}}) == raw
    assert len(client.calls) == 1  # Full archive read is local and optional.


def test_binary_depth_is_archived_but_readable_state_and_schema_are_kept(tmp_path):
    source = {'op': 'obs', 'frame': {'samples': [
        {'target': {'instance_id': 'camera.front', 'capability': 'depth'},
         'content_type': 'application/octet-stream', 'data': 'A' * 48000,
         'metadata': {'dtype': 'float32', 'shape': [480, 640], 'unit': 'm'}},
        {'target': {'instance_id': 'left', 'capability': 'state'}, 'values': {'position': [1, 2, 3]}}
    ]}, 'input_schema': {'example': {'base64': 'A' * 5000}}}
    view = ModelResultView(str(tmp_path))
    result = view.project(source)
    assert result['frame']['samples'][0]['data'].startswith('[binary field archived:')
    assert result['frame']['samples'][0]['metadata'] == source['frame']['samples'][0]['metadata']
    assert result['frame']['samples'][1] == source['frame']['samples'][1]
    assert result['input_schema'] == source['input_schema']
    assert view.store.read(result['full_receipt']) == source


def test_dynamic_device_tool_preserves_schema_and_execution_arguments(tmp_path, monkeypatch):
    tool = {'name': 'rap_move_eef', 'runtime': 'robot', 'capability': 'move_eef',
            'profile': 'eef', 'summary': 'Move', 'instances': [{'instance_id': 'left'}],
            'input_schema': {'type': 'object', 'properties': {'steps': {'type': 'integer'}}}}
    monkeypatch.setattr(platform_mcp, '_rap_catalog_with_wait', lambda _: [tool])
    full_client = Client()
    full = platform_mcp.build_mcp(full_client)
    full_schema = [t.model_dump(mode='json') for t in asyncio.run(full.list_tools())]
    args = {'targets': [{'instance_id': 'left', 'capability': 'move_eef', 'action': {'steps': 100}}],
            'confirm_motion': True, 'request_id': 'fixed'}
    raw = call(full, 'rap_move_eef', args)
    compact_client = Client()
    compact = platform_mcp.build_mcp(compact_client, result_detail='compact', receipt_dir=str(tmp_path))
    assert [t.model_dump(mode='json') for t in asyncio.run(compact.list_tools())] == full_schema
    result = call(compact, 'rap_move_eef', args)
    assert compact_client.calls == full_client.calls
    assert call(compact, 'platform', {'op': 'attachment', 'params': {
        'ref': result['full_receipt'], 'format': 'json'}}) == raw


def test_parallel_receipts_publish_one_complete_file(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    store = ReceiptStore(str(tmp_path))
    value = action_result()
    with ThreadPoolExecutor(max_workers=8) as executor:
        refs = list(executor.map(store.save, [value] * 16))
    assert len(set(refs)) == 1
    assert store.read(refs[0]) == value
    assert len(list(tmp_path.iterdir())) == 1


def test_rap_rgb_observation_is_inline_and_original_receipt_remains_exact(tmp_path, monkeypatch):
    image = object()
    seen = []
    monkeypatch.setattr(platform_mcp, '_image_block', lambda payload: seen.append(payload) or image)
    original = {'ok': True, 'op': 'obs', 'frame': {'samples': [
        {'target': {'instance_id': 'camera.front', 'capability': 'rgb'},
         'encoding': 'png', 'data': 'YQ==' * 2000, 'timestamp_unix_ns': '123'},
        {'target': {'instance_id': 'camera.front', 'capability': 'depth'},
         'encoding': 'npy', 'data': 'Yg==' * 2000, 'timestamp_unix_ns': '123'},
    ]}}
    before = copy.deepcopy(original)
    view = ModelResultView(str(tmp_path))
    result = view.wrap(lambda: original, 'rap')()
    assert result[0] is image
    assert seen == [{'base64': before['frame']['samples'][0]['data'], 'content_type': 'image/png'}]
    rgb, depth = result[1]['frame']['samples']
    assert rgb['image_content_index'] == 0 and 'data' not in rgb
    assert rgb['target'] == before['frame']['samples'][0]['target']
    assert rgb['timestamp_unix_ns'] == '123'
    assert depth['encoding'] == 'npy' and 'image_content_index' not in depth
    assert view.store.read(result[1]['full_receipt']) == before
    assert original == before


def test_rap_rgb_archive_failure_does_not_remove_pixels(tmp_path, monkeypatch):
    image = object()
    monkeypatch.setattr(platform_mcp, '_image_block', lambda payload: image)
    original = {'ok': True, 'op': 'obs', 'frame': {'samples': [{'encoding': 'png', 'data': 'YQ=='}]}}
    view = ModelResultView(str(tmp_path))
    monkeypatch.setattr(view.store, 'save', lambda value: (_ for _ in ()).throw(OSError('disk full')))
    result = view.wrap(lambda: original, 'rap')()
    assert result == [image, original]


def test_platform_http_mcp_uses_same_projection_and_full_receipt(tmp_path, monkeypatch):
    import agent_mcp
    client = Client()
    monkeypatch.setattr(agent_mcp, '_in_process_client', lambda actor='': client)
    monkeypatch.setenv('CEREBELLUM_MCP_RESULT_DETAIL', 'compact')
    monkeypatch.setenv('CEREBELLUM_MCP_RECEIPT_DIR', str(tmp_path))
    args = {'op':'call','params':{'targets':[]},'confirm':True}
    def rpc(name, arguments):
        result, code = agent_mcp.rpc({'id':1,'method':'tools/call',
                                      'params':{'name':name,'arguments':arguments}})
        assert code == 200 and not result['result']['isError'], result
        return json.loads(result['result']['content'][0]['text'])
    compact = rpc('rap',args)
    assert compact['result']['result']['target_reached'] is False
    assert len(client.calls) == 1
    restored = rpc('attachment', {'ref':compact['full_receipt'],'format':'json'})
    assert restored == action_result()
    assert len(client.calls) == 1  # archive lookup does not replay action
    monkeypatch.setenv('CEREBELLUM_MCP_RESULT_DETAIL','full')
    assert rpc('rap',args) == action_result()
    assert len(client.calls) == 2


def test_platform_http_describe_contracts_remain_inline(tmp_path, monkeypatch):
    import agent_mcp
    from domains.rap import _capability_rows
    desc = description()
    raw = {'ok':True,'op':'describe','description':desc,'capabilities':_capability_rows(desc)}
    class DescribeClient(Client):
        def rap(self,*args,**kwargs):
            self.calls.append(args)
            return copy.deepcopy(raw)
    client = DescribeClient()
    monkeypatch.setattr(agent_mcp,'_in_process_client',lambda actor='':client)
    monkeypatch.setenv('CEREBELLUM_MCP_RESULT_DETAIL','compact')
    monkeypatch.setenv('CEREBELLUM_MCP_RECEIPT_DIR',str(tmp_path))
    result,_=agent_mcp.rpc({'id':2,'method':'tools/call','params':{'name':'rap','arguments':{'op':'describe'}}})
    value=json.loads(result['result']['content'][0]['text'])
    assert value['description']['capability_definitions']['d1']==desc['capabilities'][0]['definition']
    assert len(client.calls)==1


def _http_tool(agent_mcp, name, arguments, request_id=1):
    response, status = agent_mcp.rpc({
        'jsonrpc': '2.0', 'id': request_id, 'method': 'tools/call',
        'params': {'name': name, 'arguments': arguments}})
    assert status == 200
    assert 'result' in response, response
    return response['result']


def _spec_for(name):
    return next(item for item in platform_mcp.CORE_TOOL_SPECS
                if item['name'] == name)


def test_http_compact_mcpless_frames_keep_pixels_receipt_and_no_replay(tmp_path, monkeypatch):
    """Regression for F1: compact projection must not archive image bytes."""
    import agent_mcp
    raw = base64.b64encode(b'PNG-PIXELS').decode()
    original = {'ok': True, 'op': 'look', 'sections': {'front': {'frames': {'images': [{
        'camera': 'front', 'frame_id': 'front-7', 'media_type': 'image/png',
        'base64': raw, 'path': '/recordings/' + 'x' * 200,
        'sha256': 'a' * 64, 'bytes': 1200, 'timestamp_unix_ns': 123}]}}}}
    monkeypatch.setattr(platform_mcp, '_image_block', lambda payload: None)
    calls = []

    def read(**kwargs):
        calls.append(copy.deepcopy(kwargs))
        return platform_mcp._with_frame_images(copy.deepcopy(original))

    spec = _spec_for('platform_read')
    monkeypatch.setitem(spec, 'fn', read)
    monkeypatch.setattr(agent_mcp, '_in_process_client', lambda actor='': object())
    monkeypatch.setenv('CEREBELLUM_MCP_RESULT_DETAIL', 'compact')
    monkeypatch.setenv('CEREBELLUM_MCP_RECEIPT_DIR', str(tmp_path))

    result = _http_tool(agent_mcp, 'platform_read', {})
    assert result['isError'] is False
    image = next(block for block in result['content'] if block['type'] == 'image')
    assert image['data'] == raw and image['mimeType'] == 'image/png'
    text = next(block['text'] for block in result['content'] if block['type'] == 'text')
    assert raw not in text
    assert '[binary field archived:' not in text
    payload = json.loads(text)
    frame = payload['sections']['front']['frames']['images'][0]
    assert frame['frame_id'] == 'front-7'
    assert 'base64' not in frame and 'path' not in frame
    receipt = payload['full_receipt']
    assert calls == [{}]

    # The receipt is the unmodified original and reading it never replays the tool.
    monkeypatch.setitem(spec, 'fn', lambda **_: (_ for _ in ()).throw(
        AssertionError('platform_read replayed while reading its receipt')))
    restored = _http_tool(agent_mcp, 'attachment',
                          {'ref': receipt, 'format': 'json'}, request_id=2)
    assert json.loads(restored['content'][0]['text']) == original
    assert len(calls) == 1


def test_http_compact_mcpless_motion_views_preserve_pixels(tmp_path, monkeypatch):
    """Regression for F1: _with_input_images must keep the carrier without mcp."""
    import agent_mcp
    raw = base64.b64encode(b'VIEW-PIXELS').decode()
    original = {'ok': True, 'op': 'motion_run', 'inputs': {'views': {'front': {
        'inline_base64': raw, 'media_type': 'image/png', 'frame_id': 'view-7',
        'sha256': 'a' * 64, 'bytes': 1200}}}}
    monkeypatch.setattr(platform_mcp, '_image_block', lambda payload: None)
    spec = _spec_for('motion_run')
    monkeypatch.setitem(
        spec, 'fn',
        lambda **_: platform_mcp._with_input_images(copy.deepcopy(original)))
    monkeypatch.setattr(agent_mcp, '_in_process_client', lambda actor='': object())
    monkeypatch.setenv('CEREBELLUM_MCP_RESULT_DETAIL', 'compact')
    monkeypatch.setenv('CEREBELLUM_MCP_RECEIPT_DIR', str(tmp_path))

    result = _http_tool(agent_mcp, 'motion_run', {})
    image = next(block for block in result['content'] if block['type'] == 'image')
    assert image['data'] == raw and image['mimeType'] == 'image/png'
    text = next(block['text'] for block in result['content'] if block['type'] == 'text')
    assert raw not in text and '[binary field archived:' not in text
    view = json.loads(text)['inputs']['views']['front']
    assert view['frame_id'] == 'view-7' and 'inline_base64' not in view


def test_http_compact_mcpless_rap_carrier_keeps_pixels_and_receipt(tmp_path, monkeypatch):
    """The neutral RAP carrier survives compact mode when the SDK is unavailable."""
    import agent_mcp
    raw = base64.b64encode(b'CARRIER-PIXELS').decode()
    carrier = {
        '_rap_inline_images': [{'base64': raw, 'mimeType': 'image/png',
                                'frame_id': 'carrier-7'}],
        '_rap_payload': {'ok': True, 'op': 'obs', 'frame': {'samples': [
            {'frame_id': 'carrier-7', 'encoding': 'png', 'image_block': True}]}},
    }
    monkeypatch.setattr(platform_mcp, '_image_block', lambda payload: None)
    calls = []

    def rap(**kwargs):
        calls.append(copy.deepcopy(kwargs))
        return copy.deepcopy(carrier)

    spec = _spec_for('rap')
    monkeypatch.setitem(spec, 'fn', rap)
    monkeypatch.setattr(agent_mcp, '_in_process_client', lambda actor='': object())
    monkeypatch.setenv('CEREBELLUM_MCP_RESULT_DETAIL', 'compact')
    monkeypatch.setenv('CEREBELLUM_MCP_RECEIPT_DIR', str(tmp_path))

    result = _http_tool(agent_mcp, 'rap', {'op': 'obs'})
    image = next(block for block in result['content'] if block['type'] == 'image')
    assert image['data'] == raw and image['mimeType'] == 'image/png'
    text = next(block['text'] for block in result['content'] if block['type'] == 'text')
    assert raw not in text and '[binary field archived:' not in text
    payload = json.loads(text)
    assert payload['frame']['samples'][0]['frame_id'] == 'carrier-7'
    receipt = payload['full_receipt']
    assert calls == [{'op': 'obs'}]

    monkeypatch.setitem(spec, 'fn', lambda **_: (_ for _ in ()).throw(
        AssertionError('rap replayed while reading its receipt')))
    restored = _http_tool(agent_mcp, 'attachment',
                          {'ref': receipt, 'format': 'json'}, request_id=2)
    assert json.loads(restored['content'][0]['text']) == carrier
    assert len(calls) == 1


def test_archive_placeholder_is_never_treated_as_image():
    import agent_mcp
    placeholder = ('[binary field archived: 5000 base64 characters; '
                   'see full_receipt]')
    result = agent_mcp._content({'ok': True, 'base64': placeholder,
                                 'content_type': 'image/png', 'frame_id': 'f1'})
    assert all(block['type'] != 'image' for block in result)
    assert placeholder in result[0]['text']
    assert platform_mcp._image_block(
        {'base64': placeholder, 'content_type': 'image/png'}) is None


def test_http_compact_misconfiguration_is_concise_and_consistent(monkeypatch):
    import agent_mcp
    monkeypatch.setenv('CEREBELLUM_MCP_RESULT_DETAIL', 'compact')
    monkeypatch.delenv('CEREBELLUM_MCP_RECEIPT_DIR', raising=False)
    requests = (
        ('initialize', {}),
        ('tools/list', {}),
        ('tools/call', {'name': 'look', 'arguments': {}}),
    )
    for index, (method, params) in enumerate(requests, start=1):
        response, status = agent_mcp.rpc({
            'jsonrpc': '2.0', 'id': index, 'method': method, 'params': params})
        assert status == 200
        assert 'result' not in response
        message = response['error']['message']
        assert 'CEREBELLUM_MCP_RECEIPT_DIR' in message
        assert 'compact' in message.lower()

    monkeypatch.setenv('CEREBELLUM_MCP_RESULT_DETAIL', 'compcat')
    response, status = agent_mcp.rpc({'jsonrpc': '2.0', 'id': 4,
                                      'method': 'initialize', 'params': {}})
    assert status == 200 and 'result' not in response
    assert 'full or compact' in response['error']['message']
