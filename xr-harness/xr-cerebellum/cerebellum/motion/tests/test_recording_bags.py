"""RecordManager 厂商 bag 管理面单测（mock 后端端到端）。

护航三块新行为：
1. bag_process_mode 语义——upload 队列(mode 0)的 bag 进厂商管理队列可见，
   local-only(mode 1)不可见（真实 recorder 的实测契约，探针验证过）;
2. upload/list/check/delete 四个新管理操作的入参校验与结果形状；
3. RecordStatus 透出 record_backend/bag_process_mode——run-647c749ea087 式
   「内存假后端返回完美 ok、实际零产出」必须一眼可辨。
"""
import sys
import time
import unittest
from pathlib import Path

MOTION_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MOTION_ROOT))

from controller import InvalidArgument, SafetyConfig  # noqa: E402
from record_backend import (  # noqa: E402
    DISABLE_UPLOAD_ON_RECORD,
    ENABLE_UPLOAD_ON_RECORD,
    UPLOAD_BAG,
    MockRecordBackend,
    NativeRecordBackend,
)
from recording import RecordManager  # noqa: E402


class _ControllerStub:
    """RecordManager 对 controller 的唯一依赖是 log_event。"""

    def __init__(self):
        self.events = []

    def log_event(self, event, **payload):
        self.events.append((event, payload))


class RecordBagManagementTests(unittest.TestCase):
    def setUp(self):
        self.backend = MockRecordBackend(compression_delay_s=0.01)
        self.controller = _ControllerStub()
        self.manager = RecordManager(
            self.backend, self.controller, SafetyConfig(
                record_monitor_interval_s=60.0,
                record_status_timeout_s=1.0,
            )
        )

    def tearDown(self):
        self.manager.close()

    def _record_one(self, name, mode, request_id=None):
        result = self.manager.start(
            lease_token="",
            request_id=request_id or f"start-{name}-{mode}",
            bag_name=name,
            topic_name="cerebellum_task",
            instruction="测试",
            correlation_id="",
            collection_id="cerebellum",
            task_id="run-t",
            data_id="run-t",
            wait_for_idle_timeout_s=1.0,
            wait_for_recording_timeout_s=2.0,
            bag_process_mode=mode,
        )
        self.assertTrue(result["ok"], result["error"])
        stopped = self.manager.stop(
            recording_token=result["recording_token"],
            lease_token="",
            request_id=f"stop-{name}-{mode}",
            wait_for_idle_timeout_s=2.0,
        )
        self.assertTrue(stopped["ok"], stopped["error"])
        return result

    def test_upload_queue_bag_is_managed_local_only_is_not(self):
        self._record_one("bag-upload", mode=0)
        self._record_one("bag-local", mode=1)
        bags = self.manager.list_bags()["bags"]
        self.assertIn("bag-upload", bags)
        self.assertNotIn("bag-local", bags)
        # 完整性校验同样只认管理队列。
        self.assertTrue(
            self.manager.check_bag(bag_name="bag-upload")["complete"])
        local = self.manager.check_bag(bag_name="bag-local")
        self.assertFalse(local["complete"])
        self.assertTrue(local["error"])

    def test_start_rejects_bad_mode(self):
        with self.assertRaises(InvalidArgument):
            self.manager.start(
                lease_token="", request_id="bad-mode", bag_name="b",
                topic_name="t", instruction="", correlation_id="",
                collection_id="", task_id="", data_id="",
                wait_for_idle_timeout_s=1.0, wait_for_recording_timeout_s=1.0,
                bag_process_mode=7,
            )

    def test_upload_batch_reports_missing_bags(self):
        self._record_one("bag-a", mode=0)
        missing = self.manager.upload_bags(
            request_id="up-1", bag_names=["bag-a", "bag-never"])
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["failed_bags"],
                         [{"bag_name": "bag-never", "error_code": 0}])
        ok = self.manager.upload_bags(request_id="up-2", bag_names=["bag-a"])
        self.assertTrue(ok["ok"])
        # mock 后端的批量上传幂等：重复上传同一 bag 仍 ok。
        again = self.manager.upload_bags(request_id="up-3", bag_names=["bag-a"])
        self.assertTrue(again["ok"])

    def test_upload_action_validation_and_queue_act(self):
        with self.assertRaises(InvalidArgument):
            self.manager.upload_bags(request_id="up-bad", action=99)
        enable = self.manager.upload_bags(
            request_id="up-en", action=ENABLE_UPLOAD_ON_RECORD)
        self.assertTrue(enable["ok"])
        self.assertTrue(self.backend.upload_on_record_enabled)
        disable = self.manager.upload_bags(
            request_id="up-dis", action=DISABLE_UPLOAD_ON_RECORD)
        self.assertTrue(disable["ok"])
        self.assertFalse(self.backend.upload_on_record_enabled)
        queue = self.manager.upload_bags(request_id="up-q", action=UPLOAD_BAG)
        self.assertTrue(queue["ok"])

    def test_delete_named_and_guard_rails(self):
        self._record_one("bag-d1", mode=0)
        self._record_one("bag-d2", mode=0)
        with self.assertRaises(InvalidArgument):
            self.manager.delete_bags(request_id="del-0")
        self.manager.delete_bags(request_id="del-1", bag_names=["bag-d1"])
        bags = self.manager.list_bags()["bags"]
        self.assertNotIn("bag-d1", bags)
        self.assertIn("bag-d2", bags)
        self.manager.delete_bags(request_id="del-2", delete_all=True)
        self.assertEqual(self.manager.list_bags()["bags"], [])

    def test_status_surfaces_backend_name(self):
        status = self.manager.get_status()
        self.assertEqual(status["record_backend"], "mock")
        self.assertEqual(status["bag_process_mode"], 1)  # 配置默认
        self._record_one("bag-s", mode=0)
        # 会话期间 status 透传会话模式（此处已过会话→回落配置默认）。
        self.assertIn("record_backend", status)

    def test_native_backend_has_no_vendor_dependency(self):
        backend = NativeRecordBackend()
        self.assertEqual(backend.name, "native")
        started = backend.start({"bag_name": "native-bag"}, timeout_s=0.1)
        self.assertTrue(started.ok)
        self.assertEqual(backend.get_status(0.1).status_name, "RECORDING")
        stopped = backend.stop(0.1)
        self.assertTrue(stopped.ok)
        # Native packages are local assets, so legacy queue operations are
        # harmless no-ops rather than calls to /bag_recorder services.
        self.assertEqual(backend.list_bags(0, 10, 0.1).bags, ())
        backend.close()

    def test_event_log_covers_upload_and_delete(self):
        self._record_one("bag-log", mode=0)
        self.manager.upload_bags(request_id="log-up", bag_names=["bag-log"])
        self.manager.delete_bags(request_id="log-del", bag_names=["bag-log"])
        events = [name for name, _ in self.controller.events]
        self.assertIn("record_upload", events)
        self.assertIn("record_delete", events)
        upload_payload = next(
            payload for name, payload in self.controller.events
            if name == "record_upload")
        self.assertEqual(upload_payload["bag_names"], ["bag-log"])
        self.assertTrue(upload_payload["ok"])


if __name__ == "__main__":
    unittest.main()
