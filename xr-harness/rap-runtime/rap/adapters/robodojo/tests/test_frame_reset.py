import gzip
import json

import pytest

from rap.adapters.robodojo.replay import load_prefix


def clip(tmp, name, episode, start, frames, parent=None, version=2):
    path = tmp / "recordings" / name
    path.mkdir(parents=True)
    env = dict(episode_id=episode, steps=start, task="stack_blocks", seed=1)
    (path / "recording.json").write_text(json.dumps(dict(state_trace=dict(status="saved", frames=frames))))
    with gzip.open(path / "states.jsonl.gz", "wt") as f:
        print(json.dumps(dict(schema_version=version, recording_id=name, upstream_revision="rev",
                              simulator_version="sim", parent=parent, env=env)), file=f)
        for i in range(frames):
            step = start + i + 1
            print(json.dumps(dict(frame_index=i, env=dict(env, steps=step, done=False),
                                  drive={"control": step})), file=f)


def test_frame_restore_follows_only_selected_prefix_across_branches(tmp_path):
    a, b = "a"*32, "b"*32
    clip(tmp_path, a, "original", 0, 10)
    clip(tmp_path, b, "branch", 5, 4, parent=dict(recording_id=a, frame_index=4))
    target, drives = load_prefix(tmp_path, b, 1, "rev", "sim")
    assert target["env"]["steps"] == 7
    assert [d["control"] for d in drives] == list(range(1, 8))


@pytest.mark.parametrize("index", [-1, 1.5, True, 2])
def test_frame_restore_rejects_invalid_index(tmp_path, index):
    clip(tmp_path, "a"*32, "original", 0, 2)
    with pytest.raises(ValueError):
        load_prefix(tmp_path, "a"*32, index, "rev", "sim")


def test_frame_restore_rejects_missing_ancestry_and_old_analysis_traces(tmp_path):
    clip(tmp_path, "a"*32, "original", 0, 2, version=1)
    clip(tmp_path, "b"*32, "original", 3, 2)
    for name, message in [("a"*32, "no replay controls"), ("b"*32, "earlier action"), ("../outside", "invalid recording_id")]:
        with pytest.raises(ValueError, match=message):
            load_prefix(tmp_path, name, 0, "rev", "sim")
