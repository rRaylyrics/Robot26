"""Focused tests for the opt-in shadow-watcher family (no real robot)."""
from __future__ import annotations

import errno
import json
import os
import signal
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

CEREBELLUM_ROOT = Path(__file__).resolve().parents[3]
if str(CEREBELLUM_ROOT) not in sys.path:
    sys.path.insert(0, str(CEREBELLUM_ROOT))

from plugins.shadow_watchers.profile import (  # noqa: E402
    PROFILE_ENV,
    load_profile,
    load_profile_file,
)
from plugins.shadow_watchers.service import ShadowWatcherService  # noqa: E402


def _write_plugin(root: Path, plugin_id: str, evaluator: str, **manifest) -> None:
    package = root / plugin_id
    package.mkdir(parents=True)
    data = {
        "schema": 1, "id": plugin_id, "version": "0.0.1",
        "kind": "shadow-watcher-evaluator", "protocol": "stdin-json-v1",
        "entry": "evaluator.py", "timeout_ms": 500,
    }
    data.update(manifest)
    (package / "manifest.json").write_text(json.dumps(data), encoding="utf-8")
    (package / "evaluator.py").write_text(evaluator, encoding="utf-8")


def _write_profile(path: Path, plugins, interval=10) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schema": 1, "sample_interval_s": interval,
        "plugins": [{"id": item} if isinstance(item, str) else item for item in plugins],
    }), encoding="utf-8")
    return path


def _sample(**overrides):
    state = {"timestamp_unix_ms": 999_800, "backend": "rap", "busy": False,
             "left_joints": 7, "right_joints": 7, "left_pose": 7, "right_pose": 7}
    state.update(overrides.pop("state", {}))
    sample = {"observed_at_ms": 1_000_000, "run_id": "run-1",
              "source": "system0:state", "state": state}
    sample.update(overrides)
    return sample


def _service(tmp_path: Path, plugins, evaluator: str, *, timeout_ms=500,
             sample=None, now_ms=1_000_000, manifest=None):
    root = tmp_path / "plugins" / "shadow_watchers"
    for plugin_id in plugins:
        _write_plugin(root, plugin_id, evaluator, timeout_ms=timeout_ms,
                      **(manifest or {}))
    profile = _write_profile(tmp_path / "profile.json", plugins)
    loaded = load_profile_file(profile, plugin_root=root)
    return ShadowWatcherService(
        sample=sample or (lambda: _sample()), profile=loaded,
        now_ms=lambda: now_ms)


def _wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_default_disabled_has_no_plugins_and_starts_nothing(tmp_path):
    service = ShadowWatcherService(sample=lambda: _sample(), env={})
    assert service.payload() == {"ok": True, "plugins": []}
    assert service.start() is False
    assert service.payload()["plugins"] == []


def test_demo_profile_loads_from_relative_path_with_packaged_package():
    loaded = load_profile({
        PROFILE_ENV: "plugins/shadow_watchers/profiles/demo.json"})
    assert loaded.enabled is True
    assert loaded.profile_error is None
    assert [item.id for item in loaded.plugins] == ["demo_system0_observer"]
    assert loaded.plugins[0].version == "0.1.0"


def test_new_trusted_package_only_needs_manifest_and_profile_entry(tmp_path):
    root = tmp_path / "plugins" / "shadow_watchers"
    _write_plugin(root, "extra_observer", "print('{}')")
    profile = _write_profile(tmp_path / "profile.json", ["extra_observer"])
    loaded = load_profile_file(profile, plugin_root=root)
    assert loaded.profile_error is None
    assert [item.id for item in loaded.plugins] == ["extra_observer"]


def test_duplicate_id_and_telemetry_collision_are_rejected(tmp_path):
    root = tmp_path / "plugins" / "shadow_watchers"
    _write_plugin(root, "dup_observer", "print('{}')")
    telemetry = tmp_path / "plugins" / "host_monitor"
    telemetry.mkdir(parents=True)
    (telemetry / "plugin.yaml").write_text("name: host_monitor\n", encoding="utf-8")
    (root / "host_monitor").mkdir()
    profile = _write_profile(
        tmp_path / "profile.json",
        ["dup_observer", "dup_observer", "host_monitor"])
    loaded = load_profile_file(profile, plugin_root=root)
    assert [item.id for item in loaded.plugins] == ["dup_observer"]
    assert "duplicate plugin id" in loaded.profile_error
    assert "collides with a telemetry plugin" in loaded.profile_error


@pytest.mark.parametrize("bad_id", ["../evil", "/abs/path", "Bad ID", "."])
def test_unsafe_plugin_ids_are_rejected(tmp_path, bad_id):
    root = tmp_path / "plugins" / "shadow_watchers"
    profile = _write_profile(tmp_path / "profile.json", [bad_id])
    loaded = load_profile_file(profile, plugin_root=root)
    assert loaded.plugins == ()
    assert "unsafe plugin id" in loaded.profile_error


def test_manifest_entry_traversal_and_incompatible_manifest_are_rejected(tmp_path):
    root = tmp_path / "plugins" / "shadow_watchers"
    _write_plugin(root, "escape", "print('{}')", entry="../evaluator.py")
    _write_plugin(root, "badproto", "print('{}')", protocol="other-v9")
    profile = _write_profile(tmp_path / "profile.json", ["escape", "badproto"])
    loaded = load_profile_file(profile, plugin_root=root)
    assert loaded.plugins == ()
    assert "entry must be one relative" in loaded.profile_error
    assert "incompatible evaluator protocol" in loaded.profile_error


def test_success_builds_evidence_from_platform_sample_and_restricts_input(tmp_path):
    evaluator = (
        "import json, sys\n"
        "req = json.load(sys.stdin)\n"
        "open('seen.json', 'w').write(json.dumps(req))\n"
        "print(json.dumps({'schema': 1, 'ok': True, 'summary': 'fresh arms'}))\n")
    service = _service(tmp_path, ["ok_observer"], evaluator)
    service._sample_once()
    payload = service.payload()
    plugin = payload["plugins"][0]
    assert plugin["status"] == "running"
    assert plugin["latest_evidence"] == {
        "observed_at_ms": 1_000_000, "run_id": "run-1",
        "source": "system0:state", "summary": "fresh arms"}
    seen = json.loads((tmp_path / "plugins" / "shadow_watchers" /
                       "ok_observer" / "seen.json").read_text(encoding="utf-8"))
    assert set(seen) == {
        "schema", "watcher_id", "observed_at_ms", "run_id", "source", "state"}
    assert set(seen["state"]) == {
        "timestamp_unix_ms", "backend", "busy", "left_joints",
        "right_joints", "left_pose", "right_pose"}
    assert "get_state" not in json.dumps(seen)


def test_evaluator_failure_and_timeout_are_isolated(tmp_path):
    root = tmp_path / "plugins" / "shadow_watchers"
    _write_plugin(root, "good_observer", (
        "import json\n"
        "print(json.dumps({'schema': 1, 'ok': True, 'summary': 'ok'}))\n"))
    _write_plugin(root, "bad_observer", "import sys\nsys.exit(3)\n")
    _write_plugin(root, "slow_observer", "import time\ntime.sleep(2)\n",
                  timeout_ms=100)
    profile = _write_profile(
        tmp_path / "profile.json",
        ["good_observer", "bad_observer", "slow_observer"])
    service = ShadowWatcherService(
        sample=lambda: _sample(),
        profile=load_profile_file(profile, plugin_root=root),
        now_ms=lambda: 1_000_000)
    started = time.monotonic()
    service._sample_once()
    assert time.monotonic() - started < 1.5
    states = {item["id"]: item for item in service.payload()["plugins"]}
    assert states["good_observer"]["status"] == "running"
    assert states["good_observer"]["latest_evidence"]["summary"] == "ok"
    assert states["bad_observer"]["status"] == "error"
    assert "exited 3" in states["bad_observer"]["error"]
    assert states["slow_observer"]["status"] == "error"
    assert "timeout" in states["slow_observer"]["error"]


def test_stdout_and_stderr_floods_are_bounded_and_do_not_leak(tmp_path):
    root = tmp_path / "plugins" / "shadow_watchers"
    _write_plugin(root, "good_observer", (
        "import json\n"
        "print(json.dumps({'schema': 1, 'ok': True, 'summary': 'ok'}))\n"))
    _write_plugin(root, "flood_stdout", (
        "import sys\n"
        "sys.stdout.write('x' * 70000)\n"
        "sys.stdout.flush()\n"))
    _write_plugin(root, "flood_stderr", (
        "import sys\n"
        "sys.stderr.write('TOPSECRET-' + 'y' * 9000)\n"
        "sys.stderr.flush()\n"))
    profile = _write_profile(
        tmp_path / "profile.json",
        ["good_observer", "flood_stdout", "flood_stderr"])
    service = ShadowWatcherService(
        sample=lambda: _sample(),
        profile=load_profile_file(profile, plugin_root=root),
        now_ms=lambda: 1_000_000)
    started = time.monotonic()
    service._sample_once()
    assert time.monotonic() - started < 2.0
    states = {item["id"]: item for item in service.payload()["plugins"]}
    assert states["good_observer"]["status"] == "running"
    assert states["good_observer"]["latest_evidence"]["summary"] == "ok"
    assert states["flood_stdout"]["status"] == "error"
    assert "too large" in states["flood_stdout"]["error"]
    assert states["flood_stderr"]["status"] == "error"
    assert "too large" in states["flood_stderr"]["error"]
    assert "TOPSECRET" not in json.dumps(service.payload())


def test_invalid_utf8_is_one_plugin_error_next_to_a_healthy_plugin(tmp_path):
    root = tmp_path / "plugins" / "shadow_watchers"
    _write_plugin(root, "good_observer", (
        "import json\n"
        "print(json.dumps({'schema': 1, 'ok': True, 'summary': 'still ok'}))\n"))
    _write_plugin(root, "bad_utf8", (
        "import sys\n"
        "sys.stdout.buffer.write(b'\\xff\\xfe{\"schema\":1}')\n"
        "sys.stdout.buffer.flush()\n"))
    profile = _write_profile(
        tmp_path / "profile.json", ["good_observer", "bad_utf8"])
    service = ShadowWatcherService(
        sample=lambda: _sample(),
        profile=load_profile_file(profile, plugin_root=root),
        now_ms=lambda: 1_000_000)
    service._sample_once()
    states = {item["id"]: item for item in service.payload()["plugins"]}
    assert states["good_observer"]["status"] == "running"
    assert states["good_observer"]["latest_evidence"]["summary"] == "still ok"
    assert states["bad_utf8"]["status"] == "error"
    assert "UTF-8" in states["bad_utf8"]["error"]


def test_nonzero_exit_does_not_echo_stderr(tmp_path):
    evaluator = (
        "import sys\n"
        "sys.stderr.write('TOPSECRET from the child\\n')\n"
        "sys.exit(3)\n")
    service = _service(tmp_path, ["bad_observer"], evaluator)
    service._sample_once()
    plugin = service.payload()["plugins"][0]
    assert plugin["status"] == "error"
    assert plugin["error"] == "evaluator exited 3"
    assert "TOPSECRET" not in json.dumps(plugin)


def test_stdin_error_message_keeps_failure_visible_and_names_cause():
    service = ShadowWatcherService(sample=lambda: _sample(), env={})

    broken = service._stdin_error_message(BrokenPipeError(32), 3)
    assert broken.startswith("evaluator input failed")
    assert "BrokenPipeError" in broken and "EPIPE" in broken
    assert "child exited 3" in broken

    bad_fd = service._stdin_error_message(OSError(errno.EBADF, "bad fd"), None)
    assert bad_fd.startswith("evaluator input failed")
    assert "EBADF" in bad_fd
    assert "child exited" not in bad_fd

    closed = service._stdin_error_message(ValueError("closed"), None)
    assert closed.startswith("evaluator input failed")
    assert "already closed" in closed


def test_closed_stdin_reports_input_failure_and_child_exit():
    service = ShadowWatcherService(sample=lambda: _sample(), env={})
    proc = subprocess.Popen(
        [sys.executable, "-c",
         "import json;print(json.dumps({'schema': 1, 'ok': True, 'summary': 'x'}))"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    proc.stdin.close()  # force the local ValueError path deterministically
    summary, error = service._communicate_bounded(proc, b"{}", 1000)
    assert summary is None
    assert error is not None
    assert error.startswith("evaluator input failed")
    assert "ValueError" in error
    assert "child exited 0" in error
    assert "evaluator output" not in error


@pytest.mark.skipif(os.name != "posix", reason="POSIX pipe capacity")
def test_full_stdin_pipe_cannot_outlive_the_evaluator_deadline():
    """A child that never reads stdin must not block the sampler's write.

    The pipe is filled and returned to blocking mode, so the old
    ``proc.stdin.write(payload)`` path would sit in write(2) until the child
    exits.  The bounded path must instead hit its own deadline.
    """
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(3)"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True)
    assert proc.stdin is not None
    fd = proc.stdin.fileno()
    written = 0
    os.set_blocking(fd, False)
    try:
        while True:
            try:
                written += os.write(fd, b"x" * 4096)
            except BlockingIOError:
                break
    finally:
        os.set_blocking(fd, True)
    assert written > 0

    service = ShadowWatcherService(sample=lambda: _sample(), env={})
    started = time.monotonic()
    summary, error = service._communicate_bounded(proc, b'{"schema":1}', 150)
    elapsed = time.monotonic() - started
    try:
        assert summary is None
        assert error is not None and "timeout" in error
        assert elapsed < 1.5, (
            f"blocked stdin write outlived the deadline ({elapsed:.2f}s)")
    finally:
        service._kill(proc)
        service._reap(proc)
        service._close_streams(proc)


def test_stop_clears_snapshot_and_restart_uses_new_evidence(tmp_path):
    evaluator = (
        "import json, sys\n"
        "req = json.load(sys.stdin)\n"
        "print(json.dumps({'schema': 1, 'ok': True, "
        "'summary': req.get('run_id') or 'none'}))\n")
    service = _service(tmp_path, ["observer"], evaluator)
    assert service.start() is True
    first_thread = service._thread
    assert _wait_until(
        lambda: service.payload()["plugins"][0]["status"] == "running")
    assert service.payload()["plugins"][0]["latest_evidence"]["run_id"] == "run-1"

    assert service.start() is False  # never duplicate the live sampler
    assert service._thread is first_thread

    service.stop()
    assert service.started is False
    plugin = service.payload()["plugins"][0]
    assert plugin["status"] == "idle"
    assert plugin["latest_evidence"] is None
    assert plugin.get("error") is None

    service.sample = lambda: _sample(run_id="run-2")
    assert service.start() is True
    assert service._thread is not first_thread
    try:
        assert _wait_until(lambda: (
            service.payload()["plugins"][0]["latest_evidence"] or {}
        ).get("run_id") == "run-2")
        assert service.payload()["plugins"][0]["latest_evidence"]["summary"] == "run-2"
    finally:
        service.stop()


def test_stop_cancels_inflight_child_and_late_round_cannot_publish(tmp_path):
    evaluator = (
        "import json, sys, time\n"
        "req = json.load(sys.stdin)\n"
        "time.sleep(0.4)\n"
        "print(json.dumps({'schema': 1, 'ok': True, "
        "'summary': req.get('run_id') or 'none'}))\n")
    service = _service(tmp_path, ["observer"], evaluator,
                       timeout_ms=2000)
    assert service.start() is True
    assert _wait_until(lambda: service._running_proc is not None)
    proc = service._running_proc
    service.stop()
    assert service.payload()["plugins"][0]["status"] == "idle"
    assert service.payload()["plugins"][0]["latest_evidence"] is None
    assert _wait_until(lambda: proc.poll() is not None)

    service.sample = lambda: _sample(run_id="run-2")
    assert service.start() is True
    try:
        assert _wait_until(lambda: (
            service.payload()["plugins"][0]["latest_evidence"] or {}
        ).get("run_id") == "run-2")
    finally:
        service.stop()


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
@pytest.mark.parametrize("lock_attr", ["_wait_lock", "_waitpid_lock"])
def test_stop_does_not_killpg_after_sampler_reaped_leader(lock_attr):
    """Deterministic stop()/sampler race: the leader is reaped before killpg.

    The sampler holds the same wait lock that _kill must take, so stop is
    forced into the old dangerous gap: it already owns the proc reference, the
    leader is reaped, and proc.pid can be reused as an unrelated group leader.
    The live victim group below stands in for that reused pid.  The two lock
    names cover the posix_spawn handle and Popen respectively.
    """
    victim = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True)
    reaped = threading.Event()
    release = threading.Event()

    class _ReapedProc:
        pid = victim.pid
        returncode = None

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            raise AssertionError("a reaped pid must not be signalled")

    setattr(_ReapedProc, lock_attr, threading.Lock())
    proc = _ReapedProc()

    def sampler_reap():
        with getattr(proc, lock_attr):
            proc.returncode = 0
            reaped.set()
            release.wait(3.0)

    service = ShadowWatcherService(sample=lambda: _sample(), env={})
    service._running_proc = proc
    sampler = threading.Thread(target=sampler_reap, daemon=True)
    sampler.start()
    stopper = None
    try:
        assert reaped.wait(2.0)
        stopper = threading.Thread(target=service.stop, daemon=True)
        stopper.start()
        time.sleep(0.2)
        assert stopper.is_alive(), (
            "stop must wait for the in-flight reap instead of deadlocking")
        release.set()
        stopper.join(3.0)
        assert not stopper.is_alive()
        assert victim.poll() is None, "killpg hit the reaped leader's reused pid"
    finally:
        release.set()
        sampler.join(timeout=1.0)
        if stopper is not None:
            stopper.join(timeout=1.0)
        victim.kill()
        victim.wait(timeout=5.0)


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
def test_group_kill_still_reaches_orphan_while_leader_is_unreaped(tmp_path):
    """An unreaped (zombie) leader keeps proc.pid safe for the group kill."""
    package = tmp_path / "zombie-leader"
    package.mkdir()
    script = (
        "import os, sys, time\n"
        "root = sys.argv[1]\n"
        "with open(os.path.join(root, 'leader.pid'), 'w') as f:\n"
        "    f.write(str(os.getpid()))\n"
        "child = os.fork()\n"
        "if child == 0:\n"
        "    with open(os.path.join(root, 'grandchild.pid'), 'w') as f:\n"
        "        f.write(str(os.getpid()))\n"
        "    while True:\n"
        "        with open(os.path.join(root, 'alive'), 'a') as f:\n"
        "            f.write('x')\n"
        "        time.sleep(0.05)\n"
        "time.sleep(0.5)\n"
        "os._exit(0)\n")
    leader = subprocess.Popen(
        [sys.executable, "-c", script, str(package)], start_new_session=True)
    service = ShadowWatcherService(sample=lambda: _sample(), env={})
    alive = package / "alive"
    try:
        assert _wait_until(
            lambda: alive.exists() and alive.stat().st_size > 0, 5.0)
        # The leader has exited but has deliberately not been waited on yet.
        time.sleep(0.8)
        assert leader.returncode is None
        service._kill(leader)
        time.sleep(0.2)
        size = alive.stat().st_size
        time.sleep(0.3)
        assert alive.stat().st_size == size, (
            "group kill missed the orphan after the unreaped leader exited")
    finally:
        if leader.returncode is None:
            service._kill(leader)
            service._reap(leader)
        grandchild = package / "grandchild.pid"
        if grandchild.exists():
            try:
                os.kill(int(grandchild.read_text()), signal.SIGKILL)
            except (OSError, ValueError):
                pass


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
def test_timeout_kills_group_after_leader_exits(tmp_path):
    """The evaluator leader can exit while a grandchild still holds the pipes."""
    evaluator = (
        "import json, os, time\n"
        "with open('identity.json', 'w') as f:\n"
        "    json.dump({'pid': os.getpid(), 'pgid': os.getpgrp(),\n"
        "               'sid': os.getsid(0)}, f)\n"
        "with open('leader.pid', 'w') as f:\n"
        "    f.write(str(os.getpid()))\n"
        "child = os.fork()\n"
        "if child == 0:\n"
        "    with open('child.pid', 'w') as f:\n"
        "        f.write(str(os.getpid()))\n"
        "    while True:\n"
        "        with open('child.alive', 'a') as f:\n"
        "            f.write('x')\n"
        "            f.flush()\n"
        "        time.sleep(0.05)\n"
        "time.sleep(0.1)\n"
        "os._exit(0)\n")
    root = tmp_path / "plugins" / "shadow_watchers"
    package = root / "orphan_observer"
    _write_plugin(root, "orphan_observer", evaluator, timeout_ms=500)
    profile = _write_profile(tmp_path / "profile.json", ["orphan_observer"])
    service = ShadowWatcherService(
        sample=lambda: _sample(),
        profile=load_profile_file(profile, plugin_root=root),
        now_ms=lambda: 1_000_000)
    try:
        service._sample_once()
        child_pid_file = package / "child.pid"
        alive_file = package / "child.alive"
        assert child_pid_file.exists()
        identity = json.loads(
            (package / "identity.json").read_text(encoding="utf-8"))
        assert identity["pgid"] == identity["pid"]
        assert identity["sid"] == identity["pid"]
        assert _wait_until(
            lambda: alive_file.exists() and alive_file.stat().st_size > 0)
        size = alive_file.stat().st_size
        time.sleep(0.25)
        assert alive_file.stat().st_size == size, (
            "orphan grandchild kept running after the evaluator timeout")
        plugin = service.payload()["plugins"][0]
        assert plugin["status"] == "error"
        assert "timeout" in plugin["error"]
    finally:
        # Best-effort cleanup of the whole group, including a leaked grandchild.
        leader_file = package / "leader.pid"
        if leader_file.exists():
            try:
                os.killpg(int(leader_file.read_text()), signal.SIGKILL)
            except (OSError, ValueError):
                pass
        if (package / "child.pid").exists():
            try:
                os.kill(int((package / "child.pid").read_text()), signal.SIGKILL)
            except (OSError, ValueError):
                pass


def test_no_real_or_stale_sample_never_fakes_evidence(tmp_path):
    root = tmp_path / "plugins" / "shadow_watchers"
    _write_plugin(root, "observer", "print('{}')")
    profile = _write_profile(tmp_path / "profile.json", ["observer"])
    loaded = load_profile_file(profile, plugin_root=root)
    for sample in (None, _sample(state={"timestamp_unix_ms": 900_000}),
                   _sample(source="cached:old")):
        service = ShadowWatcherService(
            sample=lambda value=sample: value, profile=loaded,
            now_ms=lambda: 1_000_000)
        service._sample_once()
        plugin = service.payload()["plugins"][0]
        assert plugin["status"] == "unavailable"
        assert plugin["latest_evidence"] is None
        assert plugin["error"]


def test_shadow_watcher_get_route_contract_and_error_is_200_only(monkeypatch):
    platform_root = str(CEREBELLUM_ROOT / "platform")
    if platform_root not in sys.path:
        sys.path.insert(0, platform_root)
    from routes.api_v1_get_mixin import ApiV1GetMixin

    class Handler(ApiV1GetMixin):
        def __init__(self):
            self.sent = None

        def _send(self, status, payload):
            self.sent = (status, payload)

    contract = {"ok": True, "plugins": [{
        "id": "demo_system0_observer", "label": "demo", "status": "idle",
        "latest_evidence": None}]}
    fake = types.ModuleType("server")
    fake._shadow_watchers_payload = lambda: contract
    monkeypatch.setitem(sys.modules, "server", fake)
    handler = Handler()
    assert handler._get_api_v1("/api/v1/shadow-watchers", "") is True
    assert handler.sent == (200, contract)

    def boom():
        raise RuntimeError("secret detail")

    fake._shadow_watchers_payload = boom
    handler._get_api_v1("/api/v1/shadow-watchers", "")
    status, payload = handler.sent
    assert status == 200
    assert payload["ok"] is True and payload["plugins"] == []
    assert "secret detail" not in payload["profile_error"]

    fake._shadow_watchers_payload = lambda: {"ok": True, "plugins": []}
    handler._get_api_v1("/api/v1/shadow-watchers", "")
    assert handler.sent == (200, {"ok": True, "plugins": []})


def test_runtime_default_off_and_enabled_profile_wiring(monkeypatch):
    platform_root = str(CEREBELLUM_ROOT / "platform")
    if platform_root not in sys.path:
        sys.path.insert(0, platform_root)
    from client import runtime

    monkeypatch.delenv(runtime.SHADOW_WATCHER_PROFILE_ENV, raising=False)
    monkeypatch.setattr(runtime, "_shadow_watchers", None)
    assert runtime._shadow_watchers_payload() == {"ok": True, "plugins": []}

    monkeypatch.setenv(
        runtime.SHADOW_WATCHER_PROFILE_ENV,
        "plugins/shadow_watchers/profiles/demo.json")
    now = int(time.time() * 1000)
    live_sample = _sample(
        observed_at_ms=now, state={"timestamp_unix_ms": now - 200})
    samples = []
    monkeypatch.setattr(
        runtime, "_shadow_watcher_sample",
        lambda: samples.append(1) or live_sample)
    # A configured profile is still inert until start_background_services starts
    # it: GET must neither construct the service nor touch the sampler.
    assert runtime._shadow_watchers_payload() == {"ok": True, "plugins": []}
    assert runtime._shadow_watchers is None
    assert samples == []

    service = runtime._shadow_watchers_service()
    try:
        assert service is not None
        assert service.started is False
        assert runtime._shadow_watchers_payload() == {"ok": True, "plugins": []}
        assert samples == []
        assert service.start() is True
        deadline = time.monotonic() + 3
        payload = service.payload()
        while time.monotonic() < deadline:
            payload = runtime._shadow_watchers_payload()
            if payload.get("plugins") and payload["plugins"][0]["status"] == "running":
                break
            time.sleep(0.05)
        plugin = payload["plugins"][0]
        assert plugin["status"] == "running"
        assert plugin["latest_evidence"]["source"] == "system0:state"
        assert plugin["latest_evidence"]["run_id"] == "run-1"
        assert plugin["latest_evidence"]["observed_at_ms"] == now
        assert samples
    finally:
        service.stop()
        monkeypatch.setattr(runtime, "_shadow_watchers", None)


def test_runtime_stop_waits_out_slow_readonly_sample_then_restarts(
        monkeypatch, tmp_path):
    platform_root = str(CEREBELLUM_ROOT / "platform")
    if platform_root not in sys.path:
        sys.path.insert(0, platform_root)
    from client import runtime

    calls = []

    def slow_sample():
        calls.append(1)
        if len(calls) == 1:
            # A production GetState RPC may occupy the sampler for up to 3s.
            time.sleep(1.2)
        return _sample(run_id=f"run-{len(calls)}")

    evaluator = (
        "import json\n"
        "print(json.dumps({'schema': 1, 'ok': True, 'summary': 'ok'}))\n")
    service = _service(tmp_path, ["observer"], evaluator, sample=slow_sample)
    assert service.start() is True
    assert _wait_until(lambda: calls)

    monkeypatch.setattr(runtime, "motion_prewarm",
                        types.SimpleNamespace(stop=lambda: None))
    monkeypatch.setattr(runtime, "_teleop_stop", lambda reason: None)
    monkeypatch.setattr(runtime, "_system0_inputs",
                        types.SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(runtime, "_control_stream",
                        types.SimpleNamespace(stop=lambda: None))
    monkeypatch.setattr(runtime, "_state_projector",
                        types.SimpleNamespace(stop=lambda: None))
    monkeypatch.setattr(runtime, "_background_stop", threading.Event())
    monkeypatch.setattr(runtime, "_upload_queue_stop", None)
    monkeypatch.setattr(runtime, "_finalize_queue_stop", None)
    monkeypatch.setattr(runtime, "_background_threads", [])
    monkeypatch.setattr(runtime, "_background_started", True)
    monkeypatch.setattr(runtime, "_shadow_watchers", service)
    monkeypatch.setattr(runtime, "_plugins", None)
    monkeypatch.setattr(runtime, "_sysmon", None)
    monkeypatch.setattr(runtime, "_command_service", None)
    monkeypatch.setattr(runtime, "_media_relay", None)
    monkeypatch.setattr(runtime, "_observation_service", None)
    try:
        started = time.monotonic()
        runtime.stop_background_services()
        assert time.monotonic() - started >= 1.0
        assert service.started is False
        assert service._thread is None
        # No lingering thread means an immediate boot-time start succeeds.
        assert service.start() is True
        assert _wait_until(lambda: (
            service.payload()["plugins"][0]["latest_evidence"] or {}
        ).get("run_id") == "run-2")
    finally:
        service.stop()


def test_profile_error_is_diagnosed_without_starting(tmp_path):
    loaded = load_profile({PROFILE_ENV: "profiles/does-not-exist.json"})
    assert loaded.enabled is True
    assert loaded.plugins == ()
    service = ShadowWatcherService(sample=lambda: _sample(), profile=loaded)
    assert service.start() is False
    payload = service.payload()
    assert payload["ok"] is True and payload["plugins"] == []
    assert "not readable" in payload["profile_error"]


_MACOS_ONLY = pytest.mark.skipif(
    sys.platform != "darwin", reason="macOS os.posix_spawn evaluator path")


@_MACOS_ONLY
def test_macos_spawn_stays_healthy_under_local_grpc_pressure(
        tmp_path, monkeypatch):
    """Real macOS spawn path under live local gRPC worker threads.

    This is the 5006 shape: gRPC threads are actively serving while the
    shadow sampler repeatedly launches evaluators.  Every one of the 40
    rounds must reach the evaluator and publish fresh evidence; a fork-before-
    exec crash would produce an error or no evidence instead.
    """
    grpc = pytest.importorskip("grpc")
    from concurrent.futures import ThreadPoolExecutor

    class EchoHandler(grpc.GenericRpcHandler):
        def service(self, handler_call_details):
            if handler_call_details.method != "/shadow.test.Echo/Call":
                return None
            return grpc.unary_unary_rpc_method_handler(
                lambda request, context: request,
                request_deserializer=lambda raw: raw,
                response_serializer=lambda raw: raw)

    executor = ThreadPoolExecutor(max_workers=8)
    server = grpc.server(executor)
    server.add_generic_rpc_handlers((EchoHandler(),))
    port = server.add_insecure_port("127.0.0.1:0")
    assert port
    server.start()
    channel = grpc.insecure_channel(f"127.0.0.1:{port}")
    call = channel.unary_unary(
        "/shadow.test.Echo/Call",
        request_serializer=lambda raw: raw,
        response_deserializer=lambda raw: raw)
    stop = threading.Event()
    started = threading.Event()
    worker_errors = []

    def rpc_worker():
        try:
            call(b"warmup", timeout=2.0)
            started.set()
            while not stop.is_set():
                call(b"x", timeout=1.0)
        except Exception as exc:  # noqa: BLE001 - worker load is best effort
            worker_errors.append(exc)

    workers = [threading.Thread(target=rpc_worker, daemon=True)
               for _ in range(3)]
    for worker in workers:
        worker.start()
    try:
        assert started.wait(3.0), "local gRPC worker never became active"
        assert not worker_errors, worker_errors
        evaluator = (
            "import json, sys\n"
            "req = json.load(sys.stdin)\n"
            "print(json.dumps({'schema': 1, 'ok': True,\n"
            "                  'summary': req['run_id']}))\n")
        service = _service(tmp_path, ["observer"], evaluator, timeout_ms=2000)
        current = {"run_id": "run-0"}
        service.sample = lambda: _sample(run_id=current["run_id"])
        real_spawn = os.posix_spawn
        spawn_calls = []

        def counting_spawn(*args, **kwargs):
            spawn_calls.append(1)
            return real_spawn(*args, **kwargs)

        monkeypatch.setattr(os, "posix_spawn", counting_spawn)
        for index in range(40):
            current["run_id"] = f"run-{index}"
            service._sample_once()
            plugin = service.payload()["plugins"][0]
            assert plugin["status"] == "running", plugin
            assert plugin["latest_evidence"]["run_id"] == f"run-{index}"
            assert plugin["latest_evidence"]["summary"] == f"run-{index}"
        assert len(spawn_calls) == 40
        print(
            "macOS spawn stress: 40/40 posix_spawn calls and 40/40 valid "
            "evidence rows; 0 pre-exec failures")
    finally:
        stop.set()
        for worker in workers:
            worker.join(timeout=2.0)
        channel.close()
        server.stop(grace=0)
        executor.shutdown(wait=False, cancel_futures=True)


@_MACOS_ONLY
def test_macos_spawn_closes_inherited_fds_and_keeps_cwd_env_and_flags(
        tmp_path, monkeypatch):
    """The real spawn must not leak a deliberately inheritable host FD."""
    monkeypatch.setenv("SHADOW_HOST_SECRET", "host-only-value")
    secret = tmp_path / "host-secret.bin"
    secret.write_bytes(b"SHADOW-HOST-FD")
    secret_fd = os.open(secret, os.O_RDONLY)
    os.set_inheritable(secret_fd, True)
    assert secret_fd > 2

    evaluator = (
        "import json, os, stat, sys\n"
        "leaked = []\n"
        "for name in sorted(os.listdir('/dev/fd')):\n"
        "    try:\n"
        "        fd = int(name)\n"
        "    except ValueError:\n"
        "        continue\n"
        "    if fd <= 2:\n"
        "        continue\n"
        "    try:\n"
        "        info = os.fstat(fd)\n"
        "    except OSError:\n"
        "        continue\n"
        "    if not stat.S_ISREG(info.st_mode):\n"
        "        continue\n"
        "    try:\n"
        "        data = os.read(fd, 256)\n"
        "    except OSError:\n"
        "        continue\n"
        "    if b'SHADOW-HOST-FD' in data:\n"
        "        leaked.append(fd)\n"
        "report = {\n"
        "    'cwd': os.getcwd(),\n"
        "    'argv': sys.argv,\n"
        "    'uid': os.getuid(),\n"
        "    'gid': os.getgid(),\n"
        "    'isolated': bool(sys.flags.isolated),\n"
        "    'dont_write_bytecode': bool(sys.dont_write_bytecode),\n"
        "    'env_keys': sorted(os.environ),\n"
        "    'leaked_fd_data': leaked,\n"
        "}\n"
        "with open('report.json', 'w') as handle:\n"
        "    json.dump(report, handle)\n"
        "print(json.dumps({'schema': 1, 'ok': True, 'summary': 'fd ok'}))\n")
    service = _service(tmp_path, ["observer"], evaluator)
    try:
        service._sample_once()
    finally:
        os.close(secret_fd)
    plugin = service.payload()["plugins"][0]
    assert plugin["status"] == "running", plugin
    assert plugin["latest_evidence"]["summary"] == "fd ok"
    package = tmp_path / "plugins" / "shadow_watchers" / "observer"
    report = json.loads((package / "report.json").read_text(encoding="utf-8"))
    assert report["cwd"] == str(package.resolve())
    assert report["argv"] == [str((package / "evaluator.py").resolve())]
    assert report["uid"] == os.getuid()
    assert report["gid"] == os.getgid()
    assert report["isolated"] is True
    assert report["dont_write_bytecode"] is True
    assert report["leaked_fd_data"] == []
    assert "SHADOW_HOST_SECRET" not in report["env_keys"]
    assert {"PATH", "PYTHONIOENCODING", "LANG"} <= set(report["env_keys"])


@_MACOS_ONLY
def test_macos_spawn_launch_error_keeps_errno_diagnostic(tmp_path, monkeypatch):
    service = _service(tmp_path, ["observer"], "print('{}')")
    sample, error = service._validated_sample(_sample())
    assert sample is not None and error is None

    def fail_spawn(*args, **kwargs):
        raise OSError(errno.ENOENT, "spawn failed")

    monkeypatch.setattr(os, "posix_spawn", fail_spawn)
    summary, error = service._evaluate(service._states[0].spec, sample)
    assert summary is None
    assert error.startswith("evaluator launch failed")
    assert "ENOENT" in error


@_MACOS_ONLY
def test_macos_bootstrap_script_failure_reports_child_exit(tmp_path):
    service = _service(tmp_path, ["observer"], "print('{}')")
    entry = service._states[0].spec.entry
    entry.unlink()
    service._sample_once()
    plugin = service.payload()["plugins"][0]
    assert plugin["status"] == "error"
    assert "exited 2" in plugin["error"]
