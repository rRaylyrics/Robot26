"""RoboDojo public-client examples and native snapshot probe."""
import asyncio
import base64
import runpy
from rap.tests import ROOT
from rap.tests.support.servers import serving
from rap.adapters.robodojo.adapter import RoboDojoAdapter
from rap.adapters.robodojo.tests.test_robodojo import FakeWorker
ADAPTERS = ROOT / 'rap/adapters'

def test_dual_arm_example_cancels_original_write_without_control_request():
    async def scenario():
        worker = FakeWorker()
        async with serving(RoboDojoAdapter(worker)) as (runtime, address):
            await runpy.run_path(str(ADAPTERS / 'robodojo/tools/dual_arm_demo.py'))['demo'](address)
            assert len(runtime.actions) == 1 and not runtime.io.history
            assert next(iter(runtime.actions.values())).status.status == 'cancelled'
            batches = [p['targets'] for name, p in worker.calls if name == 'prepare']
            assert len(batches) == 3
            assert all([t['instance_id'] for t in batch] == ['arm1', 'arm2'] for batch in batches)
            assert worker.steps == 6
    asyncio.run(scenario())


def test_probe_keeps_management_out_of_native_snapshot():
    class ProbeWorker(FakeWorker):
        def call(self, method, **params):
            if method == 'describe':
                return {'backend': 'robodojo', 'upstream_revision': 'fake'}
            value = super().call(method, **params)
            if method == 'snapshot':
                # Framing fixture only; this test does not claim image/depth fidelity.
                value['depth'] = {camera: base64.b64encode(b'fake-depth').decode() for camera in value['images']}
            return value
    async def scenario():
        worker = ProbeWorker()
        async with serving(RoboDojoAdapter(worker)) as (_, address):
            probe = runpy.run_path(str(ADAPTERS / 'robodojo/tools/probe.py'))['probe']
            assert (await probe(address, health=True))['ready']
            report = await probe(address)
            assert report['read_only'] and report['protocol'] == '3'
            assert not worker.steps
            assert not any(name in ('prepare', 'reset') for name, _ in worker.calls)
    asyncio.run(scenario())
