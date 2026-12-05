"""Bounded single-use motion prewarm worker.

These are real process tests: the child is an ordinary Python process and the
fake entry module never touches robot/hardware.  The one real-entry test only
imports ``motion_loop`` and asserts no ToolsetBridge/artifact side effects before
assignment.
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import textwrap
import threading
import time

import pytest

PLATFORM = pathlib.Path(__file__).resolve().parents[1]
ROBOT_SRC = PLATFORM.parent / "robot" / "src"

from launch import motion_prewarm  # noqa: E402


def _write_module(directory: pathlib.Path, name: str, body: str) -> pathlib.Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.py"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


def _base_env(module_dir: pathlib.Path) -> dict:
    env = os.environ.copy()
    env.pop("CEREBELLUM_PREWARM_READY_FD", None)
    paths = [str(module_dir), str(PLATFORM), str(ROBOT_SRC)]
    existing = env.get("PYTHONPATH", "")
    if existing:
        paths.extend(existing.split(os.pathsep))
    env["PYTHONPATH"] = os.pathsep.join(paths)
    return env


def _pool(tmp_path: pathlib.Path, module_dir: pathlib.Path, **kwargs) -> motion_prewarm.Pool:
    return motion_prewarm.Pool(
        python=sys.executable,
        cwd=str(PLATFORM),
        base_env=_base_env(module_dir),
        diag_dir=str(tmp_path / "diag"),
        ready_timeout_s=kwargs.pop("ready_timeout_s", 5.0),
        assign_timeout_s=kwargs.pop("assign_timeout_s", 3.0),
        **kwargs,
    )


BASIC_ENTRY = """
import json
import os
import sys

os.environ.setdefault("PREWARM_IMPORT_DEFAULT", "from-import")
_mark = os.environ.get("PREWARM_IMPORT_MARK")
if _mark:
    with open(_mark, "w", encoding="utf-8") as handle:
        handle.write("imported")

def main():
    payload = {
        "argv": sys.argv,
        "cwd": os.getcwd(),
        "token": os.environ.get("PREWARM_TEST_TOKEN"),
        "token_match": (
            os.environ.get("CEREBELLUM_COMMAND_TOKEN")
            == os.environ.get("PREWARM_EXPECT_TOKEN")
        ),
        "owner": os.environ.get("CEREBELLUM_COMMAND_OWNER"),
        "device": os.environ.get("CEREBELLUM_MOTION_ADDR"),
        "follow": os.environ.get("RAP_FOLLOW_CONFIG"),
        "vla_log": os.environ.get("CEREBELLUM_MOTION_VLA_LOG_PATH"),
        "import_default": os.environ.get("PREWARM_IMPORT_DEFAULT"),
        "import_mark": os.environ.get("PREWARM_IMPORT_MARK"),
    }
    print(json.dumps(payload, sort_keys=True))
    print("stderr:" + str(os.environ.get("PREWARM_TEST_STDERR")), file=sys.stderr)
    return int(os.environ.get("PREWARM_TEST_EXIT", "0"))
"""


def _claim_args(tmp_path, name="run"):
    run_dir = tmp_path / name
    run_dir.mkdir(parents=True, exist_ok=True)
    return {
        "argv": [
            "motion_loop.py",
            "--task", "pick",
            "--cycles", "1",
            "--stop-file", str(run_dir / "stop"),
            "--pause-file", str(run_dir / "pause"),
            "--takeover-file", str(run_dir / "takeover"),
            "--takeover-ack-file", str(run_dir / "takeover-ack"),
            "--hold-file", str(run_dir / "hold"),
            "--vla-backend", "default-vla",
            "--vla-uri", "ws://vla.invalid:9",
            "--image-passing-mode", "base64",
            "--plan-file", str(run_dir / "plan.json"),
            "--runtime-file", str(run_dir / "runtime_overrides.json"),
        ],
        "cwd": str(run_dir),
        "log_path": str(run_dir / "vla.log"),
        "run_id": name,
    }


def _wait_until(predicate, timeout=5.0, interval=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def test_real_motion_loop_imports_only_without_bridge_side_effects(tmp_path):
    """Real motion_loop preimport must not construct ToolsetBridge/artifacts."""
    module_dir = tmp_path / "mod"
    module_dir.mkdir()
    base = _base_env(module_dir)
    base["CEREBELLUM_ROBOT_ARTIFACT_DIR"] = str(tmp_path / "robot-artifacts")
    base["CEREBELLUM_ROBOT_SERVER_LOG_PATH"] = str(
        tmp_path / "robot-artifacts" / "mcp_calls.jsonl")
    base["CEREBELLUM_DATA_ROOT"] = str(tmp_path / "data")
    pool = motion_prewarm.Pool(
        python=sys.executable,
        cwd=str(PLATFORM),
        base_env=base,
        diag_dir=str(tmp_path / "diag"),
        entry_module="motion_loop",
        ready_timeout_s=30.0,
    )
    try:
        assert pool.start()
        ready = pool.wait_ready(30.0)
        if not ready:
            tail = pool.last_diagnostic_tail()
            if (not (ROBOT_SRC / "cerebellum_robot").is_dir()
                    or "ModuleNotFoundError" in tail
                    or "ImportError" in tail
):
                pytest.skip(f"real motion_loop import unavailable here: {tail[:300]}")
            pytest.fail(f"real motion_loop prewarm did not become ready: {tail[:600]}")
        snapshot = pool.snapshot()
        assert snapshot["ready"] is True
        assert snapshot["import_ms"] is not None and snapshot["import_ms"] >= 0.0
        # ToolsetBridge.__init__ creates ArtifactStore under this directory.  It
        # must not exist while the standby is only imported and waiting.
        assert not (tmp_path / "robot-artifacts").exists()
        assert not (tmp_path / "data" / "groundings").exists()
    finally:
        pool.close()


def test_claim_binds_exact_per_run_env_argv_cwd_and_log(tmp_path):
    module_dir = tmp_path / "mod"
    _write_module(module_dir, "fake_entry", BASIC_ENTRY)
    base = _base_env(module_dir)
    import_mark = tmp_path / "import-mark"
    base["PREWARM_IMPORT_MARK"] = str(import_mark)
    pool = motion_prewarm.Pool(
        python=sys.executable,
        cwd=str(PLATFORM),
        base_env=base,
        diag_dir=str(tmp_path / "diag"),
        entry_module="fake_entry",
        ready_timeout_s=5.0,
        assign_timeout_s=3.0,
    )
    try:
        assert pool.start()
        assert pool.wait_ready(5.0)
        assert import_mark.read_text(encoding="utf-8") == "imported"
        claim_args = _claim_args(tmp_path)
        assert not os.path.exists(claim_args["log_path"]), "no log before assignment"

        run_env = dict(base)
        # Deliberately change/remove standby-only values: the child must replace
        # the environment wholesale with this run's env.
        run_env.pop("PREWARM_IMPORT_MARK", None)
        run_env.update({
            "PREWARM_TEST_TOKEN": "run-token",
            "PREWARM_TEST_STDERR": "run-stderr",
            "PREWARM_TEST_EXIT": "3",
            "PREWARM_EXPECT_TOKEN": "owner-secret",
            "CEREBELLUM_MOTION_ADDR": "127.0.0.1:54321",
            "CEREBELLUM_COMMAND_OWNER": "owner-run-1",
            "CEREBELLUM_COMMAND_TOKEN": "owner-secret",
            "RAP_FOLLOW_CONFIG": str(claim_args["cwd"]) + "/follow.json",
            "CEREBELLUM_MOTION_VLA_LOG_PATH": str(claim_args["cwd"]) + "/robot_rpc.jsonl",
        })
        claimed = pool.claim(env=run_env, **claim_args)
        assert claimed is not None
        assert claimed.proc.wait(timeout=10) == 3
        assert claimed.proc.poll() == 3

        lines = pathlib.Path(claim_args["log_path"]).read_text(
            encoding="utf-8").splitlines()
        payload = json.loads(lines[0])
        assert payload["argv"] == claim_args["argv"]
        assert os.path.realpath(payload["cwd"]) == os.path.realpath(claim_args["cwd"])
        assert payload["token"] == "run-token"
        assert payload["device"] == "127.0.0.1:54321"
        assert payload["owner"] == "owner-run-1"
        assert payload["token_match"] is True
        assert payload["follow"] == str(claim_args["cwd"]) + "/follow.json"
        assert payload["vla_log"] == str(claim_args["cwd"]) + "/robot_rpc.jsonl"
        assert payload["import_mark"] is None
        # Import-time setdefault must survive into main() exactly as it would
        # in a cold process.
        assert payload["import_default"] == "from-import"
        assert lines[1] == "stderr:run-stderr", "stdout and stderr share the run log"
    finally:
        pool.close()


def test_one_ready_worker_is_claimed_once_under_concurrency(tmp_path):
    module_dir = tmp_path / "mod"
    _write_module(module_dir, "fake_entry", BASIC_ENTRY)
    pool = _pool(tmp_path, module_dir, entry_module="fake_entry")
    try:
        assert pool.start()
        assert pool.wait_ready(5.0)
        barrier = threading.Barrier(6)
        results = []
        lock = threading.Lock()

        def worker(index):
            barrier.wait(timeout=5)
            args = _claim_args(tmp_path, name=f"concurrent-{index}")
            env = dict(_base_env(module_dir))
            env["PREWARM_TEST_EXIT"] = "0"
            result = pool.claim(env=env, **args)
            with lock:
                results.append(result)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        claims = [item for item in results if item is not None]
        assert len(claims) == 1, f"exactly one claim expected, got {len(claims)}"
        assert claims[0].proc.wait(timeout=10) == 0
        assert pool.spawn_count == 1, "cold fallbacks must not spawn a second process"
        assert pool.snapshot()["pid"] is None
    finally:
        pool.close()


def test_dead_standby_cold_falls_back_without_second_process(tmp_path):
    module_dir = tmp_path / "mod"
    _write_module(module_dir, "fake_entry", BASIC_ENTRY)
    pool = _pool(tmp_path, module_dir, entry_module="fake_entry")
    try:
        assert pool.start()
        assert pool.wait_ready(5.0)
        standby = pool._standby
        assert standby is not None
        standby.proc.kill()
        standby.proc.wait(timeout=5)
        args = _claim_args(tmp_path, name="dead")
        assert pool.claim(env=dict(_base_env(module_dir)), **args) is None
        assert pool.spawn_count == 1
        assert pool.snapshot()["pid"] is None
    finally:
        pool.close()


def test_initializing_standby_cold_falls_back_and_is_cancelled(tmp_path):
    module_dir = tmp_path / "mod"
    _write_module(module_dir, "slow_entry", """
        import os
        import time

        _mark = os.environ.get("PREWARM_IMPORT_MARK")
        if _mark:
            with open(_mark, "w", encoding="utf-8") as handle:
                handle.write("importing")
        time.sleep(2.0)

        def main():
            return 0
    """)
    base = _base_env(module_dir)
    base["PREWARM_IMPORT_MARK"] = str(tmp_path / "importing")
    pool = motion_prewarm.Pool(
        python=sys.executable,
        cwd=str(PLATFORM),
        base_env=base,
        diag_dir=str(tmp_path / "diag"),
        entry_module="slow_entry",
        ready_timeout_s=10.0,
    )
    try:
        assert pool.start()
        assert _wait_until(lambda: (tmp_path / "importing").exists(), 5.0)
        assert pool.wait_ready(0.01) is False
        snapshot = pool.snapshot()
        assert snapshot["pid"] is not None and snapshot["ready"] is False
        standby = pool._standby
        args = _claim_args(tmp_path, name="initializing")
        assert pool.claim(env=dict(base), **args) is None
        assert standby.proc.wait(timeout=5) is not None
        assert pool.spawn_count == 1
        assert pool.snapshot()["pid"] is None
    finally:
        pool.close()


def test_uncertain_assignment_raises_and_never_cold_launches(tmp_path, monkeypatch):
    module_dir = tmp_path / "mod"
    _write_module(module_dir, "fake_entry", BASIC_ENTRY)
    pool = _pool(tmp_path, module_dir, entry_module="fake_entry")
    try:
        assert pool.start()
        assert pool.wait_ready(5.0)
        standby = pool._standby
        assert standby is not None
        real_write = motion_prewarm._write_assignment
        def write_then_fail(stream, data, deadline):
            real_write(stream, data, deadline)
            raise OSError("simulated failure after complete job delivery")
        monkeypatch.setattr(motion_prewarm, "_write_assignment", write_then_fail)
        args = _claim_args(tmp_path, name="uncertain")
        env = dict(_base_env(module_dir))
        env["PREWARM_TEST_EXIT"] = "0"
        with pytest.raises(motion_prewarm.PrewarmAssignmentError):
            pool.claim(env=env, **args)
        # The pool must not spawn a cold replacement for this run.
        assert pool.spawn_count == 1
        assert standby.proc.poll() is not None
        assert pool.snapshot()["pid"] is None
    finally:
        pool.close()


def test_close_and_stdin_eof_reap_idle_standby(tmp_path):
    module_dir = tmp_path / "mod"
    _write_module(module_dir, "fake_entry", BASIC_ENTRY)
    pool = _pool(tmp_path, module_dir, entry_module="fake_entry")
    try:
        assert pool.start()
        assert pool.wait_ready(5.0)
        standby = pool._standby
        assert standby is not None and standby.proc.poll() is None
        pool.close()
        assert standby.proc.wait(timeout=5) is not None
        assert not os.path.exists(standby.diag_path)
    finally:
        pool.close()

    # Simulate a parent crash: stdin pipe EOF with no close RPC.
    pool = _pool(tmp_path, module_dir, entry_module="fake_entry")
    try:
        assert pool.start()
        assert pool.wait_ready(5.0)
        standby = pool._standby
        assert standby is not None
        standby.proc.stdin.close()
        assert standby.proc.wait(timeout=5) == 0
    finally:
        pool.close()


def test_replenish_does_not_spawn_while_motion_is_active(tmp_path):
    module_dir = tmp_path / "mod"
    _write_module(module_dir, "fake_entry", BASIC_ENTRY)
    active = {"value": False}
    pool = motion_prewarm.Pool(
        python=sys.executable,
        cwd=str(PLATFORM),
        base_env=_base_env(module_dir),
        diag_dir=str(tmp_path / "diag"),
        entry_module="fake_entry",
        ready_timeout_s=5.0,
        replenish_delay_s=0.05,
        is_motion_active=lambda: active["value"],
    )
    try:
        assert pool.start()
        assert pool.wait_ready(5.0)
        args = _claim_args(tmp_path, name="active-run")
        env = dict(_base_env(module_dir))
        env["PREWARM_TEST_EXIT"] = "0"
        claimed = pool.claim(env=env, **args)
        assert claimed is not None
        assert claimed.proc.wait(timeout=10) == 0

        active["value"] = True
        assert pool.replenish() is True
        assert _wait_until(lambda: not pool.snapshot()["spawning"], 3.0)
        assert pool.snapshot()["pid"] is None
        assert "motion active" in pool.snapshot()["error"]

        active["value"] = False
        assert pool.replenish() is True
        assert pool.wait_ready(5.0)
        assert pool.snapshot()["pid"] is not None
    finally:
        pool.close()


def test_claimed_worker_keeps_popen_lifecycle_and_stop_sentinel(tmp_path):
    module_dir = tmp_path / "mod"
    _write_module(module_dir, "sentinel_entry", """
        import os
        import sys
        import time

        def _arg(name):
            return sys.argv[sys.argv.index(name) + 1]

        def main():
            with open(os.environ["PREWARM_PID_MARK"], "w", encoding="utf-8") as handle:
                handle.write(str(os.getpid()))
            stop_file = _arg("--stop-file")
            while not os.path.exists(stop_file):
                time.sleep(0.02)
            return 0
    """)
    pool = _pool(tmp_path, module_dir, entry_module="sentinel_entry")
    try:
        assert pool.start()
        assert pool.wait_ready(5.0)
        run_dir = tmp_path / "stop-run"
        run_dir.mkdir()
        stop_file = run_dir / "stop"
        mark = run_dir / "pid"
        log_path = run_dir / "vla.log"
        env = dict(_base_env(module_dir))
        env["PREWARM_PID_MARK"] = str(mark)
        claimed = pool.claim(
            argv=["motion_loop.py", "--stop-file", str(stop_file)],
            env=env,
            cwd=str(run_dir),
            log_path=str(log_path),
            run_id="stop-run",
        )
        assert claimed is not None
        assert isinstance(claimed.proc.pid, int) and claimed.proc.pid > 0
        assert _wait_until(lambda: mark.exists(), 5.0)
        assert claimed.proc.poll() is None
        # Closing the idle pool must not touch an already-claimed worker: the
        # existing run lifecycle owns it from ASSIGNED onward.
        pool.close()
        assert claimed.proc.poll() is None
        stop_file.write_text("", encoding="utf-8")
        assert claimed.proc.wait(timeout=5) == 0
        assert claimed.proc.poll() == 0
    finally:
        pool.close()


def test_environment_opt_out_never_starts_standby(tmp_path, monkeypatch):
    module_dir = tmp_path / "mod"
    _write_module(module_dir, "fake_entry", BASIC_ENTRY)
    motion_prewarm.stop()
    monkeypatch.setenv("CEREBELLUM_MOTION_PREWARM", "0")
    started = motion_prewarm.start(
        python=sys.executable,
        cwd=str(PLATFORM),
        base_env=_base_env(module_dir),
        diag_dir=str(tmp_path / "diag"),
        entry_module="fake_entry",
    )
    try:
        assert started is False
        assert motion_prewarm.is_started() is False
    finally:
        motion_prewarm.stop()
