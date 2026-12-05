"""Native RAP discovery, Env routing and action ownership; no robot hardware."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import threading
from unittest.mock import patch

import grpc
import pytest
from google.protobuf.json_format import MessageToDict
from cerebellum_robot.rap_protocol import rap_pb2 as pb, rap_pb2_grpc as rpc
from cerebellum_robot.rap_transport import RapTransport, struct


def test_generic_serial_pose_discovery_uses_schema_and_units_instead_of_vendor_uri():
    from google.protobuf.json_format import ParseDict
    from cerebellum_robot.rap_v3_protocol import rap_pb2 as v3
    from cerebellum_robot.motion_bridge import SERIAL_POSE_CONTRACT
    from data_sources.system0_registry import validate_descriptor
    caps=[];devices=[{'instance_id':'robot','type':'robot'}]
    for side in ('left','right'):
        ident='tooling-'+side
        devices.append({'instance_id':ident,'type':'arm','semantics':{'side':side}})
        semantics=dict(side=side,pose_format='xyz_xyzw',position_unit='m',reference_frame='world',
            gripper_unit='normalized_0_1',gripper_range=[0,1],synchronous_targets=True)
        caps.append(dict(instance_id=ident,capability='state',definition=dict(kind='state',access='read',semantics=semantics)))
        caps.append(dict(instance_id=ident,capability='move_eef',definition=dict(profile='rap://example/pose/v99',kind='action',access='write',
            semantics=semantics,input={'properties':{'target_pose':{'minItems':7,'maxItems':7},'gripper':{'type':'number'},
                'completion':{'enum':['commands_sent']}}})))
    caps.append(dict(instance_id='robot',capability='stop',definition={'kind':'action','access':'write'}))
    for name,view in (('front','front_view'),('wrist1','left_wrist_view'),('wrist2','right_wrist_view')):
        ident='camera.'+name;devices.append({'instance_id':ident,'type':'camera'})
        caps.append(dict(instance_id=ident,capability='rgb',definition={'kind':'observation','access':'read',
            'profile':'rap://example/rgb/v6','semantics':{'view':view}}))
    native=ParseDict({'protocol_version':'3','runtime_id':'vendor-independent','devices':devices,'capabilities':caps},v3.Description())
    desc=rap_discovery.native_description({'id':'generic','motion_addr':'unused:1'},pb.Description(protocol_version='3',runtime_id='vendor-independent'),native)
    assert desc['motion_contract']==SERIAL_POSE_CONTRACT and desc['kind']=='dual_arm'
    assert validate_descriptor(desc,'generic')['motion_contract']==SERIAL_POSE_CONTRACT
    native.capabilities[1].definition.semantics['gripper_unit']='unverified'
    blocked=rap_discovery.native_description({'id':'generic','motion_addr':'unused:1'},pb.Description(protocol_version='3',runtime_id='vendor-independent'),native)
    assert blocked.get('motion_contract')!=SERIAL_POSE_CONTRACT
from cerebellum_robot.motion_pb2 import GetObsRequest
import rap_console
import rap_discovery
from data_sources.system0_registry import Registry


class Simulation(rpc.StateServicer, rpc.MotionServicer, rpc.EnvServicer):
    def __init__(self):
        self.resets = []
        self.actions = []
        self.env_reads = []
        self.joints = False

    def Describe(self, request, context):
        # Env has an Empty request; State uses DescribeRequest.
        if not isinstance(request, pb.DescribeRequest):
            return struct(dict(tasks=['stack_bowls'], current_task='stack_bowls'))
        result = pb.Description(protocol_version='2', runtime_id='simulation')
        for side in ('left', 'right'):
            for name, profile, kind in (('move_eef', 'move-eef', 'action'), ('state', 'arm-state', 'state')):
                result.capabilities.add(instance_id=side, capability=name,
                    definition=pb.CapabilityDefinition(kind=kind, profile=f'rap://robodojo/{profile}/v2',
                        semantics=struct(dict(pose_format='xyz_xyzw', position_unit='m',
                            reference_frame='environment_world', gripper_unit='normalized_0_1'))))
            result.capabilities.add(instance_id=f'{side}.gripper', capability='set_gripper_position',
                definition=pb.CapabilityDefinition(kind='action', profile='rap://robodojo/set-gripper/v2'))
            if self.joints:
                result.capabilities.add(instance_id=side, capability='move_joints',
                    definition=pb.CapabilityDefinition(kind='action', profile='rap://robodojo/move-joints/v2',
                        input=struct({'properties': {'joint_positions': {'minItems': 6, 'maxItems': 6}}}),
                        semantics=struct(dict(joint_unit='rad', joint_order='same as state.joints_pos', control_dt_s=.04))))
                next(c for c in result.capabilities if c.instance_id == side and c.capability == 'state').definition.semantics['vla_gripper_field'] = 'gripper_native'
        for camera in ('front', 'left_wrist', 'right_wrist'):
            result.capabilities.add(instance_id=f'camera.{camera}', capability='rgb',
                definition=pb.CapabilityDefinition(kind='observation', profile='rap://robodojo/rgb-image/v2'))
        return result

    def GetStatus(self, request, context):
        yield pb.StatusResponse(runtime=pb.RuntimeStatus(healthy=True))

    def Read(self, request, context):
        samples = []
        for t in request.targets:
            sample = pb.Sample(target=t)
            if t.capability == 'state':
                sample.values.CopyFrom(struct(dict(end_pose=[0,0,0,0,0,0,1], gripper=.5, gripper_native=.7, joints_pos=[0]*6)))
            else:
                sample.data = b'jpeg'
                sample.encoding = 'jpeg'
            samples.append(sample)
        yield pb.DataFrame(samples=samples)

    def GetState(self, request, context):
        self.env_reads.append(request)
        result = pb.EnvState(episode_id='episode', state=struct(dict(ready=True, task='stack_bowls')))
        if request.include_score:
            result.score.CopyFrom(struct(dict(episode_id='episode', score=.25)))
        return result

    def Reset(self, request, context):
        self.resets.append(request)
        return pb.EnvState(episode_id='new-episode', state=struct(dict(ready=True, task=request.task or 'stack_bowls')))

    def ExecuteAction(self, requests, context):
        for request in requests:
            self.actions.append(request)
        yield pb.ActionEvent(action=pb.ActionStatus(status='succeeded', request_id=request.request_id,
            executed_sequence=request.sequence))


@pytest.fixture
def simulation():
    service = Simulation()
    server = grpc.server(ThreadPoolExecutor(max_workers=4))
    rpc.add_StateServicer_to_server(service, server)
    rpc.add_MotionServicer_to_server(service, server)
    rpc.add_EnvServicer_to_server(service, server)
    address = f'127.0.0.1:{server.add_insecure_port("127.0.0.1:0")}'
    server.start()
    with grpc.insecure_channel(address) as channel:
        service.transport = RapTransport(channel)
        service.address = address
        yield service
    server.stop(0).wait()


def test_native_discovery_does_not_claim_desktop_vla(simulation):
    connection = dict(id='sim', motion_addr=simulation.address)
    descriptor = rap_discovery.describe_input(connection)
    registry = Registry()
    registry.connections['sim'] = connection
    profile = registry.resolve('sim', {})
    assert profile['kind'] == 'simulation'
    assert profile['reset_before_run']
    assert not profile['teleop_available']
    assert descriptor['env']['current_task'] == 'stack_bowls'
    assert 'ExecuteActionChunk' not in descriptor['interfaces']
    assert 'SetGrippers' in descriptor['interfaces']
    # 有意偏离 main（见 docs/MAIN_PARITY.md）：VLA 注册表只能存 harrix/wallx，
    # RoboDojo 用 EEF 契约 + harrix 才能跑现场唯一后端；但不是任意 VLA 都宣称兼容。
    assert rap_discovery.supports_vla(descriptor, {'transport': 'harrix-msgpack'})
    assert not rap_discovery.supports_vla(descriptor, {'transport': 'wallx-unified'})
    state = simulation.transport.GetState()
    assert state.left.gripper == .5 and state.right.end_pose[-1] == 1
    assert simulation.transport.GetObs(GetObsRequest(rgb_only=True)).camera_front.data == b'jpeg'


def test_env_reset_preserves_zero_seed_and_episode_fence(simulation):
    transport = simulation.transport
    assert transport.env_read('GetScore')['score'] == .25
    transport.env_reset(seed=0, expected_episode_id='episode', request_id='reset-1', task='stack_bowls', options={'step_limit': 2000})
    request = simulation.resets[0]
    assert request.HasField('seed') and request.seed == 0
    assert request.expected_episode_id == 'episode' and request.request_id == 'reset-1'
    assert request.options['step_limit'] == 2000
    transport.env_reset()
    assert not simulation.resets[1].HasField('seed')


def runtime(simulation):
    return SimpleNamespace(_system0_selected_id=lambda: 'sim', _system0_motion_addr=lambda _: simulation.address,
        _run_lock=threading.Lock(), _active={}, _teleop_state={}, SYSTEM0_REGISTRY=SimpleNamespace(errors={}),
        SYSTEM0_BY_ID={'sim': {'descriptor': {'env': {'backend': 'robodojo'}}}})


def test_native_action_and_reads_use_rap_and_release_ownership(simulation):
    server = runtime(simulation)
    request = dict(system0='sim', targets=[dict(instance_id='left', capability='move_eef', action={'target_pose': [0,0,0,0,0,0,1]})])
    with patch('motion_client.stub_raw', return_value=simulation.transport):
        result, code = rap_console.execute(server, request)
        assert code == 200 and result['ok']
        assert simulation.actions[0].targets[0].instance_id == 'left'
        assert not server._run_lock.locked()
        result, code = rap_console.read(server, 'sim')
        assert code == 200 and result['env']['score']['score'] == .25
        assert len(simulation.env_reads) == 1 and simulation.env_reads[0].include_score
        assert result['env']['state']['episode_id'] == result['env']['score']['episode_id']
        assert rap_console.read(server, 'stale')[1] == 409
        assert rap_console.execute(server, {**request, 'system0': 'stale'})[1] == 409
        with server._run_lock:
            assert rap_console.execute(server, request)[1] == 409
        server._teleop_state['active'] = True
        assert rap_console.execute(server, request)[1] == 409
        server._teleop_state.clear()
        assert rap_console.execute(server, {**request, 'targets': []})[1] == 400
        assert rap_console.execute(server, {**request, 'targets': [dict(instance_id='left', capability='state', action={})]})[1] == 400
        assert len(simulation.actions) == 1


def test_config_reports_empty_compatibility_without_exposing_all_models():
    import server
    with patch.object(server, '_system0_vla_options', return_value=[]):
        assert server._config_payload()['vla_compatible_ids'] == []


def test_env_snapshot_without_score_and_reset_http_shape(simulation):
    snapshot = simulation.transport.env_snapshot()
    assert snapshot == {'state': {'episode_id': 'episode', 'ready': True, 'task': 'stack_bowls'}}
    assert not simulation.env_reads[-1].include_score
    result = simulation.transport.env_reset(seed=0)
    assert result == {'episode_id': 'new-episode', 'ready': True, 'task': 'stack_bowls'}


def test_native_gripper_is_separate_from_measured_opening(simulation):
    from cerebellum_robot.robot_rpc import RobotRpc
    from server_obs import _arm_dict
    with RobotRpc(simulation.address) as client:
        state = client.get_state()
    assert state['left']['gripper'] == .5
    assert state['left']['gripper_native'] == .7
    assert _arm_dict(simulation.transport.GetState().left)['gripper_native'] == .7


def test_feedback_units_survive_http_and_recording_projections():
    from cerebellum_robot.motion_pb2 import RobotState
    from server_obs import _arm_dict
    from platform_recording import _arm_payload
    state = RobotState()
    state.left.gripper = 1
    state.left.gripper_range.extend([0, 1])
    state.left.gripper_unit = 'normalized_0_1'
    state.right.gripper = .02
    state.right.gripper_range.extend([0, .04])
    state.right.gripper_unit = 'm'
    for project in (_arm_dict, _arm_payload):
        assert project(state.left)['gripper_range'] == [0, 1]
        assert project(state.left)['gripper_unit'] == 'normalized_0_1'
        assert project(state.right)['gripper_range'] == [0, .04]
        assert project(state.right)['gripper_unit'] == 'm'
        assert project(state.right)['gripper'] == .02
        assert 'gripper_range' not in project(RobotState().left)


def test_native_gripper_controls_child_devices_with_control_step_timing(simulation):
    from cerebellum_robot.motion_pb2 import SetGrippersRequest
    result = simulation.transport.SetGrippers(SetGrippersRequest(left=.2, right=.8, duration_s=1))
    assert result.ok
    targets = simulation.actions[-1].targets
    assert [(t.instance_id, t.capability) for t in targets] == [
        ('left.gripper', 'set_gripper_position'), ('right.gripper', 'set_gripper_position')]
    assert [MessageToDict(t.action) for t in targets] == [
        {'position': .2, 'steps': 25}, {'position': .8, 'steps': 25}]


@pytest.mark.parametrize('transport', ['wallx-public-v2', 'harrix-msgpack'])
def test_model_requests_send_only_even_when_older_runtime_advertises_tracking(monkeypatch, transport):
    from cerebellum_robot.robot_rpc import RobotRpc

    description = pb.Description()
    for arm in ('arm1', 'arm2'):
        cap = description.capabilities.add(instance_id=arm, capability='follow_trajectory')
        modes = ['commands_sent', 'commands_sent_with_tracking']
        cap.definition.input.update({'properties': {'completion': {'enum': modes}}})

    def execute(targets, **options):
        assert [target['action']['completion'] for target in targets] == ['commands_sent'] * 2
        return pb.ActionStatus(status='succeeded'), 0, ''

    with RobotRpc('127.0.0.1:1', vla_transport_name=transport) as robot:
        frame = 'environment_world' if transport == 'wallx-public-v2' else 'init_ee_pose'
        monkeypatch.setattr(robot, '_prepare_model_trajectory_rows',
                            lambda rows, caps, request_id: (rows, frame))
        monkeypatch.setattr(robot, 'get_state', lambda: {})
        monkeypatch.setitem(robot._stub.__dict__, '_native_description', None)
        monkeypatch.setattr(robot._stub, 'describe', lambda timeout: description)
        monkeypatch.setattr(robot._stub, 'arm_targets',
                            lambda: [pb.TargetRef(instance_id=arm) for arm in ('arm1', 'arm2')])
        monkeypatch.setattr(robot._stub, '_tx_target', lambda target: target)
        monkeypatch.setattr(robot._stub, 'execute', execute)
        assert robot.execute_action_chunk([[0.] * 14])['ok']


def test_robodojo_eef_policy_when_joint_capability_is_also_declared(simulation):
    """RoboDojo 有意保持 EEF 契约（VLA 注册表不能存 openpi-joint14）。

    即使运行时同时声明了 move_joints，平台仍按 EEF 绝对位姿执行：这是现场唯一
    可跑 VLA 的路径，见 docs/MAIN_PARITY.md。move_joints 仍保留在 rap_capabilities
    里供归零/直连动作使用。
    """
    from cerebellum_robot.robot_rpc import RobotRpc
    simulation.joints = True
    descriptor = rap_discovery.describe_input(dict(id='sim', motion_addr=simulation.address))
    assert descriptor['motion_contract'] == 'rap://robodojo/move-eef/v2'
    assert rap_discovery.supports_vla(descriptor, {'transport': 'harrix-msgpack'})
    assert not rap_discovery.supports_vla(descriptor, {'transport': 'openpi-joint14'})
    rows = [[.1]*6 + [.2] + [-.1]*6 + [.8], [.3]*6 + [.4] + [-.3]*6 + [.6]]
    with RobotRpc(simulation.address) as client:
        assert client.execute_action_chunk(rows, control_dt_s=.04)['ok']
    assert len(simulation.actions) == 2
    for request, row in zip(simulation.actions, rows):
        assert [t.instance_id for t in request.targets] == ['left', 'right']
        for t, offset in zip(request.targets, [0, 7]):
            assert t.capability == 'move_eef'
            action = MessageToDict(t.action)
            assert action['steps'] == 100 and action['completion'] == 'commands_sent'
            assert action['gripper'] == row[offset+6]
            assert action['target_pose'][:3] == row[offset:offset+3]


@pytest.mark.parametrize("routes", [("arm4", "arm3"), ("right", "vendor-arm")])
def test_v3_arm_state_read_uses_described_sides_at_the_rpc_boundary(routes):
    from cerebellum_robot.rap_v3_protocol import rap_pb2 as v3, rap_pb2_grpc as v3rpc

    class StateOnly(v3rpc.RAPServicer):
        def Describe(self, request, context):
            result = v3.Description(protocol_version="3", runtime_id="arm-state-example")
            for route, side in reversed(list(zip(routes, ("left", "right")))):
                result.devices.add(instance_id=route, type="arm", semantics={"side": side})
                result.capabilities.add(instance_id=route, capability="state",
                    definition=v3.CapabilityDefinition(
                        profile="rap://arm-state/v1", kind="state", access="read"))
            return result

        def Read(self, request, context):
            assert [target.instance_id for target in request.targets] == list(routes)
            result = v3.DataFrame()
            for i, target in enumerate(request.targets, 1):
                result.samples.add(target=target, values={"gripper": float(i), "joints_pos": [i]})
            yield result

    server = grpc.server(ThreadPoolExecutor(max_workers=2))
    v3rpc.add_RAPServicer_to_server(StateOnly(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    try:
        with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
            transport = RapTransport(channel)
            state = next(transport.StreamState(SimpleNamespace(rate_hz=5)))
            assert list(state.left.joints_pos) == [1]
            assert list(state.right.joints_pos) == [2]
    finally:
        server.stop(0).wait()
