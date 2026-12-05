"""Declared resources and failed HTTP requests retain their protocol contract."""
import json
import sys
import threading
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import control_mcp
from client.http_api import create_server
import server


def test_declared_observation_and_timeline_resources_are_dispatched():
    pairs = [("xr-harness://robots/default/observation", "/api/v1/robots/default/observe"),
             ("xr-harness://runs/run-qa/timeline", "/api/v1/runs/run-qa/events")]
    for uri, path in pairs:
        with mock.patch.object(control_mcp, "call_path", return_value={"qa": uri}) as call:
            result = control_mcp.rpc({"method": "resources/read", "id": "qa-id", "params": {"uri": uri}})
        assert result["id"] == "qa-id"
        assert json.loads(result["result"]["contents"][0]["text"]) == {"qa": uri}
        assert call.call_args.args[:3] == (path, "GET", {})


def test_bad_resource_requests_return_correlated_http_errors():
    httpd = create_server("127.0.0.1", 0)
    thread=threading.Thread(target=httpd.serve_forever,daemon=True)
    thread.start()
    try:
        for uri in (None,"xr-harness://unknown","xr-harness://robots/default/no-such-view"):
            data=json.dumps({"jsonrpc":"2.0","id":"qa-error-id","method":"resources/read","params":{"uri":uri}}).encode()
            req=urllib.request.Request(f"http://127.0.0.1:{httpd.server_port}/mcp",data=data,headers={"Content-Type":"application/json"})
            with urllib.request.urlopen(req,timeout=3) as response: body=json.load(response)
            assert body["id"]=="qa-error-id"
            assert body["error"]["message"]
    finally:
        httpd.shutdown(); httpd.server_close(); thread.join(timeout=3)
