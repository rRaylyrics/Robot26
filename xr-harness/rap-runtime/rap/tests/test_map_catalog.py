"""The machine directory preserves source contracts and cannot execute requests."""
import asyncio
import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

from jsonschema import Draft202012Validator
import pytest

from rap.debug.server import HERE
from rap.tests.test_debug import workbench


def test_catalog_contains_only_robodojo_and_declares_valid_schemas():
    data = json.loads((HERE / 'data/map-catalog.json').read_text())
    assert set(data['machines']) == {'robodojo'}
    assert {v['machine'] for v in data['variants']} == set(data['machines'])
    assert len({v['id'] for v in data['variants']}) == len(data['variants'])
    for variant in data['variants']:
        assert len(variant['source']['revision']) == 40
        nodes = {d['instance_id']: d for d in variant['devices']}
        assert len(nodes) == len(variant['devices'])
        for node in nodes.values():
            seen = set()
            while node:
                assert node['instance_id'] not in seen
                seen.add(node['instance_id'])
                node = nodes[node['parent_id']] if node.get('parent_id') else None
        for cap in variant['capabilities']:
            assert cap['instance_id'] in nodes
            assert cap['definition']['profile']
            for name in ('input', 'output', 'read_options'):
                if name in cap['definition']:
                    Draft202012Validator.check_schema(cap['definition'][name])
    dojo = next(v for v in data['variants'] if v['id'] == 'robodojo-v3')
    motion = next(c for c in dojo['capabilities']
                  if c['instance_id'] in ('left', 'arm1') and c['capability'] == 'move_joints')
    assert motion['definition']['input']['properties']['joint_positions']['minItems'] == 6
    for variant in data['variants']:
        for cap in variant['capabilities']:
            assert 'arm_role' not in (cap['definition'].get('semantics') or {}), (
                variant['id'] + ': application role must not be projected into the map')
    assert 'status' not in dojo


def test_catalog_http_is_not_a_callable_device(tmp_path):
    async def scenario():
        async with workbench(tmp_path) as (app, backend, _, base, _, post, _, _):
            before = set(app.devices)
            def load():
                with urlopen(base + '/api/map') as response:
                    return json.load(response)
            assert (await asyncio.to_thread(load))['schema_version'] == 1
            assert set(app.devices) == before
            for path, payload in [('discover', {'device': '__map__'}), ('call', {
                'device': '__map__', 'method': 'rap.v3.RAP/Write', 'call_id': 'catalog',
                'args': [], 'timeout': 5})]:
                with pytest.raises(HTTPError) as error:
                    await asyncio.to_thread(post, path, payload)
                assert error.value.code == 400
            assert not backend.executions and not app.active
    asyncio.run(scenario())
