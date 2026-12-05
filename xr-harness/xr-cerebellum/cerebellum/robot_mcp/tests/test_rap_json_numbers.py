import math

from robot_toolset_mcp.rap_client import as_dict
from robot_toolset_mcp.rap_protocol import rap_pb2 as pb


def test_camera_negative_zero_is_json_safe_without_changing_other_values():
    frame = pb.DataFrame()
    sample = frame.samples.add(timestamp_unix_ns=1793204560663733776)
    sample.values.update({"T_world_camera": [[-0.0, 0.0, -0.25, 1.0]],
                          "nested": {"zero": -0.0}, "ready": True, "label": "-0.0"})
    result = as_dict(frame)["samples"][0]
    assert result["timestamp_unix_ns"] == "1793204560663733776"
    values = result["values"]
    assert values["T_world_camera"] == [[0.0, 0.0, -0.25, 1.0]]
    for zero in [*values["T_world_camera"][0][:2], values["nested"]["zero"]]:
        assert math.copysign(1, zero) == 1
    assert values["ready"] is True and values["label"] == "-0.0"
    assert math.copysign(1, sample.values["nested"]["zero"]) == -1
