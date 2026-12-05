import io
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import grpc
import pytest
from PIL import Image
from cerebellum_robot.rap_protocol import rap_pb2 as pb,rap_pb2_grpc as rpc
from cerebellum_robot.robot_rpc import RobotRpc
from cerebellum_robot.bridge import ToolsetBridge
from observations.service import Service
from observations.ipc import Server


class Runtime(rpc.StateServicer):
    def __init__(self):
        self.reads=[]
        self.reference=None
        output=io.BytesIO();Image.new('RGB',(32,24),(10,40,80)).save(output,format='PNG')
        self.png=output.getvalue()
    def Describe(self,request,context):
        description=pb.Description(protocol_version='2')
        for side in ('left','right'):
            cap=description.capabilities.add(instance_id=side,capability='state')
            cap.definition.kind='state';cap.definition.profile='rap://state/arm/v1'
            cap.definition.semantics.update({'side':side,'arm_role':'slave','max_rate_hz':20})
        for camera in ('front','left','right'):
            cap=description.capabilities.add(instance_id='camera.'+camera,capability='rgb')
            cap.definition.kind='observation'
        return description
    def Read(self,request,context):
        target=request.targets[0];self.reads.append((target.instance_id,target.capability))
        while context.is_active():
            sample=pb.Sample(target=target,timestamp_unix_ns=time.time_ns(),clock_id='device',timestamp_source='header')
            if target.capability=='rgb': sample.data=self.png;sample.encoding='png'
            else: sample.values.update({'gripper':.3,'end_pose':[0,0,0,0,0,0,1],'joints_pos':[0]*7})
            if target.capability=='state' and self.reference is not None:
                sample.values.update({'policy_reference':self.reference,'episode_id':'captured-episode'})
            yield pb.DataFrame(samples=[sample])
            time.sleep(.02)
    def GetStatus(self,request,context):
        yield pb.StatusResponse(runtime=pb.RuntimeStatus(healthy=True,busy=False))


def test_model_width_prefers_one_native_jpeg_read_with_both_arm_states():
    import base64

    class JpegRuntime(Runtime):
        def Describe(self, request, context):
            description = super().Describe(request, context)
            members = []
            for cap in description.capabilities:
                if cap.capability == 'rgb':
                    cap.definition.semantics.update({'encoding': 'jpeg'})
                    members.append({'instance_id': cap.instance_id, 'capability': cap.capability})
            description.devices.add(instance_id='cam', type='camera_group')
            group = description.capabilities.add(instance_id='cam', capability='rgb')
            group.definition.kind = 'observation'
            group.definition.semantics.update({'payload': 'image_collection', 'members': members})
            return description

        def Read(self, request, context):
            self.reads.append([(target.instance_id, target.capability) for target in request.targets])
            timestamp = time.time_ns()
            output = io.BytesIO()
            Image.new('RGB', (640, 360)).save(output, format='JPEG')
            frame = pb.DataFrame()
            for target in request.targets:
                sample = frame.samples.add(target=target, timestamp_unix_ns=timestamp, clock_id='sim',
                                           timestamp_source='simulated')
                if target.capability == 'rgb':
                    sample.encoding = 'jpeg'
                    sample.data = output.getvalue()
                else:
                    sample.values.update({'gripper': .3})
            yield frame

    runtime = JpegRuntime()
    upstream = grpc.server(ThreadPoolExecutor(4))
    rpc.add_StateServicer_to_server(runtime, upstream)
    address = f"127.0.0.1:{upstream.add_insecure_port('127.0.0.1:0')}"
    upstream.start()
    service = Service(allowed=lambda: [address])
    try:
        result = service.model_snapshot(address, image_width=448, quality=85, state_targets=[
            pb.TargetRef(instance_id=side, capability='state') for side in ('left', 'right')])
        assert result['capture_source'] == 'native_paired_jpeg'
        assert len(runtime.reads) == 1
        assert set(runtime.reads[0]) == {('camera.front', 'rgb'), ('camera.left', 'rgb'),
            ('camera.right', 'rgb'), ('left', 'state'), ('right', 'state')}
        assert len(result['jpeg_views']) == 3
        for value in result['jpeg_views'].values():
            with Image.open(io.BytesIO(base64.b64decode(value))) as image:
                assert (image.format, image.size) == ('JPEG', (448, 252))
        native = service.model_snapshot(address, image_width=0, quality=85, state_targets=[
            pb.TargetRef(instance_id=side, capability='state') for side in ('left', 'right')])
        source = io.BytesIO()
        Image.new('RGB', (640, 360)).save(source, format='JPEG')
        assert native['capture_source'] == 'native_paired_jpeg'
        assert all(base64.b64decode(jpeg) == source.getvalue() for jpeg in native['jpeg_views'].values())
        states = pb.DataFrame.FromString(base64.b64decode(result['state_frame'])).samples
        assert len(states) == 2 and states[0].timestamp_unix_ns == states[1].timestamp_unix_ns
    finally:
        service.close()
        upstream.stop(0).wait()


def test_real_sdk_bridge_reads_shared_rgb_and_paired_states_without_artifacts():
    runtime=Runtime();upstream=grpc.server(ThreadPoolExecutor(8))
    runtime.reference={'root_world':[1,2,3,0,0,0,1],'tcp_offset_local_m':[.2,0,0],
        'quaternion_order':'xyzw','source':'RAP Read'}
    rpc.add_StateServicer_to_server(runtime,upstream)
    port=upstream.add_insecure_port('127.0.0.1:0');upstream.start()
    address=f'127.0.0.1:{port}'
    service=Service(allowed=lambda:[address]);server=Server(service).start()
    robot=RobotRpc(address=address)
    bridge=ToolsetBridge.__new__(ToolsetBridge)
    bridge._client=SimpleNamespace(robot=robot)
    def forbidden(*args,**kwargs): raise AssertionError('file/capture path used')
    bridge.robot_obs=forbidden
    robot._stub.status=forbidden
    try:
        observation,state=bridge.robot_model_snapshot()
        import base64
        assert set(observation['jpeg_views'])=={'camera_front','camera_left','camera_right'}
        with Image.open(io.BytesIO(base64.b64decode(observation['jpeg_views']['camera_front']))) as image:
            assert image.size==(32,24)
        assert 'rgb_arrays' not in observation
        assert 'busy' not in state
        assert observation['capture_timing']['bridge_total_ms'] >= observation['capture_timing']['consumer_total_ms']
        assert state['left']['gripper']==.3
        assert state['left']['policy_reference']==runtime.reference
        assert state['right']['episode_id']=='captured-episode'
        assert observation['alignment_quality']=='receipt_only'
        assert len(observation['state_metadata'])==2
        # A legacy watcher reads encoded views from those same five sources.
        robot.get_obs(rgb_only=True)
        bridge.robot_model_snapshot()
        assert len(runtime.reads)==5 and len(set(runtime.reads))==5
    finally:
        robot.close();server.close();upstream.stop(0).wait()


def test_recording_pairs_shared_state_references_without_second_upstream(tmp_path):
    import json
    import platform_recording
    from cerebellum_robot import platform_observations
    runtime=Runtime();upstream=grpc.server(ThreadPoolExecutor(8))
    rpc.add_StateServicer_to_server(runtime,upstream)
    port=upstream.add_insecure_port('127.0.0.1:0');upstream.start()
    address=f'127.0.0.1:{port}'
    service=Service(allowed=lambda:[address]);server=Server(service).start()
    robot=RobotRpc(address=address)
    bridge=ToolsetBridge.__new__(ToolsetBridge);bridge._client=SimpleNamespace(robot=robot)
    recorder=None
    try:
        bridge.robot_model_snapshot()
        recorder=platform_recording.PlatformRecorder('paired',address,str(tmp_path)).start()
        deadline=time.monotonic()+4
        matched=None
        while time.monotonic()<deadline:
            for path in recorder.samples_root.glob('*/sample.json'):
                meta=json.loads(path.read_text())
                if meta.get('state_samples'):
                    matched=meta;break
            if matched: break
            time.sleep(.02)
        assert matched is not None
        assert len(matched['state_samples'])==2
        assert matched['state']['left']['gripper']==.3
        assert matched['alignment']['quality']=='source_clock'
        assert matched['alignment']['skew_ms']<=100
        assert all(item['frame_id'] for item in matched['state_samples'])
        assert len(runtime.reads)==5 and len(set(runtime.reads))==5
    finally:
        if recorder is not None: recorder.stop()
        robot.close();server.close();upstream.stop(0).wait()


def test_cached_jpeg_snapshot_traverses_real_bridge_robot_rpc_and_model_rap():
    """The production task's entire inference path, with actuator RPCs absent."""
    from action_models.rap import ApplicationRAP,Server as ModelServer
    from motion_loop import _model_views
    runtime=Runtime();upstream=grpc.server(ThreadPoolExecutor(8))
    rpc.add_StateServicer_to_server(runtime,upstream)
    port=upstream.add_insecure_port('127.0.0.1:0');upstream.start()
    address=f'127.0.0.1:{port}'
    service=Service(allowed=lambda:[address]);observations=Server(service).start()
    received=[]
    def infer(option,payload,request_id,cancelled):
        import base64
        received.append(payload)
        for value in payload['observation']['images'].values():
            with Image.open(io.BytesIO(base64.b64decode(value))) as image:assert image.size==(32,24)
        from cerebellum_robot.vla import infer_action_chunk
        return infer_action_chunk(instruction=payload['instruction'],request_id=request_id,
            uri=option['uri'],state=payload['observation']['state'],views=payload['observation']['images'],
            transport=lambda *args:({'model':'wall-x'}, {key:[[0]*7]*4 for key in ('follow1_pos','follow2_pos')}))
    model=ModelServer(ApplicationRAP(lambda:{'options':[{'id':'wall','label':'WALL X','uri':'ws://example.test','transport':'harrix-msgpack'}]},
        lambda ident:'',infer=infer,handshake=lambda *args:{})).start()
    robot=RobotRpc(address=address,action_model_rap_address=model.address,action_model_id='wall')
    bridge=ToolsetBridge.__new__(ToolsetBridge);bridge._client=SimpleNamespace(robot=robot)
    bridge.config=SimpleNamespace(vla_uri='ws://example.test')
    try:
        for _ in range(2):
            observation,state=bridge.robot_model_snapshot()
            result=bridge.vla_infer('hold',_model_views(observation),state,timeout_s=2,
                image_quality=90,skip_first_step=True,max_action_steps=32)
            assert result['ok'] and result['action_count']==3
            assert result['model_rap']['service']=='rap.v3.RAP'
        assert len(received)==2 and len(runtime.reads)==5
    finally:
        robot.close();model.close();observations.close();upstream.stop(0).wait()


def test_public_model_reuses_describe_for_paired_state_and_revalidates_before_execution():
    from contextlib import ExitStack
    from google.protobuf.json_format import ParseDict
    from action_models.rap import ApplicationRAP, Server as ModelServer
    from cerebellum_robot import platform_observations
    from cerebellum_robot.robot_rpc import VLAInferenceError
    from cerebellum_robot.rap_v3_protocol import rap_pb2 as v3, rap_pb2_grpc as v3_rpc
    from cerebellum_robot.vla import infer_action_chunk

    class PublicRuntime(Runtime):
        describes = 0
        binding_revision = 'original'

        def __init__(self):
            super().__init__()
            self.reference = {'quaternion_order': 'xyzw', 'root_world': [1, 2, 3, 0, 0, 0, 1],
                'tcp_offset_local_m': [.2, 0, 0], 'source': 'RAP state'}

        def Describe(self, request, context):
            self.describes += 1
            description = v3.Description(protocol_version='3', runtime_id='test-robot', boot_id='boot-a')
            for side in ('left', 'right'):
                device = description.devices.add(instance_id=side, type='arm')
                device.semantics.update({'side': side, 'class': 'follower'})
                cap = description.capabilities.add(instance_id=side, capability='state',
                    binding_digest=side + '-state')
                cap.definition.kind = 'state'
                cap.definition.semantics.update({'side': side, 'max_rate_hz': 20,
                    'reference_frame': 'environment_world', 'pose_format': 'xyz_xyzw',
                    'position_unit': 'm', 'gripper_unit': 'rad', 'gripper_range': [0, 4],
                    'gripper_semantics': 'opening; 0=closed, maximum=open',
                    'model_body_frame': 'fixture_body', 'tool_reference': 'native_ee'})
                ParseDict({'properties': {'spatial_reference': {'type': 'object'}}}, cap.definition.output)
                cap = description.capabilities.add(instance_id=side, capability='follow_trajectory',
                    binding_digest=side + '-' + self.binding_revision)
                cap.definition.kind = 'action'
                cap.definition.semantics.update({'layout': 'xyz_rpy_gripper', 'position_unit': 'm',
                    'reference_frame': 'environment_world', 'gripper_unit': 'rad',
                    'angle_unit': 'rad', 'tool_reference': 'grasp_center'})
                ParseDict({'properties': {'cmd_frame': {'enum': ['environment_world']}}}, cap.definition.input)
            for side in ('front', 'left', 'right'):
                key = 'camera.' + side
                description.devices.add(instance_id=key, type='camera')
                description.capabilities.add(instance_id=key, capability='rgb').definition.kind = 'observation'
            return description

        def Read(self, request, context):
            for frame in super().Read(pb.ReadRequest.FromString(request.SerializeToString()), context):
                frame_v3 = v3.DataFrame.FromString(frame.SerializeToString())
                for sample in frame_v3.samples:
                    if sample.target.capability == 'state':
                        x, y, z = self.reference['root_world'][:3]
                        sample.values.update({'spatial_reference': {
                            'reference_frame': 'environment_world', 'body_frame': 'fixture_body',
                            'source': 'RAP state',
                            'T_reference_body': [[1, 0, 0, x], [0, 1, 0, y], [0, 0, 1, z], [0, 0, 0, 1]],
                            'T_eef_tcp': [[1, 0, 0, .2], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]],
                        }})
                yield frame_v3

        def Write(self, request_iterator, context):
            pytest.fail('the inference test must never Write to System0')

    runtime = PublicRuntime()
    upstream = grpc.server(ThreadPoolExecutor(8))
    v3_rpc.add_RAPServicer_to_server(runtime, upstream)
    address = f'127.0.0.1:{upstream.add_insecure_port("127.0.0.1:0")}'
    upstream.start()
    received = []

    def upstream_infer(option, payload, request_id, cancelled):
        received.append(payload['observation'])
        return infer_action_chunk(instruction=payload['instruction'], request_id=request_id,
            uri=option['uri'], state=payload['observation']['state'], views=payload['observation']['images'],
            transport=lambda *args: ({'model': 'wall-x'}, {key: [[0] * 7] * 4 for key in ('follow1_pos', 'follow2_pos')}))

    with ExitStack() as cleanup:
        cleanup.callback(lambda: upstream.stop(0).wait())
        service = Service(allowed=lambda: [address])
        observations = Server(service).start()
        cleanup.callback(observations.close)
        platform_observations.install_local(None)  # use the production IPC path
        def unexpected_handshake(*args):
            pytest.fail('snapshot and prediction contract discovery must not wait for an upstream handshake')

        model = ModelServer(ApplicationRAP(lambda: {'options': [{'id': 'wall', 'label': 'WALL X',
            'uri': 'ws://example.test', 'transport': 'wallx-public-v2'}]}, lambda ident: '',
            infer=upstream_infer, handshake=unexpected_handshake)).start()
        cleanup.callback(model.close)
        robot = RobotRpc(address=address, action_model_rap_address=model.address, action_model_id='wall')
        cleanup.callback(robot.close)
        bridge = ToolsetBridge.__new__(ToolsetBridge)
        bridge._client = SimpleNamespace(robot=robot)
        bridge.config = SimpleNamespace(vla_uri='ws://example.test')

        first_observation, first_state = bridge.robot_model_snapshot()
        initial_calls = runtime.describes

        def infer(observation, state):
            return bridge.vla_infer('hold', observation['jpeg_views'], state, timeout_s=2,
                image_quality=90, skip_first_step=False, max_action_steps=32)

        first = infer(first_observation, first_state)
        assert first['prediction']['robot_executed'] is False
        assert first['prediction']['execution_binding']['boot_id'] == 'boot-a'
        assert runtime.describes == initial_calls
        runtime.reference = {**runtime.reference, 'root_world': [2, 2, 3, 0, 0, 0, 1]}
        deadline = time.monotonic() + 2
        while True:
            observation, state = bridge.robot_model_snapshot()
            if state['left']['policy_reference'] == state['right']['policy_reference'] == runtime.reference:
                break
            assert time.monotonic() < deadline
            time.sleep(.02)

        second = infer(observation, state)
        binding = second['prediction']['execution_binding']
        assert binding['arms']['left']['body_reference']['root_world'][0] == 2
        assert runtime.describes == initial_calls
        assert len(runtime.reads) == 5

        # A source reset/reconnect starts a new generation. Read once, then
        # reuse the refreshed declaration for all frames in that generation.
        service.retire(robot.address)
        observation, state = bridge.robot_model_snapshot()
        calls_after_snapshot = runtime.describes
        infer(observation, state)
        assert runtime.describes == calls_after_snapshot + 1
        infer(*bridge.robot_model_snapshot())
        assert runtime.describes == calls_after_snapshot + 1

        # A changed live binding still rejects rows produced by the old one.
        runtime.binding_revision = 'rebound'
        with pytest.raises(ValueError, match='binding changed after model inference'):
            robot._prepare_model_trajectory_rows([[0.] * 14], ())
        assert runtime.describes == calls_after_snapshot + 2
        with pytest.raises(VLAInferenceError, match='old state sources'):
            infer(*bridge.robot_model_snapshot())
        assert len(received) == 4


def test_grounding_artifacts_use_paired_model_frames_without_another_read(tmp_path):
    from pathlib import Path
    from cerebellum_robot.bridge import ArtifactStore
    from motion_loop import _model_snapshot,_model_observation
    runtime=Runtime();upstream=grpc.server(ThreadPoolExecutor(8))
    rpc.add_StateServicer_to_server(runtime,upstream)
    port=upstream.add_insecure_port('127.0.0.1:0');upstream.start()
    address=f'127.0.0.1:{port}'
    service=Service(allowed=lambda:[address]);server=Server(service).start()
    robot=RobotRpc(address=address)
    bridge=ToolsetBridge.__new__(ToolsetBridge)
    bridge._client=SimpleNamespace(robot=robot)
    bridge.artifacts=ArtifactStore(tmp_path)
    def forbidden(*args,**kwargs): raise AssertionError('independent image/state capture used')
    bridge.robot_obs=forbidden;bridge.robot_state=forbidden
    try:
        with ThreadPoolExecutor(2) as pool:
            observation,state=_model_snapshot(bridge,pool,artifacts=True)
        assert state['left']['gripper']==.3
        assert len(observation['state_metadata'])==2
        assert observation['alignment_quality']=='receipt_only'
        assert len(observation['rgb_paths'])==3
        for name,path in observation['rgb_paths'].items():
            assert Path(path).is_file()
            with Image.open(path) as image:
                assert image.size==(32,24)
            assert observation['metadata'][name]['frame_id']
            assert 'rgb_arrays' not in observation
        first=_model_observation(bridge,artifacts=True)
        assert first['rgb_paths'] and first['metadata']
        assert len(runtime.reads)==5 and len(set(runtime.reads))==5
    finally:
        robot.close();server.close();upstream.stop(0).wait()


def test_grounding_diagnostics_keep_the_exact_input_references(tmp_path,monkeypatch):
    import json
    import motion_loop
    metadata={camera:{'frame_id':f'{index:032x}:1','clock_id':'platform.receipt',
                      'timestamp_unix_ms':1000,'timestamp_source':'receive_wallclock'}
              for index,camera in enumerate(motion_loop.GROUNDING_CAMERAS)}
    states=[{'frame_id':'f'*32+':2','clock_id':'device','timestamp_unix_ns':1000000000}]
    monkeypatch.setattr(motion_loop,'_ground_one_view',lambda *args:{'found':False,'box':None})
    result=motion_loop._run_grounding(None,{'metadata':metadata,'state_metadata':states,
        'alignment_quality':'receipt_only'},'object',.5,tmp_path,3)
    saved=json.loads((tmp_path/'latest.json').read_text())
    assert result['source_frames']==saved['source_frames']==metadata
    assert saved['state_samples']==states
    assert saved['alignment_quality']=='receipt_only'
