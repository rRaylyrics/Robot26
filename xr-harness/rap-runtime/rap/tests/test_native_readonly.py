"""The shared native verifier takes a factory; only offline Mock data is used."""
import asyncio
import hashlib
import json
from pathlib import Path

import pytest

from rap.adapters.common.tools.native_readonly import verify
from rap.tests.support.mock import MockAdapter


def test_backend_factory_is_read_only_and_does_not_stop_actuators(tmp_path):
    class Reader(MockAdapter):
        stopped = False

        def stop(self, reason):
            self.stopped = True
            raise AssertionError('read-only verifier must not stop an actuator')

    adapter = Reader()
    output = tmp_path / 'read.json'
    asyncio.run(verify(lambda: adapter, output, backend='offline-only',
                       probe_path=__file__, warmup_s=0))
    report = json.loads(output.read_text())
    assert report['read_only'] and report['failed_reads'] == 0
    assert report['successful_reads'] > 0 and not adapter.stopped
    assert report['probe_sha256'] == hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def test_unreadable_declared_source_fails_and_preserves_report(tmp_path):
    class Unavailable(MockAdapter):
        def read(self, targets):
            raise RuntimeError('explicit unavailable source')

    output = tmp_path / 'failed.json'
    with pytest.raises(AssertionError, match='no native source was readable'):
        asyncio.run(verify(Unavailable, output, backend='offline-failure',
                           probe_path=__file__, warmup_s=0))
    report = json.loads(output.read_text())
    assert report['failed_reads'] > 0 and report['successful_reads'] == 0
    assert all('explicit unavailable source' in row['error'] for row in report['reads'])
