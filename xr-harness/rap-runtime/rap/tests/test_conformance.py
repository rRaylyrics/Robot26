"""Actual gRPC suite execution and negative tests of the report trust boundary."""
import asyncio
import base64
from copy import deepcopy
import json

import cv2
import numpy as np
import pytest

from rap.adapters.common.camera_group import CameraGroup, GROUP_PARAMETERS
from rap.adapters.common.declarations import native_contracts
from rap.client import Client
from rap.conformance.camera import run
from rap.conformance.core import import_report, load_suite, sha256, suite_pin, validate_report
from rap.model import dictionary
from rap.protocol import rap_pb2 as pb
from rap.runtime import Runtime
from rap.server import start_server
from rap.verification import assess
from rap.adapters.robodojo.tests.test_robodojo import FakeWorker, running

PNG = cv2.imencode('.png',np.zeros((3,4,3),dtype=np.uint8))[1].tobytes()


class Images(FakeWorker):
    def __init__(self, damage=None):
        super().__init__()
        self.damage = damage

    def call(self, method, **kwargs):
        result = super().call(method,**kwargs)
        if method == 'snapshot':
            result['images'] = {c:base64.b64encode(PNG).decode() for c in result['images']}
            if self.damage == 'decode':
                result['images']['camera.front'] = base64.b64encode(b'invalid PNG').decode()
        return result


def test_live_suite_passes_only_complete_cases_and_imports_exact_artifact(tmp_path):
    async def scenario():
        worker = Images()
        async with running(worker) as (runtime, client):
            report = await run(client,timeout=5)
            assert report['verdict'] == 'passed', report['cases']
            assert len(report['cases']) == 6
            assert {c['kind'] for c in report['cases']} == {'positive','negative'}
            assert worker.steps == 0  # Fixture only; suite excludes this general physical claim.
            path = tmp_path/'report.json'
            path.write_text(json.dumps(report))
            cap = runtime.io.capabilities['cam.rgb']
            evidence = import_report(path,runtime.io.capabilities,runtime.io.public_model.catalogue.contracts)
            assert evidence.artifact_digest == sha256(path.read_bytes())
            assert evidence.artifact == path.as_uri()
            description = await client.describe()
            exposed = next(c for c in description.capabilities if c.instance_id == 'cam' and c.capability == 'rgb')
            assert exposed.verification_status.status == 'current'
            pin = cap.binding_digest
            import_report(path,runtime.io.capabilities,runtime.io.public_model.catalogue.contracts)
            assert len(cap.evidence) == 1 and cap.binding_digest == pin
            cap.binding.revision = 'changed-driver'
            with pytest.raises(ValueError,match='conditions changed'):
                import_report(path,runtime.io.capabilities,runtime.io.public_model.catalogue.contracts)
    asyncio.run(scenario())


def test_corrupt_image_is_failed_not_skipped_and_cannot_create_current_evidence(tmp_path):
    async def scenario():
        async with running(Images('decode')) as (runtime,client):
            report = await run(client,timeout=5)
            assert report['verdict'] == 'failed'
            assert {c['id'] for c in report['cases'] if c['result']=='failed'} == {'group_and_leaf','continuous_cancel'}
            path = tmp_path/'failed.json'
            path.write_text(json.dumps(report))
            import_report(path,runtime.io.capabilities,runtime.io.public_model.catalogue.contracts)
            cap=runtime.io.capabilities['cam.rgb']
            assert assess(cap,runtime.io.public_model.catalogue.contracts[cap.contract.uri]).status=='failed'
    asyncio.run(scenario())


@pytest.mark.parametrize('change', ['missing','duplicate','skipped','negative_to_positive','wrong_suite','scope','long_validity','wrong_subject'])
def test_report_tampering_cannot_be_imported_as_a_pass(tmp_path,change):
    async def scenario():
        async with running(Images()) as (runtime,client):
            report=await run(client,timeout=5)
            assert report['verdict']=='passed'
            if change=='missing':report['cases'].pop()
            if change=='duplicate':report['cases'].append(deepcopy(report['cases'][0]))
            if change=='skipped':report['cases'][0]['result']='skipped'
            if change=='negative_to_positive':report['cases'][2]['kind']='positive'
            if change=='wrong_suite':report['suite']='untrusted-suite'
            if change=='scope':report['scope']='physical safety'
            if change=='long_validity':report['valid_until']='2099-01-01T00:00:00Z'
            if change=='wrong_subject':report['subject']['identity']['scope']='another-robot'
            path=tmp_path/'tampered.json';path.write_text(json.dumps(report))
            with pytest.raises(ValueError):
                import_report(path,runtime.io.capabilities,runtime.io.public_model.catalogue.contracts)
            assert not runtime.io.capabilities['cam.rgb'].evidence
    asyncio.run(scenario())


class NativeGroup(CameraGroup):
    def __init__(self):
        self.devices=[pb.Device(instance_id='robot',type='robot'),*[pb.Device(instance_id=c,type='camera',parent_id='robot') for c in ('a','b')]]
        self.capabilities=[pb.CapabilityInstance(instance_id=c,capability='rgb',definition=pb.CapabilityDefinition(
            profile='rap://example/rgb/v1',summary=c,access='read',kind='observation')) for c in ('a','b')]
        self.install_camera_group()
        self.contracts=native_contracts(self.capabilities,semantic_parameters=GROUP_PARAMETERS)

    def read_native(self,targets):
        import time
        stamp=time.time_ns()-10_000_000
        return [pb.Sample(target=t,data=PNG,encoding='png',clock_id='test:unix',timestamp_source='sensor',
                          timestamp_unix_ns=stamp+(1_000_000 if t.instance_id=='b' else 0)) for t in targets]

    def capability_status(self):return {c.instance_id+'.'+c.capability:('available','') for c in self.capabilities}
    def status(self):return self.capability_status()
    def close(self):pass


def test_same_runner_checks_distinct_bounded_skew_contract_without_requiring_equal_times():
    async def scenario():
        source=NativeGroup()
        runtime=Runtime(source.capabilities,source,source,devices=source.devices,read_only=True)
        server,port=await start_server(runtime)
        try:
            async with Client(f'127.0.0.1:{port}') as client:
                report=await run(client,timeout=5)
                assert report['verdict']=='passed',report['cases']
                assert report['subject']['contract']['uri']=='rap://draft/camera/rgb-collection/v2'
                assert report['cases'][0]['detail']['skew_ms']==1
        finally:
            await server.stop(0)
            await runtime.close()
    asyncio.run(scenario())


def test_saved_report_is_loaded_at_server_start_without_changing_binding(tmp_path):
    async def scenario():
        path=tmp_path/'report.json'
        for importing in (False,True):
            source=NativeGroup()
            runtime=Runtime(source.capabilities,source,source,devices=source.devices,read_only=True,
                            runtime_id='test-native-serial',verification_reports=[path] if importing else [])
            server,port=await start_server(runtime)
            try:
                async with Client(f'127.0.0.1:{port}') as client:
                    if not importing:
                        report=await run(client,timeout=5)
                        assert report['verdict']=='passed'
                        path.write_text(json.dumps(report))
                    else:
                        desc=await client.describe()
                        cap=next(c for c in desc.capabilities if c.instance_id=='cam')
                        assert cap.verification_status.status=='current'
                        assert cap.binding_digest==report['subject']['binding_digest']
                        assert len(cap.evidence)==1
                        assert cap.evidence[0].artifact_digest==sha256(path.read_bytes())
            finally:
                await server.stop(0)
                await runtime.close()
    asyncio.run(scenario())


def test_runner_code_must_match_its_bundled_manifest(tmp_path,monkeypatch):
    import rap.conformance.core as core
    from importlib.resources import files
    root=files('rap')
    for name in ('data/suites/camera-rgb-read-v1.json','conformance/core.py','conformance/camera.py'):
        path=tmp_path/name
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(root.joinpath(name).read_bytes())
    path=tmp_path/'conformance/camera.py'
    path.write_text(path.read_text()+'\n# unpinned modification\n')
    monkeypatch.setattr(core,'files',lambda _:tmp_path)
    with pytest.raises(ValueError,match='runner changed'):
        core.load_suite()
