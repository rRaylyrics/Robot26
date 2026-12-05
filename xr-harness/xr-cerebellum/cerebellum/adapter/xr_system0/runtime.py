"""Register additive System0 services on the adapter's existing gRPC server."""
import atexit
import copy
import importlib.util
import json
import os
from pathlib import Path

import grpc
from google.protobuf.empty_pb2 import Empty
from google.protobuf.struct_pb2 import Struct

from .inputs import InputHub, RosJoystickInput
from .media import MediaRuntime


def message(value):
    result = Struct()
    result.update(value)
    return result


class AdapterRuntime:
    def __init__(self, manifest, config=None):
        config = config or {}
        self.manifest = copy.deepcopy(manifest)
        self.teleop_diagnostics = bool(config.get("teleop_diagnostics",
            importlib.util.find_spec("teleop_diag") is not None))
        self.media = None
        self.media_error = None
        self.hub = InputHub()
        self.input_driver = None
        media_config = config.get("media")
        if media_config is not None:
            # Misconfigured/unavailable media is visible in Status while the
            # independent control and SafeStop RPCs remain available.
            try:
                self.media = MediaRuntime(self.manifest, media_config)
                self.media.start()
            except Exception as exc:
                self.media_error = f"{type(exc).__name__}: {exc}"
                self.manifest["media"] = {"protocol": "none", "stream_base": ""}
        elif os.environ.get("SYSTEM0_MEDIA_STREAM_BASE") is not None:
            self.manifest.setdefault("media", {})["stream_base"] = os.environ["SYSTEM0_MEDIA_STREAM_BASE"]
        inputs = config.get("inputs")
        self.manifest["inputs"] = {"available": bool(inputs), "schema_version": 2}
        if inputs:
            if inputs.get("driver") != "ros_joystick":
                self.hub.error = "unsupported adapter input driver"
                self.manifest["inputs"]["available"] = False
            else:
                self.input_driver = RosJoystickInput(self.hub, inputs)

    def describe(self, request, context):
        from bindings.adapter_contract import capability_manifest
        result = copy.deepcopy(self.manifest)
        result["capability_manifest"] = capability_manifest(result)
        return message(result)

    def status(self, request, context):
        from .diagnostics import teleop_snapshot
        diagnostics = teleop_snapshot() if self.teleop_diagnostics else {"available": False}
        return message({"teleop_diagnostics": diagnostics, "schema_version": 1,
                        "media": self.media.status() if self.media else
                            {"enabled": False, "ready": False, "error": self.media_error},
                        "inputs": {"available": bool(self.input_driver), "ready": self.hub.ready,
                                   "error": self.hub.error}})

    def stream_inputs(self, request, context):
        if not self.manifest["inputs"]["available"]:
            context.abort(grpc.StatusCode.UNIMPLEMENTED, "adapter has no operator inputs")
        for event in self.hub.stream(context):
            yield message(event)

    def close(self):
        self.hub.close()
        if self.input_driver:
            self.input_driver.close()
        if self.media:
            self.media.close()


def add_descriptor_service(server, manifest_path, config_path=None):
    manifest = json.loads(Path(os.environ.get("SYSTEM0_DESCRIPTOR_PATH") or manifest_path).read_text())
    config_path = os.environ.get("SYSTEM0_RUNTIME_CONFIG") or config_path
    config = json.loads(Path(config_path).read_text()) if config_path else {}
    runtime = AdapterRuntime(manifest, config)
    unary = lambda callback: grpc.unary_unary_rpc_method_handler(
        callback, request_deserializer=Empty.FromString, response_serializer=Struct.SerializeToString)
    server.add_generic_rpc_handlers((grpc.method_handlers_generic_handler(
        "cerebellum.system0.v1.Adapter", {
            "Describe": unary(runtime.describe), "Status": unary(runtime.status),
            "StreamInputs": grpc.unary_stream_rpc_method_handler(runtime.stream_inputs,
                request_deserializer=Empty.FromString, response_serializer=Struct.SerializeToString),
        }),))
    atexit.register(runtime.close)
    return runtime
