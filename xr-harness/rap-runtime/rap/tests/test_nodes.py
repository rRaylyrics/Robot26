"""HTTP device URLs use the same RAP runtime, validation and idempotency as gRPC."""
import asyncio
import json
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager

import pytest

from rap.tests.support.mock import MockAdapter
from rap.nodes import NodeIndex, serve_nodes
from rap.protocol import rap_pb2 as pb
from rap.runtime import Runtime
from rap.server import start_server
from rap.verification import timestamp


@contextmanager
def serving():
    ready = threading.Event()
    resources = {}
    async def run():
        adapter = MockAdapter()
        adapter.devices.append(pb.Device(instance_id='axis1.joint1', type='joint', parent_id='axis1'))
        runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices, env=adapter.env)
        server, port = await start_server(runtime)
        done = asyncio.Event()
        resources.update(adapter=adapter, runtime=runtime, loop=asyncio.get_running_loop(), done=done, port=port)
        ready.set()
        await done.wait()
        await server.stop(0)
        await runtime.close()
    thread = threading.Thread(target=lambda: asyncio.run(run()), daemon=True)
    thread.start()
    assert ready.wait(5)
    http = serve_nodes(f"127.0.0.1:{resources['port']}", '127.0.0.1:0')
    base = f'http://127.0.0.1:{http.server_port}'
    def request(path, body=None, origin=None):
        headers = {'Content-Type': 'application/json'}
        if origin: headers['Origin'] = origin
        req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as response:
            return response.code, json.load(response)
    try:
        yield request, resources['adapter']
    finally:
        http.shutdown(); http.server_close(); http.channel.close()
        resources['loop'].call_soon_threadsafe(resources['done'].set)
        thread.join(5)
        assert not thread.is_alive()


def test_all_nodes_have_urls_and_structure_never_invents_capabilities():
    with serving() as (request, adapter):
        status, tree = request('/rap')
        assert status == 200 and tree['protocol_version'] == '3'
        by_id = {n['instance_id']: n for n in tree['nodes']}
        assert set(by_id) == {d.instance_id for d in adapter.devices} | {'environment'}
        for item in tree['nodes']:
            code, fresh = request(item['url'])
            assert code == 200
            assert len(fresh['capabilities']) == len(item['capabilities'])
            for new_cap, old_cap in zip(fresh['capabilities'], item['capabilities']):
                new_status, old_status = new_cap['verification_status'], old_cap['verification_status']
                assert timestamp(new_status['evaluated_at']) >= timestamp(old_status['evaluated_at'])
                new_status['evaluated_at'] = old_status['evaluated_at']
            assert fresh == item
            assert all(c['instance_id'] == item['instance_id'] for c in item['capabilities'])
        joint = by_id['axis1.joint1']
        assert joint['structural_only'] and not joint['capabilities']
        assert joint['parent_url'] == by_id['axis1']['url']
        assert request(joint['url'] + '?capability=state')[0] == 404
        assert request(joint['url'], {'capability': 'set_position', 'values': {'position': 1},
            'request_id': 'bad', 'confirm_write': True})[0] == 404
        assert adapter.executions == 0


def test_node_read_control_validation_and_deduplication():
    with serving() as (request, adapter):
        nodes = {n['instance_id']: n for n in request('/rap')[1]['nodes']}
        path = nodes['axis1']['url']
        schema = request(path + '?capability=set_position')[1]
        assert schema['method'] == 'POST' and adapter.executions == 0
        args = {'capability': 'set_position', 'values': {'position': .3, 'duration_s': .01},
                'request_id': 'node-action', 'confirm_write': True}
        code, result = request(path, args)
        assert code == 200 and result['operation']['status'] == 'succeeded'
        assert result['operation']['targets'] == [{'instance_id': 'axis1', 'capability': 'set_position'}]
        assert request(path, args) == (code, result)
        assert adapter.executions == 1
        state = request(path + '?capability=state')[1]['samples']
        assert len(state) == 1 and state[0]['values']['position'] == .3
        assert request(path, {**args, 'values': {'position': .4, 'duration_s': .01}})[0] == 409
        assert request(path, {**args, 'request_id': 'bad-range', 'values': {'position': 100}})[0] == 400
        assert request(path, {**args, 'confirm_write': False})[0] == 400
        assert request(path, {**args, 'targets': []})[0] == 400
        assert request(path, args, origin='http://other.invalid')[0] == 403
        assert request(path, {**args, 'values': {'position': float('nan')}})[0] == 400
        assert request(path + '?capability=state&capability=rgb')[0] == 400
        assert request('/rap/missing')[0] == 404
        assert adapter.executions == 1
        camera = nodes['camera']['url']
        image = request(camera + '?capability=rgb')[1]['samples'][0]
        assert image['encoding'] == 'png' and image['data']


def test_tree_paths_use_explicit_parents_and_escape_identifiers():
    desc = pb.Description(protocol_version='2', devices=[
        pb.Device(instance_id='child/a', type='joint', parent_id='parent'),
        pb.Device(instance_id='parent', type='robot')])
    index = NodeIndex(desc)
    assert index.paths['child/a'] == '/rap/parent/child%2Fa'
    assert index.get('/rap/parent/child%2Fa')['parent_id'] == 'parent'
    with pytest.raises(KeyError): index.get('/rap/parent/child/a')
