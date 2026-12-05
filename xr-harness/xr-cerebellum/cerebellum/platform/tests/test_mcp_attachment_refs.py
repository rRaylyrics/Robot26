"""MCP attachment 帧引用契约（2026-10-26 现场评估回归，2026-11-09 精确帧修复）。

现场子 Agent 拿读面返回的 ``attachment://frame/<stream>/<id>`` 与文档里的
``rap://frames/<id>`` 三种写法全部「无法解析附件引用」，导致它拿不到执行后画面、
只能盲推动作。这里锁：

* 两种平台自己会返回/文档承诺的写法都能解析；
* 普通 frame_id 走 ``/frames/frame/<stream>/<id>`` 精确解析，**不再**静默落到
  ``/frames/latest/<stream>``；只有显式 ``latest`` 才取最新帧；
* 精确帧不存在/过期时返回可执行的 not_found/expired，而不是成功 + 无关画面；
* 缺 stream_id 时报「可执行的错」，明确告诉 Agent 正确形态（而不是一句「无法解析」）；
* format=meta 回字节数/类型（不返回像素），format=jpeg 回 base64 交由 MCP 原生图片块。
"""
from __future__ import annotations

import copy
import json
import pathlib
import sys

import pytest

HERE = pathlib.Path(__file__).resolve()
PLATFORM = HERE.parents[1]
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

import platform_mcp  # noqa: E402
import mcp_wire  # noqa: E402

FETCHED = {"ok": True, "status": 200, "bytes": 1234,
           "content_type": "image/jpeg", "base64": "aGk="}


def _client(monkeypatch):
    client = object.__new__(platform_mcp.ControlPlaneClient)
    client.owner = ""
    client.lock_token = ""
    client.actor = ""
    calls = []

    def fake_request(method, path, **kwargs):
        calls.append((method, path, kwargs.get("raw_response")))
        return dict(FETCHED)

    monkeypatch.setattr(client, "request", fake_request)
    return client, calls


def test_attachment_frame_refs_accept_platform_forms(monkeypatch):
    client, calls = _client(monkeypatch)
    meta = platform_mcp._client_attachment(
        client, "attachment://frame/camera_front/abc", format="meta")
    assert meta["stream_id"] == "camera_front" and meta["frame_id"] == "abc"
    assert meta["byte_length"] == 1234 and meta["content_type"] == "image/jpeg"
    assert meta["exact"] is True
    assert calls[0][1] == "/frames/frame/camera_front/abc"

    payload = platform_mcp._client_attachment(
        client, "rap://frames/camera_left/xyz", format="jpeg")
    assert payload["base64"] == "aGk="
    assert calls[1][1] == "/frames/frame/camera_left/xyz"
    assert calls[1][2] is True  # raw_response

    # frame:<stream>/<id> 也接受
    platform_mcp._client_attachment(client, "frame:camera_right/zzz", format="meta")
    assert calls[2][1] == "/frames/frame/camera_right/zzz"


def test_attachment_latest_is_explicit_only(monkeypatch):
    client, calls = _client(monkeypatch)
    meta = platform_mcp._client_attachment(
        client, "attachment://frame/camera_front/latest", format="meta")
    assert meta["ok"] is True and meta["exact"] is False
    assert calls[0][1] == "/frames/latest/camera_front"
    # 普通 id 不得被当成 latest
    platform_mcp._client_attachment(
        client, "attachment://frame/camera_front/does-not-exist", format="meta")
    assert calls[1][1] == "/frames/frame/camera_front/does-not-exist"


def test_attachment_exact_miss_returns_actionable_not_found(monkeypatch):
    client = object.__new__(platform_mcp.ControlPlaneClient)
    client.owner = client.lock_token = client.actor = ""
    calls = []

    def fake_request(method, path, **kwargs):
        calls.append(path)
        raise platform_mcp.PlatformHttpError(
            404, {"ok": False, "code": "frame_not_found",
                  "error": "找不到精确帧 camera_front/does-not-exist"})

    monkeypatch.setattr(client, "request", fake_request)
    result = platform_mcp._client_attachment(
        client, "attachment://frame/camera_front/does-not-exist", format="jpeg")
    assert result["ok"] is False
    assert result["code"] == "frame_not_found"
    assert result["frame_id"] == "does-not-exist"
    assert "base64" not in result
    assert "look(what=\"current\")" in result["hint"]
    assert calls == ["/frames/frame/camera_front/does-not-exist"]
    assert not any("/frames/latest/" in path for path in calls)


def test_attachment_expired_frame_preserves_expired_code(monkeypatch):
    client = object.__new__(platform_mcp.ControlPlaneClient)
    client.owner = client.lock_token = client.actor = ""

    def fake_request(method, path, **kwargs):
        raise platform_mcp.PlatformHttpError(
            410, {"ok": False, "code": "frame_expired",
                  "error": "帧已不在有界回看窗口内"})

    monkeypatch.setattr(client, "request", fake_request)
    result = platform_mcp._client_attachment(
        client, "attachment://frame/camera_front/h264-front-1", format="meta")
    assert result["ok"] is False and result["status"] == 410
    assert result["code"] == "frame_expired"


def test_attachment_frame_ref_without_stream_id_is_actionable(monkeypatch):
    client, _ = _client(monkeypatch)
    with pytest.raises(ValueError) as error:
        platform_mcp._client_attachment(client, "rap://frames/onlyframeid", format="meta")
    message = str(error.value)
    assert "stream_id" in message
    assert "camera_front" in message


RECORDING_MANIFEST = {
    'schema_version': 1,
    'task_id': 'run-rec',
    'status': 'ready',
    'duration_s': 12.5,
    'package_bytes': 987654,
    'instruction': 'long task instruction that must not leak into meta',
    'videos': {'front': {'file': 'front.mp4', 'bytes': 5000}},
    'errors': ['a historical error that is not part of the compact meta'],
}


def _recording_client(monkeypatch):
    client = object.__new__(platform_mcp.ControlPlaneClient)
    client.owner = client.lock_token = client.actor = ''
    calls = []

    def fake_request(method, path, **kwargs):
        calls.append((method, path))
        return copy.deepcopy(RECORDING_MANIFEST)

    monkeypatch.setattr(client, 'request', fake_request)
    return client, calls


def _manifest_json_length(manifest):
    return len(json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                          separators=(',', ':')).encode('utf-8'))


def test_legacy_recording_manifest_get_is_unchanged(monkeypatch):
    client, calls = _recording_client(monkeypatch)
    # The historical flat/v1 GET keeps the exact response for every format.
    for fmt in (None, 'meta', 'json', 'text'):
        kwargs = {} if fmt is None else {'format': fmt}
        result = platform_mcp._client_attachment(
            client, 'rec:run-rec/manifest', **kwargs)
        assert result == RECORDING_MANIFEST
    assert calls == [('GET', '/recordings/run-rec/manifest')] * 4


def test_compact_manifest_meta_uses_original_manifest_byte_length(monkeypatch):
    client, calls = _recording_client(monkeypatch)
    manifest = platform_mcp._client_attachment(client, 'rec:run-rec/manifest')
    meta = mcp_wire.project_attachment_meta(
        {'ref': 'rec:run-rec/manifest', 'format': 'meta'}, manifest)
    assert meta['ref'] == 'rec:run-rec/manifest'
    assert meta['reference'] == 'rec:run-rec/manifest'
    assert meta['kind'] == 'recording_manifest'
    assert meta['task_id'] == 'run-rec'
    assert meta['content_type'] == 'application/json'
    assert meta['status'] == 'ready' and meta['playable'] is True
    assert meta['package_bytes'] == 987654
    for leaked in ('videos', 'instruction', 'errors', 'duration_s',
                   'schema_version'):
        assert leaked not in meta
    assert meta['byte_length'] == _manifest_json_length(RECORDING_MANIFEST)
    assert meta['byte_length'] != _manifest_json_length(meta)
    assert 'resolved original manifest' in meta['byte_length_scope']
    assert 'package_bytes' in meta['byte_length_scope']
    # The projection uses the already fetched result, never a second read.
    assert calls == [('GET', '/recordings/run-rec/manifest')]
    # Absent format is meta; explicit json, other rec assets and failures stay
    # exactly as the legacy result.
    assert mcp_wire.project_attachment_meta(
        {'ref': 'rec:run-rec/manifest'}, manifest) == meta
    assert mcp_wire.project_attachment_meta(
        {'ref': 'rec:run-rec/manifest', 'format': 'json'}, manifest) == manifest
    assert mcp_wire.project_attachment_meta(
        {'ref': 'rec:run-rec/download', 'format': 'meta'}, manifest) == manifest
    assert mcp_wire.project_attachment_meta(
        {'ref': 'rec:run-rec/manifest', 'format': 'meta'},
        {'ok': False, 'error': 'nope'}) == {'ok': False, 'error': 'nope'}


def test_recording_manifest_json_keeps_full_legacy_response(monkeypatch):
    client, calls = _recording_client(monkeypatch)
    full = platform_mcp._client_attachment(
        client, 'rec:run-rec/manifest', format='json')
    assert full == RECORDING_MANIFEST
    assert calls == [('GET', '/recordings/run-rec/manifest')]


def test_recording_manifest_meta_marks_non_ready_packages_unplayable(monkeypatch):
    client, _ = _recording_client(monkeypatch)
    manifest = dict(RECORDING_MANIFEST, status='error', package_bytes=None)
    monkeypatch.setattr(client, 'request', lambda *args, **kwargs: manifest)
    meta = mcp_wire.project_attachment_meta(
        {'ref': 'rec:run-rec/manifest', 'format': 'meta'}, manifest)
    assert meta['status'] == 'error'
    assert meta['playable'] is False
    assert meta['playable_reason'] == 'manifest status=error'
    assert 'package_bytes' not in meta
    assert meta['byte_length'] == _manifest_json_length(manifest)
