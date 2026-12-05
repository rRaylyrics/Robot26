"""One Isaac owner thread; RAP communicates over a private local socket."""
import argparse
import importlib
import importlib.metadata
import os
from pathlib import Path
import socket
import select
import time
import sys
import traceback

from .constants import IDLE_CAPTURE_PERIOD_S
from .transport import receive, send

METHODS = {
    "reset", "plan", "prepare", "tick", "feedback", "hold", "close", "set_episode_budget",
}


def launch(device, output):
    version = importlib.metadata.version("isaacsim")
    if version.startswith("6.1."):
        from .isaac61 import activate
        activate()
    elif not version.startswith("5.1."):
        raise RuntimeError(f"Isaac Sim 5.1 or 6.1 required; found {version}")
    # Resolve native namespaces before Kit loads its own top-level utils package.
    importlib.import_module("env.global_configs")
    importlib.import_module("utils.load_file")
    from isaaclab.app import AppLauncher
    from env.camera_manager.capture.render_sync import add_zero_delay_kit_args
    kit = Path(output).resolve() / "kit"
    kit.mkdir(parents=True, exist_ok=True)
    args = argparse.Namespace(headless=True, enable_cameras=True, device=device, multi_gpu=False,
        kit_args=f"--portable-root {kit} --/app/allowRoot=true --/plugins/carb.tasking.plugin/threadCount=8")
    add_zero_delay_kit_args(args)
    options = vars(args)
    if os.environ.get("ROBODOJO_EXPERIENCE"):
        options["experience"] = os.environ["ROBODOJO_EXPERIENCE"]
    app = AppLauncher(**options).app
    try:
        from isaacsim.core.utils.extensions import enable_extension
        enable_extension("isaacsim.sensors.camera")
        enable_extension("isaacsim.replicator.behavior")
        import carb
        settings = carb.settings.get_settings()
        settings.set_bool("/app/useFabricSceneDelegate", False)
        settings.set_bool("/rtx/hydra/readTransformsFromFabricInRenderDelegate", False)
        settings.set_bool("/physics/updateToUsd", True)
    except BaseException:
        app.close()
        raise
    return app


def publish(frames, engine, *, recordable=False):
    started = time.monotonic()
    try:
        snapshot = engine.snapshot()
    except Exception as exc:
        snapshot = {"arms": {}, "env": engine.env_state(), "camera_error": str(exc),
                    "timestamp_unix_ns": time.time_ns()}
    snapshot["recordable"] = recordable
    snapshot["capture_duration_ms"] = (time.monotonic() - started) * 1000
    try:
        frames.publish(snapshot)
    except ValueError as exc:
        # An oversized camera frame must not turn executed motion into a retry.
        snapshot.pop("rgb", None)
        snapshot.pop("depth", None)
        snapshot["camera_error"] = str(exc)
        frames.publish(snapshot)
    return snapshot


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--fd", type=int, required=True)
    parser.add_argument("--frames-fd", type=int, required=True)
    parser.add_argument("--root", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--task", default="stack_bowls")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--device", default="cuda:0")
    args = parser.parse_args()
    root = Path(args.root).resolve()
    sys.path[:0] = [str(root), str(root / "XPolicyLab")]
    sock = socket.socket(fileno=args.fd)
    from .frames import Frames
    frames = Frames(args.frames_fd)
    app = engine = None
    try:
        app = launch(args.device, args.output)
        from .engine import RoboDojoEngine
        engine = RoboDojoEngine(app, root, args.output, args.task, args.seed, args.device)
        first = publish(frames, engine)
        if first.get("camera_error"):
            raise RuntimeError(first["camera_error"])
        send(sock, {"ok": True, "result": engine.describe()})
        last_capture = time.monotonic()
        while True:
            if not select.select([sock], [], [], max(0, IDLE_CAPTURE_PERIOD_S - (time.monotonic() - last_capture)))[0]:
                # Count rendering time within the frame period, not on top of it.
                last_capture = time.monotonic()
                if engine.ready:
                    publish(frames, engine)
                continue
            request = receive(sock)
            method = request["method"]
            try:
                if method not in METHODS:
                    raise ValueError("unknown worker method")
                if method == "reset":
                    state = engine.env_state()
                    state.update(ready=False, error="environment is resetting")
                    frames.publish({"env": state})
                result = getattr(engine, method)(**request["params"])
                if method == "reset":
                    result["completion"] = engine.completion
                if method in ("tick", "reset", "hold", "set_episode_budget"):
                    snapshot = publish(frames, engine, recordable=method == "tick")
                    if method == "tick" and (result["done"] or result["action_complete"] or result.get("needs_tracking_feedback")) and snapshot["arms"]:
                        result["feedback"] = engine.feedback(measured=snapshot["arms"])
                    last_capture = time.monotonic()
                send(sock, {"ok": True, "result": result})
            except Exception as exc:
                traceback.print_exc()
                if method == "reset":
                    if engine.ready:
                        publish(frames, engine)
                    else:
                        frames.publish({"env": engine.env_state()})
                send(sock, {"ok": False, "type": type(exc).__name__, "error": str(exc)})
            if method == "close":
                break
    except (EOFError, BrokenPipeError):
        pass
    except Exception as exc:
        traceback.print_exc()
        try:
            send(sock, {"ok": False, "error": str(exc)})
        except OSError:
            pass
        raise
    finally:
        try:
            if engine:
                engine.close()
        finally:
            if app:
                app.close()
            frames.close()
            sock.close()


if __name__ == "__main__":
    main()
