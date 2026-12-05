"""Public v2 wire and production transport tests; no actuator calls."""
import base64
import copy
import io
import threading

import msgpack
import numpy as np
import pytest
from PIL import Image
from websockets.sync.server import serve

from cerebellum_robot import action_public as api, vla


@pytest.fixture
def inputs():
    stream = io.BytesIO()
    Image.new("RGB", (32, 24), "navy").save(stream, "JPEG")
    jpeg = base64.b64encode(stream.getvalue()).decode()
    return dict(instruction="Hold the current pose.",
                state={side: dict(end_pose=[.3, y, .2, 0, 0, 0, 1], gripper=.1)
                       for side, y in (("left", .1), ("right", -.1))},
                views={key: jpeg for key in ("camera_front", "camera_left", "camera_right")})


def response(embodiment="quanta_x1_pro/gripper-g"):
    return dict(embodiment=embodiment, actions={side: dict(
        position=[[i*.001, 0, .2] for i in range(32)],
        rotation_rpy=[[.1, .2, .3] for _ in range(32)], gripper=[.5]*32)
        for side in ("left_ee", "right_ee")})


def infer(inputs, **kwargs):
    return vla.infer_action_chunk(**inputs, uri="ws://127.0.0.1:1",
        transport_name=api.TRANSPORT, **kwargs)


def test_production_mapping_keeps_first_future_row_and_only_sends_arms(inputs):
    seen = []
    def transport(uri, wire, timeout):
        seen.append(wire)
        return {"model": "wall-x", "action_horizon": 32}, response()
    result = infer(inputs, transport=transport)  # even legacy default skip=True must keep 32
    wire = seen[0]
    assert set(wire) == {"embodiment", "instruction", "observation", "use_history"}
    assert wire["use_history"] is True
    assert set(wire["observation"]["state"]) == {"left_ee", "right_ee"}
    assert set(wire["observation"]["images"]) == {"front", "left_wrist", "right_wrist"}
    assert all(isinstance(value, bytes) and value.startswith(b"\xff\xd8\xff")
               for value in wire["observation"]["images"].values())
    assert wire["observation"]["images"]["front"] == base64.b64decode(inputs["views"]["camera_front"])
    assert result["view_encoding"] == "jpeg_bytes"
    assert wire["observation"]["state"]["left_ee"] == dict(position=[.3,.1,.2], rotation_rpy=[0,0,0],gripper=.1)
    assert result["action_count"] == 32 and len(result["actions"][0]) == 14
    assert result["actions"][0][0] == 0
    assert result["actions"][-1][0] == .031


@pytest.mark.parametrize('size',[(640,360),(360,640),(640,480),(448,448)])
def test_public_model_image_policy_adapts_rap_frames_without_cropping(size):
    output=io.BytesIO();Image.new('RGB',size,'navy').save(output,format='JPEG')
    raw=output.getvalue()
    views,info=api.prepare_views({'camera_front':raw}, rtc=True)
    with Image.open(io.BytesIO(views['camera_front'])) as image:
        assert image.width == 448
        assert abs(image.width/image.height-size[0]/size[1])<.003
        assert info['camera_front']['model_size']==list(image.size)
    assert info['camera_front']['source_size']==list(size)
    if size[0] == 448:assert views['camera_front']==raw


def test_public_numpy_images_do_not_take_legacy_desktop_256_pixel_resize(inputs):
    inputs['views']={key:np.zeros((360,640,3),dtype=np.uint8) for key in inputs['views']}
    def transport(uri,wire,timeout):
        for value in wire['observation']['images'].values():
            with Image.open(io.BytesIO(value)) as image:assert image.size==(640,360)
        return {'model':'wall-x'},response()
    result=infer(inputs,transport=transport)
    assert result['image_preparation']['camera_front']['source_size']==[640,360]
    assert result['views']['camera_front']['encoded_bytes']>0


def test_measured_feedback_is_not_clipped(inputs):
    inputs["state"]["left"]["gripper"] = -.01
    def transport(uri, wire, timeout):
        assert wire["observation"]["state"]["left_ee"]["gripper"] == -.01
        return {"model":"wall-x"}, response()
    assert infer(inputs, transport=transport)["ok"]


@pytest.mark.parametrize("field,change", [
    ("shape", lambda r:r["actions"]["left_ee"]["position"].pop()),
    ("nan", lambda r:r["actions"]["right_ee"]["rotation_rpy"].__setitem__(1,[0,float('nan'),0])),
    ("gripper", lambda r:r["actions"]["left_ee"]["gripper"].__setitem__(0,2)),
    ("identity", lambda r:r.update(embodiment="wrong")),
    ("error", lambda r:r.update(error={"code":"bad_request","message":"invalid observation"})),
])
def test_invalid_predictions_fail_closed(field, change):
    r=response();change(r)
    with pytest.raises(api.PublicActionError):
        api.decode_response(r, embodiment="quanta_x1_pro/gripper-g")


@pytest.mark.parametrize("robot", ["quanta_x1_pro", "teletwin_desktop"])
def test_numpy_columns_and_h_gripper_contract(robot):
    r=response(f"{robot}/gripper-h")
    for block in r["actions"].values():
        block.update(position=np.asarray(block["position"]),
                     rotation_rpy=np.asarray(block["rotation_rpy"]),gripper=np.full(32,5.5))
    rows=api.decode_response(r,embodiment=r["embodiment"])
    assert len(rows)==32 and rows[0][6]==5.5
    r["actions"]["left_ee"]["gripper"][0] = 5.51
    with pytest.raises(api.PublicActionError, match="outside"):
        api.decode_response(r, embodiment=r["embodiment"])


@pytest.mark.parametrize("change", [
    lambda x:x["views"].pop("camera_left"),
    lambda x:x["views"].update(camera_front="not jpeg"),
    lambda x:x["state"]["right"].update(end_pose=[0]*7),
])
def test_invalid_observation_never_reaches_transport(inputs,change):
    change(inputs)
    with pytest.raises((vla.VLAProtocolError,KeyError)):
        infer(inputs,transport=lambda *args:pytest.fail("must not transmit"))


def test_public_rtc_anchor_and_guided_wire_keep_b7_fields_off_the_wire(inputs):
    seen=[]
    def transport(uri,wire,timeout):
        seen.append(wire)
        return {"model":"wall-x"},response()
    first=infer(inputs,use_rtc=True,transport=transport)
    assert first['rtc_anchor'] and not first['rtc_sent']
    assert 'use_rtc' not in seen[0]
    second=infer(inputs,use_rtc=True,prev_action_chunk=first['action_pred'],s_model=6,inference_delay=4,transport=transport)
    wire=seen[1]
    assert wire['use_rtc'] is True and wire['inference_delay']==4
    assert wire["rtc_mode"] == "training_time"
    assert wire["execute_horizon"] == 6
    assert not {"s_model", "current_master_action", "source_phase_ns", "cb"} & wire.keys()
    assert wire['prev_action_chunk']['left_ee']['position'][1]==first['action_pred'][7][:3]
    assert len(second['actions'])==32 and len(second['action_pred'])==33
    assert second['action_pred'][1:5]==first['action_pred'][7:11]
    assert second['actions'][0][:3]==[0,0,.2]  # original model prediction is retained
    assert second['rtc_validation']['prefix_source']=='application_committed_plan'


def test_rtc_dummy_row_accepts_feedback_overshoot_without_changing_real_anchor(inputs):
    seen=[]
    def transport(uri,wire,timeout):
        seen.append(copy.deepcopy(wire));return {'model':'wall-x'},response()
    inputs['state']['left']['gripper']=-.01
    first=infer(inputs,transport=transport)
    original=copy.deepcopy(first['action_pred'])
    second=infer(inputs,transport=transport,use_rtc=True,prev_action_chunk=original,s_model=0,inference_delay=4)
    assert seen[1]['prev_action_chunk']['left_ee']['gripper'][0]==original[1][6]
    assert seen[1]['observation']['state']['left_ee']['gripper']==-.01
    assert second['action_pred'][0][6]==-.01
    assert original[0][6]==-.01 and second['action_pred'][1:5]==original[1:5]


@pytest.mark.parametrize('delay',[0,5,6,True,1.5])
def test_public_rtc_rejects_delay_outside_trained_window_before_transmitting(inputs,delay):
    previous=[[0,0,.2,0,0,0,.1]*2]*33
    with pytest.raises(vla.VLAProtocolError,match='inference_delay'):
        infer(inputs,use_rtc=True,prev_action_chunk=previous,inference_delay=delay,transport=lambda *args:pytest.fail('must not transmit'))


def test_public_rtc_auto_policy_requires_measured_total_latency_and_margin():
    assert api.rtc_adaptation(100)['eligible']
    assert not api.rtc_adaptation(120)['eligible']
    assert not api.rtc_adaptation(None)['eligible']
    assert api.rtc_adaptation(200)['budget_ms']==pytest.approx(134.8)


def test_real_websocket_consumes_handshake_and_authenticates(inputs, monkeypatch):
    monkeypatch.setenv("VLA_PERSISTENT_WS","0")
    received=[]
    def handler(ws):
        assert ws.request.headers["Authorization"] == "Bearer test-secret"
        ws.send(msgpack.packb({"model":"wall-x","action_horizon":32,"row_dt_s":.0337}))
        received.append(msgpack.unpackb(ws.recv(timeout=3),raw=False))
        ws.send(msgpack.packb(response()))
    with serve(handler,"127.0.0.1",0) as server:
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        port=server.socket.getsockname()[1]
        result=vla.infer_action_chunk(**inputs,uri=f"ws://127.0.0.1:{port}",
            transport_name=api.TRANSPORT,api_key="test-secret",timeout_s=3)
        server.shutdown();thread.join(timeout=3)
    assert result["action_count"]==32
    assert received[0]["embodiment"]=="quanta_x1_pro/gripper-g"
    assert received[0]["reset_history"] is True


def test_server_handshake_errors_are_not_valid_model_replies(inputs):
    with pytest.raises(vla.VLAProtocolError,match="handshake"):
        infer(inputs,transport=lambda *args:({"error":"unauthorized"},response()))


def test_explicit_model_rtc_disable_is_preserved_by_adapter():
    from cerebellum_robot.action_public import rtc_metadata
    metadata=rtc_metadata({'model':'wall-x','rtc':False,'cb_rtc':{'enabled':True}})
    assert metadata['rtc'] is False
    assert metadata['application_rtc']['enabled'] is False


def test_public_valid_rows_trim_server_padding_and_bound_the_next_prefix(inputs):
    wire = []
    reply = response()
    reply["valid_rows"] = 6
    for arm in reply["actions"].values():
        # Padding is outside the actionable segment, even if outside the
        # calibrated gripper bounds.
        arm["gripper"][6:] = [100.0] * 26

    def transport(uri, payload, timeout):
        wire.append(payload)
        return {"model": "wall-x"}, reply

    first = infer(inputs, transport=transport, max_action_steps=6)
    assert first["action_count"] == 6
    assert len(first["action_pred"]) == 7
    guided = infer(inputs, transport=transport, use_rtc=True, prev_action_chunk=first["action_pred"],
                   s_model=4, inference_delay=4)
    assert guided["rtc_inference_delay"] == 2
    assert len(wire[1]["prev_action_chunk"]["left_ee"]["gripper"]) == 3
    assert guided["action_pred"][1:3] == first["action_pred"][5:7]
    reply["valid_rows"] = 2
    with pytest.raises(vla.VLAProtocolError, match="rtc_insufficient_future_rows"):
        infer(inputs, transport=transport, use_rtc=True, prev_action_chunk=first["action_pred"],
              s_model=4, inference_delay=4)
    reply["valid_rows"] = True
    with pytest.raises(vla.VLAProtocolError, match="valid_rows"):
        infer(inputs, transport=transport)


def test_public_guidance_uses_the_smaller_trained_delay():
    meta = api.rtc_metadata({"model": "wall-x", "trained_max_inference_delay": 2})
    assert meta["application_rtc"]["max_inference_delay"] == 2
    meta = api.rtc_metadata({"model": "wall-x", "trained_max_inference_delay": 8})
    assert meta["application_rtc"]["max_inference_delay"] == 4


def test_public_congestion_compresses_native_jpeg_without_resizing():
    pixels = np.random.default_rng(370).integers(0, 256, (448, 448, 3), dtype=np.uint8)
    output = io.BytesIO()
    Image.fromarray(pixels).save(output, "JPEG", quality=95)
    source = output.getvalue()
    quality = api.rtc_jpeg_quality(75, sync_fallback=True)
    assert quality == api.rtc_jpeg_quality(150) == 75
    assert api.rtc_jpeg_quality(100) == 85
    prepared, info = api.prepare_views({"front": source}, quality=quality, rtc=True)
    assert info["front"]["jpeg_quality"] == 75
    assert info["front"]["operation"] == "reencode"
    assert info["front"]["source_size"] == info["front"]["model_size"] == [448, 448]
    assert len(prepared["front"]) < len(source)
    reused, info = api.prepare_views(prepared, quality=quality, rtc=True)
    assert reused["front"] == prepared["front"]
    assert info["front"]["operation"] == "identity"


def test_public_jpeg_quality_filters_latency_spikes_and_recovers():
    policy = api.AdaptiveJpegQuality()
    assert policy.observe(55) == 85
    assert policy.observe(250) == 75
    assert policy.observe(55) == 75
    for _ in range(12):
        quality = policy.observe(55)
    assert quality == 85
    assert policy.observe(55, sync_fallback=True) == 75


def test_public_history_and_legacy_normalization_on_persistent_socket(inputs, monkeypatch):
    monkeypatch.setenv("VLA_PERSISTENT_WS", "1")
    requests = []

    def handler(ws):
        ws.send(msgpack.packb({"model": "wall-x"}))
        for packet in ws:
            request = msgpack.unpackb(packet, raw=False)
            requests.append(request)
            reply = (response() if request.get("normalization") == "provided" else
                     {"status": "error", "error_info": {"code": "missing_field", "field": "normalization"}})
            ws.send(msgpack.packb(reply))

    with serve(handler, "127.0.0.1", 0) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        uri = f"ws://127.0.0.1:{server.socket.getsockname()[1]}"

        def predict(scope):
            return vla.infer_action_chunk(**inputs, uri=uri, transport_name=api.TRANSPORT,
                                          public_history_scope=scope, timeout_s=2)

        try:
            first = predict("run-a")
            assert first["transport_timing"]["attempts"][0]["legacy_normalization_retry"]
            predict("run-a")
            predict("run-b")
            vla._close_persistent_websockets()
            predict("run-b")
            predict("run-b")
        finally:
            vla._close_persistent_websockets()
            server.shutdown()
            thread.join(timeout=3)

    assert [req.get("normalization") for req in requests] == [
        None, "provided", "provided", "provided", None, "provided", "provided",
    ]
    assert [req.get("reset_history") for req in requests] == [True, True, None, True, True, True, None]
    assert all("_platform_history_scope" not in req for req in requests)

@pytest.mark.parametrize("transport,rtc,serial_track,expected", [
    (api.TRANSPORT, False, False, 31), (api.TRANSPORT, False, True, 6),
    (api.TRANSPORT, True, True, 31), ("harrix-msgpack", False, True, 31)])
def test_sync_execution_window_preserves_full_prediction(transport, rtc, serial_track, expected):
    from unittest.mock import Mock
    from cerebellum_robot.robot_rpc import RobotRpc

    robot = Mock(spec=RobotRpc)
    robot._model_execution_binding = {"serial_track": serial_track}
    rows = [[step] * 14 for step in range(31)]
    robot.send_vla_request.return_value = dict(actions=rows, action_count=31, transport=transport)
    robot.execute_action_chunk.return_value = dict(ok=True, executed_steps=expected, elapsed_ms=1)
    result = RobotRpc.infer_and_execute(robot, 'test', use_rtc=rtc)
    assert result['vla']['actions'] == rows
    assert robot.execute_action_chunk.call_args.args[0] == rows[:expected]
    assert robot.execute_action_chunk.call_args.kwargs['skip_endpoint_convergence'] is (
        None if not rtc and transport == api.TRANSPORT else True)


@pytest.mark.parametrize("receipt,success", [
    ({"completion": "target_reached"}, True),
    ({"completion": "episode_success", "stream_end_reason": "episode_succeeded"}, True),
    ({"completion": "commands_sent"}, False),
    ({"completion": "target_reached", "convergence_checked": False}, False),
    ({}, False),
])
def test_synchronous_trajectory_requires_confirmed_arrival(monkeypatch, receipt, success):
    from unittest.mock import Mock
    from cerebellum_robot import motion_bridge
    from cerebellum_robot.rap_protocol import rap_pb2 as pb
    from cerebellum_robot.rap_transport import struct
    from cerebellum_robot.robot_rpc import MotionFailed, RobotRpc

    robot = Mock(spec=RobotRpc)
    robot._stub = Mock()
    robot._stub._native_description = None
    robot._stub.describe.return_value = pb.Description()
    robot._stub.arm_targets.return_value = [pb.TargetRef(instance_id=i) for i in ("arm1", "arm2")]
    robot.follow_config = None
    robot.timeout_s = robot.motion_timeout_s = 1
    monkeypatch.delenv("RAP_FOLLOW_CONFIG", raising=False)
    monkeypatch.setattr(motion_bridge, "supports_trajectory_arrival", lambda _: True)
    rows = [[0.] * 14]
    robot._prepare_model_trajectory_rows.return_value = (rows, "native")
    robot._stub.execute.return_value = (pb.ActionStatus(status="succeeded", result=struct(receipt)), 0., "")
    if success:
        assert RobotRpc.execute_action_chunk(robot, rows, skip_endpoint_convergence=None)["ok"]
    else:
        with pytest.raises(MotionFailed, match="did not confirm") as err:
            RobotRpc.execute_action_chunk(robot, rows, skip_endpoint_convergence=None)
        assert err.value.result["requested_completion"] == "target_reached"
    targets = robot._stub.execute.call_args.args[0]
    assert all(t["action"]["completion"] == "target_reached" for t in targets)


def test_full_follower_prediction_requires_feedback_paced_tracking_on_both_arms():
    rows = list(range(32))
    binding = dict(model_embodiment=api.ROBODOJO_ARX5, serial_track=True)
    assert api.synchronous_execution_rows(rows, binding) == rows[:6]
    assert api.synchronous_execution_rows(rows, {**binding, 'feedback_paced_track': True}) == rows


def test_robotwin_arx5_sync_follower_wire(inputs):
    profile = api.ROBODOJO_ARX5
    def transport(uri, wire, timeout):
        assert wire["embodiment"] == profile
        assert wire["dof_mask"] == {arm: dict(position=True, rotation=True, gripper=True)
                                    for arm in ("left_ee", "right_ee")}
        assert {"use_history", "reset_history", "use_rtc"}.isdisjoint(wire)
        return {"model": "wall-x"}, dict(response(profile), output_source="follow", valid_rows=32)
    result = infer(inputs, transport=transport, unified_options={"embodiment": profile, "use_history": True})
    assert result["action_count"] == 32
    assert result["metadata"]["application_rtc"]["enabled"] is False
    with pytest.raises(api.PublicActionError, match="follower"):
        api.decode_response(dict(response(profile), output_source="master", valid_rows=32), embodiment=profile)
    with pytest.raises(api.PublicActionError, match="synchronous"):
        api.attach_rtc({"embodiment": profile}, use_rtc=True)
