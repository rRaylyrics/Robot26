"""The simulated audio example uses the public streaming client."""
import asyncio
import runpy
from rap.tests import ROOT
from rap.tests.support.servers import serving
from rap.tests.support.mock.audio import MockAudio
from rap.tests.support.mock import MockAdapter
SUPPORT = ROOT / 'rap/tests/support'

def test_audio_example_uses_public_stream_client():
    async def scenario():
        audio = MockAudio()
        async with serving(MockAdapter(), [audio]) as (_, address):
            await runpy.run_path(str(SUPPORT / 'mock/tools/audio_demo.py'))['demo'](address)
            assert audio.accepted_bytes == 1920 and len(audio.completed) == 1
    asyncio.run(scenario())
