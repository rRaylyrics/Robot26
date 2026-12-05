# Reproducible offline watcher-v2 evaluation

Provide an authorized Watcher v2 dataset outside the source tree. Score subtask and task separately and keep labels out of inference.

`cerebellum/tools/bench_watcher_runner.py` takes inputs from a downloaded release and sends the **real images** through this project's actual Link judge. It is read-only on real robotics: no movement command or live position fetch is permitted. Existing model credentials are obtained from the existing settings store, never embedded in output.

## Important reader constraint

The official `Release` caches `ZipFile` handles. Never access the same handle concurrently without owning a lock. `LockedRelease` serializes reads and validates the ZIP member's size and CRC. This keeps two worker requests from overwriting an active file pointer, or returning a wrong neighboring view as the referenced frame.

Verify this layer **before** every new replay/evaluation protocol:

```sh
PYTHONPATH=tools:$WATCHER_BENCH_ROOT/src \
  python -m pytest -q cerebellum/tools/test_bench_watcher_runner.py
```

It proves 160 concurrent reads of a deliberately shared archive return exactly their requested bytes, missing files aren't replaced, and damaged members raise an explicit decode error.

## Run two complementary baselines or a candidate

`INITIAL_FRAME=off` tests the current-only baseline. `INITIAL_FRAME=instruction` supplies the same INPUT source's declared initial reference beforehand, not as a fake previous event. Both remain completely within the offline benchmark frame contract and do not use future points. Do not mix in optional experimental prompt additions or say they helped unless they are actually enabled and measured.

Set `WATCHER_BENCH_ROOT`, `WATCHER_RELEASE`, and `WATCHER_RUN` to your local directories. With the platform virtual environment active, run:

```sh
CEREBELLUM_DATA_ROOT=$CEREBELLUM_DATA_ROOT \
INITIAL_FRAME=off RELATION_POLICY=0 FULL_GOAL_LIST=0 \
PYTHONPATH=tools:cerebellum/platform \
  python cerebellum/tools/bench_watcher_runner.py \
  --release $WATCHER_RELEASE \
  --out $WATCHER_RUN \
  --goal both --workers 4
```

For another controlled variant use a separate output directory and workers=4, or compare only after both are complete. If resuming, completed point IDs are read and not run twice; errors are stored separately. Verify the target count gives every point exactly once and no request errors before running the scorer.

```sh
PYTHONPATH=$WATCHER_BENCH_ROOT/src \
  python $WATCHER_BENCH_ROOT/bin/wb score \
  $WATCHER_RUN/predictions.jsonl \
  --release $WATCHER_RELEASE \
  --goal both --json
```

Use `--goal subtask` and `--goal task` for per-segment paired compare. With an actual candidate, preserve the exact model, initial-frame, source ZIP, prompt variant, runner, and job settings. Selected one-case successes aren't a benchmarking score, and stochastic repeated output differences are not automatically attributed to an inserted rule.

Older directories before `verified-*` were testing the unsafe shared archive reader. They remain retained as **flawed diagnostic outputs**, not validated favoritism or production acceptance. Do not certify an improvement by comparing to them without documenting that evaluation limitation.

## Performance acceptance

The full pending score is only acceptable when the resulting metrics really support the objective. Completion recall matters, but so do ongoing precision (especially long horizon), false-completion, and all mistake categories such as `operate`, `logic`, `engage`, `release`, and `side_effect`. A high ongoing rate or a few good examples are not, alone, a demonstration of a better Watcher. Existing release/security gates cannot be weakened simply to raise a numeric quantity.
