import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from data_sources.registered_targets import (  # noqa: E402
    RegisteredTargetError,
    public_pin,
    public_target,
    resolve_registered_target,
)
from data_sources.system0_registry import Registry  # noqa: E402


CONNECTION = {"id": "native-1", "motion_addr": "host:50051"}


def native_descriptor(key="native-1"):
    """A native RAP tree with unknown service/control nodes, no Home/cameras."""
    return {
        "schema_version": 1,
        "id": key,
        "kind": "input",
        "rpc_service": "rap.v3.RAP",
        "runtime_id": "runtime-opaque-7",
        "label": "Native target",
        "interfaces": [],
        "capabilities": {},
        "rap_capabilities": [
            {
                "instance_id": "robot",
                "capability": "read_state",
                "definition": {
                    "kind": "service",
                    "profile": "rap://vendor/unknown/v9",
                    "input": {},
                    "output": {},
                    "unknown": {"nested": [1, 2]},
                },
            },
            {
                "instance_id": "tree",
                "capability": "control",
                "definition": {
                    "kind": "control",
                    "tree": {"root": {"children": []}},
                },
            },
        ],
        "native_view": {
            "devices": [{
                "id": "tree",
                "service": "vendor.UnknownService",
                "tree": {"root": {"children": []}},
            }],
            "capabilities": [{"definition": {"kind": "unknown-service"}}],
        },
        "media": {"protocol": "none"},
        "cameras": [],
    }


class FakeRegistry:
    def __init__(self, connections=None):
        self.connections = connections or {}
        self.probe_calls = 0
        self.fetch_calls = 0
        self.provider_owned = False

    def probe(self, connection, fetch):
        self.probe_calls += 1
        self.fetch_calls += 1
        return {
            "id": connection["id"],
            "descriptor": fetch(connection),
            "connection": {"motion_addr": connection["motion_addr"]},
        }

    def is_provider_owned(self, key):
        return bool(self.provider_owned)

    def provider_selection_marker(self, key):
        if not self.provider_owned:
            return None
        return {"fingerprint": "sha256:provider"}


class ResolverTests(unittest.TestCase):
    def test_bad_ids_are_400_without_probe(self):
        for bad in (None, 7, "", "   "):
            with self.subTest(bad=bad):
                registry = FakeRegistry({"native-1": dict(CONNECTION)})
                with self.assertRaises(RegisteredTargetError) as caught:
                    resolve_registered_target(
                        registry, bad,
                        fetch_descriptor=lambda connection: self.fail("must not fetch"))
                self.assertEqual(caught.exception.status, 400)
                self.assertEqual(caught.exception.code, "invalid_machine_id")
                self.assertEqual(registry.probe_calls, 0)

    def test_unknown_id_is_404_without_probe(self):
        registry = FakeRegistry({"other": {"id": "other", "motion_addr": "h:1"}})
        with self.assertRaises(RegisteredTargetError) as caught:
            resolve_registered_target(
                registry, "native-1",
                fetch_descriptor=lambda connection: self.fail("must not fetch"))
        self.assertEqual(caught.exception.status, 404)
        self.assertEqual(caught.exception.code, "unknown_machine_id")
        self.assertEqual(registry.probe_calls, 0)

    def test_describe_failure_is_503(self):
        def fail(connection):
            raise RuntimeError("adapter offline")

        registry = FakeRegistry({"native-1": dict(CONNECTION)})
        with self.assertRaises(RegisteredTargetError) as caught:
            resolve_registered_target(registry, "native-1", fetch_descriptor=fail)
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(caught.exception.code, "source_unavailable")
        self.assertEqual(registry.probe_calls, 1)

    def test_missing_runtime_id_is_503(self):
        descriptor = native_descriptor()
        descriptor.pop("runtime_id")
        registry = FakeRegistry({"native-1": dict(CONNECTION)})
        with self.assertRaises(RegisteredTargetError) as caught:
            resolve_registered_target(
                registry, "native-1", fetch_descriptor=lambda connection: descriptor)
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(caught.exception.code, "source_unavailable")

    def test_no_home_unknown_service_and_full_tree_resolve(self):
        registry = Registry()
        registry.connections = {"native-1": dict(CONNECTION)}
        target = resolve_registered_target(
            registry, "native-1", fetch_descriptor=lambda connection: native_descriptor())
        self.assertEqual(target.runtime_id, "runtime-opaque-7")
        self.assertEqual(
            target.profile["descriptor"]["rap_capabilities"][0]["definition"]["profile"],
            "rap://vendor/unknown/v9")
        self.assertEqual(
            target.profile["descriptor"]["native_view"]["devices"][0]["service"],
            "vendor.UnknownService")
        self.assertEqual(
            target.profile["descriptor"]["native_view"]["devices"][0]["tree"]["root"]["children"],
            ())
        self.assertFalse(public_target(target)["home_declared"])
        self.assertEqual(public_target(target)["capabilities_count"], 2)

    def test_registry_is_not_mutated_and_target_nested_data_is_frozen(self):
        original = {
            "id": "native-1",
            "motion_addr": "host:50051",
            "label": "Original label",
        }
        registry = Registry()
        registry.connections = {"native-1": original}
        target = resolve_registered_target(
            registry, "native-1", fetch_descriptor=lambda connection: native_descriptor())
        self.assertEqual(registry.connections["native-1"], original)
        self.assertIs(registry.connections["native-1"], original)

        with self.assertRaises(TypeError):
            target.connection["motion_addr"] = "other:1"
        with self.assertRaises(TypeError):
            target.profile["descriptor"]["native_view"]["devices"][0]["tree"]["root"]["x"] = 1
        with self.assertRaises(TypeError):
            target.profile["descriptor"]["rap_capabilities"][0]["definition"]["unknown"]["nested"][0] = 9

    def test_public_projections_are_fresh_and_redacted(self):
        connection = {
            "id": "native-1",
            "motion_addr": "grpc://user:pass@host:50051/control?token=secret",
            "media_stream_base": "rtsp://user:secret@cam:8554/live?token=abc",
        }
        registry = FakeRegistry({"native-1": connection})
        target = resolve_registered_target(
            registry, "native-1", fetch_descriptor=lambda c: native_descriptor())
        public = public_target(target)
        pin = public_pin(target)

        self.assertEqual(public["rap_addr"], "grpc://host:50051/control")
        self.assertNotIn("secret", json.dumps(public))
        self.assertNotIn("token", json.dumps(public))
        self.assertNotIn("media_stream_base", public)
        self.assertTrue(public["media_declared"])
        self.assertNotIn("secret", json.dumps(pin))
        self.assertIsNone(pin["source_epoch"])
        self.assertNotIn("provider_fingerprint", pin)
        self.assertEqual(set(public), {
            "machine_id", "runtime_id", "rap_addr", "kind",
            "media_declared", "capabilities_count", "home_declared",
        })

        first = public_target(target)
        second = public_target(target)
        self.assertIsNot(first, second)
        first["machine_id"] = "changed"
        self.assertEqual(second["machine_id"], "native-1")
        self.assertEqual(public_target(target)["machine_id"], "native-1")

    def test_provider_fingerprint_only_when_real_marker_exists(self):
        registry = FakeRegistry({"native-1": dict(CONNECTION)})
        registry.provider_owned = True
        target = resolve_registered_target(
            registry, "native-1", fetch_descriptor=lambda c: native_descriptor())
        self.assertEqual(public_pin(target)["provider_fingerprint"], "sha256:provider")

    def test_per_camera_stream_is_media_without_a_shared_base_url(self):
        for field in ("whep_url", "mjpeg_url"):
            with self.subTest(field=field):
                descriptor = native_descriptor()
                descriptor["cameras"] = [{
                    "id": "camera_front", field: "http://cam/live?token=private"}]
                registry = FakeRegistry({"native-1": dict(CONNECTION)})
                target = resolve_registered_target(
                    registry, "native-1", fetch_descriptor=lambda c: descriptor)
                public = public_target(target)
                self.assertTrue(public["media_declared"])
                self.assertNotIn("private", json.dumps(public))
                self.assertNotIn("media", target.endpoints)

    def test_plain_rgb_camera_does_not_claim_a_media_stream(self):
        descriptor = native_descriptor()
        descriptor["cameras"] = [{"id": "camera_front", "encoding": "jpeg"}]
        registry = FakeRegistry({"native-1": dict(CONNECTION)})
        target = resolve_registered_target(
            registry, "native-1", fetch_descriptor=lambda c: descriptor)
        self.assertFalse(public_target(target)["media_declared"])

    def test_one_resolve_calls_one_describe(self):
        registry = Registry()
        registry.connections = {"native-1": dict(CONNECTION)}
        calls = []

        def fetch(connection):
            calls.append(connection)
            return native_descriptor()

        resolve_registered_target(registry, "native-1", fetch_descriptor=fetch)
        self.assertEqual(len(calls), 1)

    def test_import_does_not_pull_server_or_client_runtime(self):
        platform_dir = Path(__file__).resolve().parents[1]
        code = (
            "import sys\n"
            f"sys.path.insert(0, {str(platform_dir)!r})\n"
            "import data_sources.registered_targets\n"
            "assert 'server' not in sys.modules\n"
            "assert 'client.runtime' not in sys.modules\n"
            "print('ok')\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            [path for path in sys.path if path]
            + [str(platform_dir), str(platform_dir.parent)])
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=platform_dir, env=env,
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ok")


if __name__ == "__main__":
    unittest.main()
