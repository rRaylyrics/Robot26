"""Archive parents and no-overwrite checks with one live loopback Mock service."""

from rap.tests import ROOT
import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from rap.tests.support.mock import MockAdapter
from rap.model import dictionary, struct
from rap.contract_tool import main as contracts_main
from rap.io import CapabilityIO
from rap.protocol import rap_pb2 as pb
from rap.runtime import Runtime
from rap.server import start_server



def load(name):
    _spec = importlib.util.spec_from_file_location("rap_onboarding_" + name, ROOT / "tools" / (name + ".py"))
    _module = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_module)
    return _module


snapshot = load("describe_snapshot")
preflight = load("preflight_readonly")


async def capture(archive, expected_adapter=None):
    adapter = MockAdapter()
    if expected_adapter is not None:
        # Update an explicit IN-MEMORY DEVICE PROTO so this is the real positive
        # implementation path, not an invented Desktop field or a changed adapter.
        adapter.devices.append(pb.Device(
            instance_id="environment", type="environment",
            semantics=struct({"backend": expected_adapter})))
    runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices,
                      runtime_id="onboarding-loopback-only", read_only=True)
    server, port = await start_server(runtime, "127.0.0.1:0")
    try:
        args = SimpleNamespace(address=f"127.0.0.1:{port}", expected_runtime_id=runtime.runtime_id,
            expected_protocol_version="3", expected_adapter=expected_adapter, output=archive, timeout=10)
        await snapshot.capture(args)
        with pytest.raises(ValueError, match="already exists"):
            await snapshot.capture(args)
        return json.loads((archive / "manifest.json").read_text())
    finally:
        await server.stop(0)
        await runtime.close()


def test_archive_uses_explicit_declared_backend_when_present(tmp_path):
    archive = tmp_path / "not-yet-created" / "nested" / "archive"
    manifest = asyncio.run(capture(archive, expected_adapter="desktop"))
    data = (archive / "describe.json").read_bytes()
    assert manifest["runtime_id"] == "onboarding-loopback-only"
    assert manifest["files"]["describe.json"]["bytes"] == len(data)
    assert len(manifest["files"]["describe.json"]["sha256"]) == 64


def test_archive_describe_feeds_contracts_and_preflight_green(tmp_path):
    archive = tmp_path / "archive"
    asyncio.run(capture(archive))
    assert contracts_main(["check", "--description", str(archive / "describe.json")]) == 0
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"runtime_id": "onboarding-loopback-only",
        "protocol_version": "3", "expect_all_read_only": True, "expect_healthy": True,
        "expect_capabilities": {"axis1.state": {}}}))
    result = tmp_path / "preflight.json"
    assert preflight.main(["--config", str(config), "--describe", str(archive / "describe.json"),
                           "--output", str(result)]) == 0
    assert json.loads(result.read_text())["verdict"] == "PASS"


async def capture_no_backend(archive, expected_adapter):
    adapter = MockAdapter()
    runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices,
                      runtime_id="desktop-style-without-backend", read_only=True)
    # Mock Description.env is management-owned; devices don't invent a backend
    # marker. expected_adapter must fail when one isn't actually declared.
    server, port = await start_server(runtime, "127.0.0.1:0")
    try:
        args = SimpleNamespace(address=f"127.0.0.1:{port}", expected_runtime_id=runtime.runtime_id,
            expected_protocol_version="3", expected_adapter=expected_adapter, output=archive, timeout=10)
        if expected_adapter is None:
            await snapshot.capture(args)
            return json.loads((archive / "manifest.json").read_text())
        with pytest.raises(ValueError, match=r"expected backend 'desktop'.*\[\]"):
            await snapshot.capture(args)
        assert not archive.exists()
    finally:
        await server.stop(0)
        await runtime.close()


def test_no_backend_description_succeeds_without_optional_adapter_flag(tmp_path):
    manifest = asyncio.run(capture_no_backend(tmp_path / "archive", None))
    assert manifest["runtime_id"] == "desktop-style-without-backend"


def test_optional_adapter_flag_rejects_missing_backend_instead_of_guessing(tmp_path):
    asyncio.run(capture_no_backend(tmp_path / "must-not-exist", "desktop"))
