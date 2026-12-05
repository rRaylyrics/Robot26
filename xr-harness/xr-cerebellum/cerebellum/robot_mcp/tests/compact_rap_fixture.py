"""Launch the real upstream RoboDojo adapter/runtime with a no-physics worker."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import selectors
import subprocess
import sys

SOURCE = '''
import asyncio
import base64, io
from PIL import Image
from test_robodojo import FakeWorker
from rap.adapters.robodojo.adapter import RoboDojoAdapter
from rap.runtime import Runtime
from rap.server import start_server
class Worker(FakeWorker):
    info = {**FakeWorker.info, 'rgb_streams': {
        name: {'url': 'http://example.invalid/' + name, 'transport': 'whep',
               'encoding': 'H264', 'media_type': 'video', 'instance_id': name, 'max_rate_hz': 25}
        for name in ('camera.front', 'camera.left_wrist', 'camera.right_wrist')}}
    options = {}
    def call(self, method, **params):
        if method == 'describe':
            return {'reset_options': {'type': 'object', 'properties': {
                'disable_step_limit': {'type': 'boolean'}}, 'additionalProperties': False},
                'recording': {'supported': True}}
        if method == 'reset':
            self.options = params.get('options', {})
        if method == 'stop_action_recording':
            return {'status': 'empty', 'files': []}
        result = super().call(method, **params)
        if method == 'snapshot':
            buffer=io.BytesIO(); Image.new('RGB',(640,480),'red').save(buffer,format='PNG')
            result['images']={c:base64.b64encode(buffer.getvalue()).decode() for c in result['images']}
        if method in ('env_snapshot', 'env_state', 'reset'):
            result['reset_options_received'] = self.options
        return result
async def run():
    adapter = RoboDojoAdapter(Worker())
    runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices, env=adapter)
    server, port = await start_server(runtime)
    print(f'port {port}', flush=True)
    try:
        await server.wait_for_termination()
    finally:
        await server.stop(0)
        await runtime.close()
asyncio.run(run())
'''


@contextmanager
def running():
    root = Path(os.environ['RAP_ROBODOJO_ROOT'])
    process = subprocess.Popen([sys.executable, '-u', '-c', SOURCE],
        env={**os.environ, 'PYTHONPATH': os.pathsep.join([str(root/'src'), str(root/'tests')])},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            if not selector.select(15):
                raise RuntimeError('RAP test runtime startup timed out')
            match = re.search(r'port (\d+)', process.stdout.readline())
        if match is None:
            raise RuntimeError('RAP test runtime failed to announce its port')
        yield f'127.0.0.1:{match[1]}'
    finally:
        process.terminate()
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
