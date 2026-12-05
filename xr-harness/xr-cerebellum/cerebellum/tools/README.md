# Platform development and acceptance tools

English | [中文](README.zh.md)

This directory houses platform tools originally under `tools/`. Run the commands from `xr-cerebellum/` in a Python environment with `requirements-platform.txt` and test dependencies installed.

| Entry point | Purpose |
|---|---|
| `install_rap_provider.py` | Generate a validated RAP provider manifest without starting or stopping a runtime, selecting a device, or issuing motion. |
| `check_rap_registry.py` | Validate multi-device connection configuration. The default leaves files untouched and does not connect to a robot. |
| `bench_watcher_runner.py`, `eval_causal_replay.py`, `xr_causal_observe.py` | Evaluate the Watcher and replay observations from archives. Supply the relevant external data and model settings. |
| `acceptance/` | Recording audit, offline replay, isolated Mock acceptance, and tests. Dated reports record historical results. |

Display configuration tool options.

```sh
python cerebellum/tools/install_rap_provider.py --help
python cerebellum/tools/check_rap_registry.py --help
```

Run tool regressions.

```sh
PYTHONPATH=cerebellum:cerebellum/platform:cerebellum/robot/src \
  python -m pytest -q cerebellum/tools
```

Provide the official Watcher benchmark reader to run its tests. Tests that require it skip when it is missing. Real-model evaluation requires an explicit archive and model. The old `acceptance/mock_task.py` was retired with the embedded RAP v2 snapshot. Current integration uses an independent service built from the pinned RAP component.

Platform capability discovery tests use synthetic RoboVerse RAP Describe samples from `cerebellum/platform/tests/fixtures/roboverse/`.
