"""资产分发的 HTTP Range/206 护航（<video> 拖进度条的硬前置）。

server.Handler._send_file 历史上只发 200 全量（shutil.copyfileobj 整文件拷贝），
浏览器对回放视频拖进度条 / 按时间点 seek 都要靠 Range 请求拿 206 部分内容——
没有它只能从文件头整段缓冲。本文件把真 HTTP 服务拉起来（ThreadingHTTPServer
跑平台自己的 Handler，127.0.0.1 随机端口），对 /recordings 视频、zip 下载与
/runs 判定帧三条资产路由逐条钉死：

1. 206 单区间三种形态：闭区间 bytes=s-e（e 越界钳到文件尾）、开区间 bytes=s-、
   后缀形 bytes=-N——body 必须是精确切片（绝不允许整文件拷贝后截断之外的
   回归），且带 Content-Range / Accept-Ranges / 与 200 一致的 CORS 头；
2. 416 不可满足：start>=size 与后缀长度 0（bytes=-0），Content-Range 回
   bytes */size 告知真实总长；
3. 畸形与多区间（bytes=abc、逗号多区间、bytes=-、区间倒挂）按 RFC 9110 宽松
   路线整体忽略，回落 200 全量，绝不因坏头 5xx；
4. 200 路径逐字不回归：Accept-Ranges: bytes 通告、zip 下载的 attachment
   头与全量字节原样。

落盘隔离：root 重定向双保险——模块顶部在 import server 前重设
CEREBELLUM_RUNS_ROOT / CEREBELLUM_RECORDINGS_ROOT env（单文件首跑生效），
setUp 再按 test_recordings.py 的手法重绑 recordings.RUNS_ROOT /
RECORDINGS_ROOT（全套跑时 server 早被其它用例 import，env 已晚；重绑必须打
在持有状态的模块上，re-export 别名不随重绑定生效）。
"""

from __future__ import annotations

import json
import io
import zipfile
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

PLATFORM = Path(__file__).resolve().parent.parent

# env 重定向必须在 import server 之前生效（两侧 root 常量都是 import 时求值）。
_ROOTS = tempfile.TemporaryDirectory()
os.environ["CEREBELLUM_RUNS_ROOT"] = str(Path(_ROOTS.name) / "runs")
os.environ["CEREBELLUM_RECORDINGS_ROOT"] = str(Path(_ROOTS.name) / "packages")

sys.path.insert(0, str(PLATFORM.parent / "motion"))
sys.path.insert(0, str(PLATFORM))

import recordings  # noqa: E402
import server  # noqa: E402

# 10 字节素材（b"\x00"..\x09"）：区间切片肉眼可对，越界/后缀边界都落在上面。
VIDEO = bytes(range(10))
ZIP_BYTES = b"PK-zip-stub-bytes"


class HttpRangeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 真实 Handler + 随机端口回环监听；log_message 打成静音免得每请求刷一行。
        cls._log = mock.patch.object(server.Handler, "log_message",
                                     lambda self, fmt, *args: None)
        cls._log.start()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        cls._log.stop()

    def setUp(self):
        # 每用例独立临时 root（全套跑时 env 重定向已晚，重绑才是权威手法）。
        self.tmp = tempfile.TemporaryDirectory()
        self._recordings = recordings.RECORDINGS_ROOT
        self._runs = recordings.RUNS_ROOT
        recordings.RECORDINGS_ROOT = str(Path(self.tmp.name) / "packages")
        recordings.RUNS_ROOT = str(Path(self.tmp.name) / "runs")
        self.addCleanup(self._restore_roots)
        # 回放包：front.mp4（Range 主战场）+ manifest.json 与 zip（download 路由
        # 要求 manifest 就绪，zip 字节任意——_send_file 只管字节搬运）。
        pkg = Path(recordings.RECORDINGS_ROOT, "run-r")
        pkg.mkdir(parents=True)
        (pkg / "front.mp4").write_bytes(VIDEO)
        (pkg / "manifest.json").write_text(
            json.dumps({"status": "ready", "task_id": "run-r"}), encoding="utf-8")
        (pkg / "run-r.zip").write_bytes(ZIP_BYTES)
        (pkg / "standard_bag.tar").write_bytes(b"bag-fixture")
        sample = pkg / "samples" / "sample-1"
        sample.mkdir(parents=True)
        (sample / "sample.json").write_text('{"sequence":1}', encoding="utf-8")
        # 判定帧回看面（/runs/... 白名单文件名 seqNNNN_{front,left,right}.jpg）。
        frames = Path(recordings.RUNS_ROOT, "run-j", "judge_frames")
        frames.mkdir(parents=True)
        (frames / "seq0001_front.jpg").write_bytes(VIDEO)

    def _restore_roots(self):
        recordings.RECORDINGS_ROOT = self._recordings
        recordings.RUNS_ROOT = self._runs
        self.tmp.cleanup()

    def test_matching_cache_etag_skips_building_full_snapshot(self):
        import cache_hub

        with (mock.patch.object(cache_hub, "snapshot_metadata", return_value={"etag": '"same"'}),
              mock.patch.object(cache_hub, "snapshot") as snapshot):
            status, headers, body = self._get(
                "/cerebellum/cache/snapshot", {"If-None-Match": '"same"'})
        self.assertEqual((status, headers["ETag"], body), (304, '"same"', b""))
        snapshot.assert_not_called()

    def _get(self, path, headers=None):
        """GET 并返回 (status, headers, body)；4xx/5xx 由 HTTPError 承载。"""
        request = urllib.request.Request(self.base + path, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=10) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as exc:  # 416 会走到这里
            return exc.code, exc.headers, exc.read()

    def test_closed_interval_206(self):
        # bytes=2-5：精确切片 [2,6)，Content-Range/长度/Accept-Ranges/CORS 齐。
        status, headers, body = self._get(
            "/recordings/run-r/video/front.mp4", {"Range": "bytes=2-5"})
        self.assertEqual(status, 206)
        self.assertEqual(body, VIDEO[2:6])
        self.assertEqual(headers["Content-Range"], "bytes 2-5/10")
        self.assertEqual(headers["Content-Length"], "4")
        self.assertEqual(headers["Accept-Ranges"], "bytes")
        self.assertEqual(headers["Content-Type"], "video/mp4")
        self.assertEqual(headers["Access-Control-Allow-Origin"], "*")

    def test_open_interval_and_suffix_206(self):
        # bytes=7-（end 空 = 到文件尾）与 bytes=-4（末尾 4 字节）两种形态。
        status, headers, body = self._get(
            "/recordings/run-r/video/front.mp4", {"Range": "bytes=7-"})
        self.assertEqual((status, body), (206, VIDEO[7:]))
        self.assertEqual(headers["Content-Range"], "bytes 7-9/10")
        status, headers, body = self._get(
            "/recordings/run-r/video/front.mp4", {"Range": "bytes=-4"})
        self.assertEqual((status, body), (206, VIDEO[-4:]))
        self.assertEqual(headers["Content-Range"], "bytes 6-9/10")

    def test_suffix_longer_than_file_covers_whole_file(self):
        # 后缀长于文件（bytes=-99 vs 10 字节）：max(0, size-suffix) 防负起点
        # 守卫——起点钳到 0、终点 size-1，答 206 + Content-Range 0-9/10 +
        # 全量 body（不是 416，也不许负起点把切片算成负数）。
        status, headers, body = self._get(
            "/recordings/run-r/video/front.mp4", {"Range": "bytes=-99"})
        self.assertEqual((status, body), (206, VIDEO))
        self.assertEqual(headers["Content-Range"], "bytes 0-9/10")
        self.assertEqual(headers["Content-Length"], "10")

    def test_end_beyond_size_clamped(self):
        # end 越过文件尾按 RFC 钳到 size-1：仍是 206 的 [3,10) 切片。
        status, headers, body = self._get(
            "/recordings/run-r/video/front.mp4", {"Range": "bytes=3-99"})
        self.assertEqual((status, body), (206, VIDEO[3:]))
        self.assertEqual(headers["Content-Range"], "bytes 3-9/10")
        self.assertEqual(headers["Content-Length"], "7")

    def test_unsatisfiable_416(self):
        # start>=size 与后缀长度 0 都不可满足：416 + bytes */size（浏览器据此
        # 重置进度条后重发合法区间），body 沿用 JSON error 风格。
        for rng in ("bytes=10-", "bytes=99-200", "bytes=-0"):
            with self.subTest(rng=rng):
                status, headers, body = self._get(
                    "/recordings/run-r/video/front.mp4", {"Range": rng})
                self.assertEqual(status, 416)
                self.assertEqual(headers["Content-Range"], "bytes */10")
                self.assertIn("range not satisfiable",
                              json.loads(body.decode())["error"])

    def test_malformed_and_multirange_fall_back_200(self):
        # 畸形（bytes=abc / 两端皆空）/ 多区间（逗号）/ 区间倒挂：RFC 9110 允许
        # 整体忽略 Range —— 回落 200 全量，绝不 5xx。
        for rng in ("bytes=abc", "bytes=-", "bytes=0-1,4-5", "bytes=9-2", "chunks=0-4"):
            with self.subTest(rng=rng):
                status, headers, body = self._get(
                    "/recordings/run-r/video/front.mp4", {"Range": rng})
                self.assertEqual(status, 200)
                self.assertEqual(body, VIDEO)
                self.assertIsNone(headers.get("Content-Range"))
                self.assertEqual(headers["Accept-Ranges"], "bytes")

    def test_plain_200_announces_accept_ranges(self):
        # 无 Range 的老行为逐字保留：200 全量 + 新增 Accept-Ranges 通告（浏览器
        # 看到它才会用 Range 发起 seek）。
        status, headers, body = self._get("/recordings/run-r/video/front.mp4")
        self.assertEqual((status, body), (200, VIDEO))
        self.assertEqual(headers["Accept-Ranges"], "bytes")
        self.assertEqual(headers["Content-Type"], "video/mp4")
        self.assertEqual(headers["Content-Length"], "10")
        self.assertIsNone(headers.get("Content-Range"))

    def test_zip_download_contains_full_package_and_filename(self):
        # /download now builds the full package, rather than serving the legacy
        # compact ZIP fixture. Verify actual contents and byte-exact delivery.
        status, headers, body = self._get("/recordings/run-r/download")
        self.assertEqual(status, 200)
        expected=Path(recordings.RECORDINGS_ROOT,"run-r","run-r-full.zip").read_bytes()
        self.assertEqual(body,expected)
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            self.assertEqual(archive.read("front.mp4"),VIDEO)
            self.assertEqual(archive.read("standard_bag.tar"),b"bag-fixture")
            self.assertEqual(json.loads(archive.read("samples/sample-1/sample.json")),{"sequence":1})
            self.assertFalse(any(name.endswith(".zip") for name in archive.namelist()))
        self.assertEqual(headers["Content-Type"], "application/zip")
        self.assertEqual(headers.get_content_disposition(), "attachment")
        self.assertEqual(headers.get_filename(), "xr-harness-r.zip")
        self.assertEqual(headers["Accept-Ranges"], "bytes")
        self.assertIsNone(headers.get("Content-Range"))
        status, headers, body = self._get("/recordings/run-r/download", {"Range":"bytes=0-7"})
        self.assertEqual((status,body),(206,expected[:8]))

    def test_missing_allowed_file_returns_404_instead_of_hanging(self):
        Path(recordings.RECORDINGS_ROOT,"run-r","front.mp4").unlink()
        status,_,body=self._get("/recordings/run-r/video/front.mp4")
        self.assertEqual(status,404)
        self.assertIn("not found",json.loads(body)["error"])

    def test_encoding_failure_preserves_download_and_replaces_early_archive(self):
        pkg = Path(recordings.RECORDINGS_ROOT, 'run-r')
        (pkg / 'front.mp4').unlink()
        manifest_path = pkg / 'manifest.json'
        manifest_path.write_text(json.dumps({'status': 'finalizing', 'task_id': 'run-r'}))
        status, _, early = self._get('/recordings/run-r/download')
        self.assertEqual(status, 200)
        sample = pkg / 'samples' / 'sample-1'
        (sample / 'camera_left.jpg').write_bytes(b'preserved-camera-pixels')
        ctx = {'package_dir': str(pkg), 'task_id': 'run-r', 'started_ms': 1000,
               'ended_ms': 2000, 'record_video': True, 'auto_upload': False}
        with mock.patch.object(recordings, '_encode_videos_in_subprocess',
                               return_value=({'error': 'encoder unavailable'}, None, 'worker rc=1')):
            manifest = recordings._finalize_package(ctx, lambda _: {})
        self.assertEqual(manifest['status'], 'error')
        self.assertFalse(manifest['video']['encoded'])
        for route in ('download', 'download_full'):
            status, _, body = self._get('/recordings/run-r/' + route)
            self.assertEqual(status, 200)
            self.assertNotEqual(body, early)
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                saved = json.loads(archive.read('manifest.json'))
                self.assertEqual(saved['status'], 'error')
                self.assertIn('encoder unavailable', ' '.join(saved['errors']))
                self.assertEqual(archive.read('samples/sample-1/camera_left.jpg'),
                                 b'preserved-camera-pixels')
                self.assertEqual(archive.read('standard_bag.tar'), b'bag-fixture')
                self.assertEqual(json.loads(archive.read('samples/sample-1/sample.json')), {'sequence': 1})

    def test_judge_frame_route_serves_206(self):
        # /runs/<id>/judge_frames/... 第三条资产路由同一分发：206 精确切片。
        status, headers, body = self._get(
            "/runs/run-j/judge_frames/seq0001_front.jpg", {"Range": "bytes=1-3"})
        self.assertEqual((status, body), (206, VIDEO[1:4]))
        self.assertEqual(headers["Content-Range"], "bytes 1-3/10")
        self.assertEqual(headers["Content-Type"], "image/jpeg")
        self.assertEqual(headers["Cache-Control"], "public, max-age=86400")


if __name__ == "__main__":
    unittest.main()
