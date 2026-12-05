import json
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from client import maintenance
from client.http_api import create_server
from finalize_queue import FinalizeQueue


def test_restart_requires_local_origin_and_idle_then_stops_http(monkeypatch):
    monkeypatch.setenv("CEREBELLUM_SUPERVISED_RESTART", "1")
    monkeypatch.setattr(maintenance, "_restart_blocker", lambda: "busy test")
    monkeypatch.setattr(maintenance, "_suspend_finalizers", lambda: True)
    with create_server("127.0.0.1", 0) as server:
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        base = f"http://127.0.0.1:{server.server_port}"

        def here(origin=base, body=b'{"confirm":true}'):
            return urlopen(Request(base + maintenance.RESTART_PATH, data=body,
                                   headers={"Origin": origin}), timeout=3)

        try:
            with pytest.raises(HTTPError) as rejected:
                here("http://outside.invalid")
            assert rejected.value.code == 403
            with pytest.raises(HTTPError) as rejected:
                here(body=b'{"confirm":false}')
            assert rejected.value.code == 400
            with pytest.raises(HTTPError) as rejected:
                here()
            assert rejected.value.code == 409
            assert json.load(rejected.value)["error"] == "busy test"

            monkeypatch.setattr(maintenance, "_restart_blocker", lambda: None)
            assert server.maintenance.enter()
            try:
                with pytest.raises(HTTPError) as rejected:
                    here()
                assert rejected.value.code == 409
            finally:
                server.maintenance.leave()

            with here() as response:
                assert response.status == 202
                assert json.load(response)["boot_id"] == maintenance.runtime._EXTENSION_BOOT_ID
            worker.join(3)
            assert not worker.is_alive()
        finally:
            if worker.is_alive():
                server.shutdown()
                worker.join(3)


def test_restart_suspension_prevents_new_queue_claims(tmp_path):
    queue = FinalizeQueue(str(tmp_path))
    queue.enqueue("test", str(tmp_path / "package"))
    assert queue.suspend_claims()
    assert queue.drain_once(worker=lambda *args: {"ok": True}) == 0
    assert queue.status()["pending"] == 1
    queue.resume_claims()
    assert queue.drain_once(worker=lambda *args: {"ok": True}) == 1
