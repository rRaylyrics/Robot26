from unittest.mock import Mock

import pytest

import memory_lane
from output_language import OUTPUT_LANGUAGES


@pytest.mark.parametrize(
    ("locale", "label"),
    list(OUTPUT_LANGUAGES.items()),
)
def test_monitor_uses_run_language_for_every_generation(monkeypatch, tmp_path, locale, label):
    model = Mock(return_value=("response", .1, "stop"))
    monkeypatch.setattr(memory_lane, "k3_call", model)
    lane = memory_lane.MemoryLane(
        instruction="把杯子放到左边", output_locale=locale,
        vlm_base_url="http://monitor", vlm_model="vlm", vlm_api_key="",
        thinking=lambda _: False, robot_address="", stop_file=tmp_path / "stop",
        frame_provider=lambda _: [],
    )

    for stage, structured in [("mid", False), ("mid", True), ("long", True)]:
        original = [{"type": "text", "text": "Original instruction or evidence"}]
        lane._summary_call(stage, original, budget=512, json_object=structured)
        sent = model.call_args.args[3][-1]["text"]
        assert f"Output language: {label} ({locale})" in sent
        assert "JSON keys, enum values" in sent
        assert original[-1]["text"] == "Original instruction or evidence"
        assert model.call_args.kwargs["json_object"] is structured
