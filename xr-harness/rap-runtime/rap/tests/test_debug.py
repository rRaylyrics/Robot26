"""Real HTTP → gRPC tests; only synthetic hardware is driven."""
import asyncio
import base64
from contextlib import asynccontextmanager
import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from rap.tests.support.mock.audio import MockAudio, PCM
from rap.tests.support.mock import MockAdapter
from rap.debug.catalog import METHODS
from rap.debug.server import App, serve_in_thread
from rap.runtime import Runtime
from rap.server import start_server


@asynccontextmanager
async def workbench(tmp_path):
    backend, audio = MockAdapter(), MockAudio()
    runtime = Runtime(backend.capabilities, backend, backend, devices=backend.devices,
                      env=backend, io_providers=[audio])
    grpc_server, port = await start_server(runtime)
    app = App(tmp_path, f'127.0.0.1:{port}')
    server, thread = serve_in_thread(app)
    base = f'http://127.0.0.1:{server.server_port}'
    device = next(iter(app.devices))

    def post(path, data, *, stream=False, token=None, origin=None):
        headers = {'Content-Type': 'application/json', 'X-Debug-Token': app.token if token is None else token}
        if origin:
            headers['Origin'] = origin
        response = urlopen(Request(base + '/api/' + path, json.dumps(data).encode(), headers), timeout=10)
        if stream:
            return response
        with response:
            return json.load(response)

    def invoke(method, args, call_id='test', **options):
        with post('call', dict(device=device, method='rap.v3.RAP/' + method, args=args,
                              call_id=call_id, timeout=5, **options), stream=True) as response:
            return [json.loads(line) for line in response]

    try:
        description = await asyncio.to_thread(post, 'discover', {'device': device})
        assert description['connected']
        yield app, backend, audio, base, device, post, invoke, description
    finally:
        await asyncio.to_thread(server.shutdown)
        server.server_close()
        app.close()
        thread.join(2)
        await grpc_server.stop(0)
        await runtime.close()


def batch(request_id='web-write', duration=.02, sequence=1):
    return dict(request_id=request_id, sequence=sequence, targets=[
        dict(instance_id=axis, capability='set_position', values={'position': .2, 'duration_s': duration})
        for axis in ('axis1', 'axis2')])


def test_discover_read_write_management_and_binary(tmp_path):
    async def scenario():
        async with workbench(tmp_path) as (app, backend, audio, base, device, post, invoke, description):
            assert set(METHODS) == {'rap.v3.RAP/' + name for name in ('Describe', 'Write', 'Read')}
            assert description['describe']['protocol_version'] == '3'
            assert {m['name'] for m in description['methods']} == {'Describe', 'Write', 'Read'}
            node_url = '/api/nodes/' + device + '/rap/robot/axis1'
            def get(path):
                with urlopen(base + path) as response:
                    return response.read()
            assert json.loads(await asyncio.to_thread(get, node_url))['instance_id'] == 'axis1'
            for path in ('/', '/app.js', '/schema-form.js', '/style.css'):
                assert await asyncio.to_thread(get, path)
            events = await asyncio.to_thread(invoke, 'Describe', {})
            assert events[1]['message']['protocol_version'] == '3'
            events = await asyncio.to_thread(invoke, 'Write', [batch(sequence=i) for i in range(1, 4)], limit=1)
            messages = [e['message'] for e in events if e['kind'] == 'message']
            assert messages[0]['type'] == 'accepted'
            assert messages[-1]['operation']['status'] == 'succeeded'
            assert messages[-1]['operation']['executed_sequence'] == '3'
            assert backend.executions == 3  # preview retention must not cancel execution
            assert events[-1]['receipt']['truncated']
            assert len(events[-1]['receipt']['response']['messages']) == 1
            events = await asyncio.to_thread(invoke, 'Read', {'targets': [dict(instance_id='camera', capability='rgb')]})
            assert events[-1]['receipt']['previews'][0]['src'].startswith('data:image/png;base64,')
            payload = base64.b64encode(b'\x01\x00' * 320).decode()
            events = await asyncio.to_thread(invoke, 'Write', [dict(request_id='audio', sequence=1, targets=[
                dict(instance_id='speaker', capability='audio', data=payload, encoding=PCM)])])
            assert events[-1]['receipt']['response']['messages'][-1]['operation']['status'] == 'succeeded'
            assert audio.accepted_bytes == 640
            events = await asyncio.to_thread(invoke, 'Read', {'targets': [dict(instance_id='microphone', capability='audio')]})
            assert len(base64.b64decode(events[1]['message']['samples'][0]['data'])) == 640
            events = await asyncio.to_thread(invoke, 'Write', [dict(request_id='reset', sequence=1, targets=[
                dict(instance_id='environment', capability='reset', values={})])])
            assert events[-1]['receipt']['response']['messages'][-1]['operation']['status'] == 'succeeded'
    asyncio.run(scenario())


def test_live_feedback_cancel_original_write_and_watch_cleanup(tmp_path):
    async def scenario():
        async with workbench(tmp_path) as (app, backend, audio, base, device, post, invoke, description):
            def flow():
                with post('call', dict(device=device, method='rap.v3.RAP/Write', args=[batch('cancel-me', 5)],
                                       call_id='live', timeout=10), stream=True) as response:
                    assert json.loads(response.readline())['kind'] == 'started'
                    assert json.loads(response.readline())['message']['type'] == 'accepted'
                    # This arrives before the long operation ends, not buffered until completion.
                    assert post('cancel', {'call_id': 'live'})['cancelled']
                    events = [json.loads(line) for line in response]
                    assert events[-1]['receipt']['grpc_status'] == 'CANCELLED'
                events = invoke('Read', {'operation': {'request_id': 'cancel-me'}, 'mode': 'CONTINUOUS'})
                operation = events[-1]['receipt']['response']['messages'][-1]['operation']
                assert operation['status'] == 'cancelled'
                assert not app.active
            await asyncio.to_thread(flow)
            assert backend.positions == {'axis1': 0, 'axis2': 0}
    asyncio.run(scenario())


def test_continuous_read_keeps_streaming_past_retention_limit(tmp_path):
    async def scenario():
        async with workbench(tmp_path) as (app, backend, audio, base, device, post, invoke, description):
            def flow():
                with post('call', dict(device=device, method='rap.v3.RAP/Read', args={
                        'targets': [{'instance_id': 'axis1', 'capability': 'state'}],
                        'mode': 'CONTINUOUS', 'rate_hz': 20}, call_id='read', limit=1), stream=True) as response:
                    assert json.loads(response.readline())['kind'] == 'started'
                    for i in range(1, 4):
                        assert json.loads(response.readline())['message']['sequence'] == str(i)
                    assert post('cancel', {'call_id': 'read'})['cancelled']
                    receipt = [json.loads(line) for line in response][-1]['receipt']
                    assert receipt['truncated'] and receipt['grpc_status'] == 'CANCELLED'
            await asyncio.to_thread(flow)
    asyncio.run(scenario())


def test_http_rejects_invalid_fields_and_cross_origin_writes(tmp_path):
    async def scenario():
        async with workbench(tmp_path) as (app, backend, audio, base, device, post, invoke, description):
            for options in ({'token': 'wrong'}, {'origin': 'https://elsewhere.invalid'}):
                with pytest.raises(HTTPError) as error:
                    await asyncio.to_thread(post, 'cancel', {'call_id': 'x'}, **options)
                assert error.value.code == 403
            with pytest.raises(HTTPError) as error:
                await asyncio.to_thread(invoke, 'Write', [{**batch(), 'legacy': True}])
            assert error.value.code == 400 and backend.executions == 0
            with pytest.raises(HTTPError) as error:
                await asyncio.to_thread(invoke, 'ExecuteAction', [])
            assert error.value.code == 400
    asyncio.run(scenario())


def test_platform_console_looks_up_registered_v3_device_and_rejects_busy_write(tmp_path, monkeypatch):
    app = App(tmp_path, None, platform_url='http://127.0.0.1:5006')
    rows = [{'id': 'registered', 'address': '127.0.0.1:50055',
             'label': 'Test RAP', 'protocol_version': '3'}]
    monkeypatch.setattr(app, '_platform_read', lambda path: (
        {'machines': rows} if path == 'system0/machines' else {'busy': True}))
    try:
        device = app.platform_device('registered')
        assert device['label'] == 'Test RAP'
        app.devices[device['id']].connected = True
        with pytest.raises(ValueError, match='没有找到'):
            app.platform_device('missing')
        with pytest.raises(ValueError, match='正在占用'):
            app.invoke({'device': device['id'], 'method': 'rap.v3.RAP/Write', 'args': []})
    finally:
        app.close()
