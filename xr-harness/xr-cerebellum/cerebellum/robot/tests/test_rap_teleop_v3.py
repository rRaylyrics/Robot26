"""Real RAP v3 servers and bundled Desktop control; all hardware is in memory."""
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

RUNTIME = Path(os.environ.get('RAP_RUNTIME_SOURCE', str(Path(__file__).resolve().parents[4] / 'rap-runtime'))).resolve()

CLIENT = r'''
import sys,time,grpc
from rap_discovery import describe_input
from system0_requirements import input_modes
from cerebellum_robot.rap_control import plan,Teleoperation
from cerebellum_robot.rap_transport import RapTransport
from cerebellum_robot.robot_rpc import RobotRpc
from cerebellum_robot.rap_protocol import rap_pb2 as pb

def profile(port):
    conn=dict(id='desktop-'+port,motion_addr='127.0.0.1:'+port)
    return dict(connection=conn,descriptor=describe_input(conn))
a,b,simulation,robodojo=map(profile,sys.argv[1:])
assert input_modes(a['descriptor'])['handles']
assert input_modes(a['descriptor'])['default']=='handles'
assert input_modes(a['descriptor'])['source_roles']==[]
assert input_modes(b['descriptor'])['handles']
assert plan(a,a)['mode']=='native_teleop'
assert plan(a,b)['mode']=='pose'
assert plan(a,a,reverse_gripper=True)['mode']=='pose'
assert plan(a,a,prefer_native=False)['guiding']==['arm3','arm4']
plain=RobotRpc(simulation['connection']['motion_addr'])
assert plain.get_state()['left']['end_pose'][0]==.4
plain.close()
command=RobotRpc(simulation['connection']['motion_addr'],command_pose_feedback=True)
assert command.get_state()['left']['end_pose'][0]==.5
stream=command.stream_state(20,timeout_s=2)
try:assert next(stream)['left']['end_pose'][0]==.5
finally:stream.close();command.close()
for destination in (a,b,simulation,robodojo):
    cfg=plan(a,destination)
    assert cfg['grippers']==[True,True]
    session=Teleoperation(cfg).start()
    try:
        time.sleep(.15)
        assert not session.error,session.error
        assert session.progress>=2
    finally:
        session.stop()
    # A resumed session builds its new mapping from current observations.
    resumed=Teleoperation(cfg).start()
    resumed.stop()
# Exercise the same ownership path as a task handing control back after teleop.
from unittest.mock import patch
from execution.gateway import Gateway
from execution.ipc import Server
from execution.teleop import TeleopControl

addresses = [profile['connection']['motion_addr'] for profile in (a,b)]
gateway = Gateway(lambda: addresses)
service = Server(gateway).start()
try:
    for destination in (a,b):
        address = destination['connection']['motion_addr']
        model_owner = 'model-' + destination['connection']['id']
        gateway.reserve(address,model_owner)
        controls = TeleopControl(gateway,model_owner,command_service=service)
        session = Teleoperation(plan(a,destination))
        controls.bind(session)
        try:
            session.start()
            assert gateway.snapshot(address)['holder']==controls.owner
            session.stop()
            assert session.action.status in ('succeeded','cancelled')
            with patch.object(gateway, '_stop', wraps=gateway._stop) as stop:
                controls.close()
            assert all(args.args[0] is not gateway.devices[address] for args in stop.call_args_list)
            snapshot = gateway.snapshot(address)
            assert snapshot['holder']==model_owner,snapshot
            assert not snapshot['blocked'],snapshot
        finally:
            session.stop()
            controls.close()
            assert not gateway.revoke_owner(model_owner)
finally:
    service.close()

# Use the actual RobotRpc path used by platform measured-trajectory replay.
# Same-machine mirror is one atomic four-arm batch; split mirror hits both RAPs.
for master,destination in ((a,a),(b,a),(a,simulation),(a,robodojo)):
    follow=plan(master,destination,follow=True)
    client=RobotRpc(destination['connection']['motion_addr'],command_pose_feedback=True)
    client.follow_config=follow
    try:
        state=client.get_state()
        row=[]
        from cerebellum_robot.rap_control import rpy
        for side in ('left','right'):
            arm=state[side]
            row.extend(list(arm['end_pose'][:3])+rpy(arm['end_pose'][3:])+[arm['gripper']])
        row[0]+=.001;row[7]+=.001
        result=client.execute_action_chunk([row],request_id='replay-'+master['connection']['id']+'-'+destination['connection']['id'],control_dt_s=.04,interpolation=1)
        assert result['ok'],result
    finally:
        client.close()
'''

SERVER = r'''
import asyncio,copy,subprocess,sys,time
from rap.adapters.desktop.adapter import Desktop
from rap.adapters.desktop.driver.controller import ActionController,SafetyConfig
from rap.adapters.desktop.tests.fake_native import MockBackend
from rap.runtime import Runtime
from rap.server import start_server

class Backend(MockBackend):
    native_teleoperation_available=True
    joystick_available=True
    def get_joystick_state(self,side):
        return dict(timestamp_unix_ms=int(time.time()*1000),buttons={k:False for k in ('joy_button','sw1','sw2','sw3','sw4')},axes=dict(x=0,y=0,trigger=.25))
    def __init__(self):
        super().__init__()
        self.master=super().get_state()
        self.native=False;self.guiding=False;self.calls=[]
    def get_master_state(self):
        result=copy.deepcopy(self.master)
        result.timestamp_unix_ms=int(time.time()*1000)
        result.left.gripper=result.right.gripper=.25
        if self.guiding:
            result.left.end_pose[0]+=.001*(time.monotonic()%1)
        return result
    def set_master_control(self, enabled, *, hand_guiding=False):
        self.guiding=hand_guiding
    def send_master_poses(self,left,right):
        self.master.left.end_pose=list(left);self.master.right.end_pose=list(right)
    def set_native_teleoperation(self,enabled):
        self.native=enabled;self.calls.append(enabled)
    def end_control(self,reason=''):
        self.guiding=False
        super().end_control(reason)

class SimulationWorker:
    def __init__(self):
        from rap.adapters.x2real.tests.test_x2real_official import FakeWorker,info_for
        self.base=FakeWorker(info_for(('arx_r5','default')))
        self.info=self.base.info;self.prepared=[]
    def call(self,method,**params):
        if method=='snapshot':
            self.base.snapshot['timestamp_unix_ns']=time.time_ns()
            return copy.deepcopy(self.base.snapshot)
        if method=='prepare':
            self.prepared.append(copy.deepcopy(params['targets']))
            for target in params['targets']:
                side={'arm1':'left','arm2':'right'}[target['instance_id']]
                row=target['action']['steps'][-1]
                arm=self.base.snapshot['arms'][side]
                arm['tcp_pose']=list(row[:3])+[0,0,0,1]
                arm['end_pose']=[row[0]-.1,*row[1:3],0,0,0,1]
                if row[6] is not None:arm['gripper']=row[6]
            return dict(accepted=True,episode_id='episode-1')
        if method=='tick':
            return dict(done=True,completion='commands_sent',executed_steps=1,feedback={})
        return self.base.call(method,**params)
    def close(self):self.base.close()
    def reset(self,**params):return self.base.reset(**params)

async def main():
    servers=[];runtimes=[];adapters=[];backends=[];controllers=[];ports=[]
    batches=[]
    for i in range(2):
        backend=Backend();backends.append(backend)
        controller=ActionController(backend,SafetyConfig(log_path='',hold_duration_s=.001))
        controllers.append(controller)
        adapter=Desktop(controller);adapters.append(adapter)
        original=adapter.execute
        def execute(targets,context,original=original,i=i):
            batches.append((i,copy.deepcopy(targets)))
            return original(targets,context)
        adapter.execute=execute
        from rap.adapters.common.arm_group import ArmGroup
        public=ArmGroup(adapter,'desktop')
        runtime=Runtime(public.capabilities,public,public,devices=public.devices)
        runtimes.append(runtime)
        server,port=await start_server(runtime);servers.append(server);ports.append(str(port))
    from rap.adapters.x2real.engine import X2RealOfficial
    worker=SimulationWorker();simulation=X2RealOfficial(worker)
    runtime=Runtime(simulation.capabilities,simulation,simulation,devices=simulation.devices,env=simulation.env)
    runtimes.append(runtime)
    server,port=await start_server(runtime);servers.append(server);ports.append(str(port))
    from rap.adapters.robodojo.adapter import RoboDojoAdapter
    from rap.adapters.robodojo.policy import opening_interface
    from rap.adapters.robodojo.tests.test_robodojo import FakeWorker as DojoWorker
    dojo_worker=DojoWorker();dojo_worker.info=copy.deepcopy(dojo_worker.info)
    dojo_worker.info['gripper_opening_maps']={arm:dict(state_closed=0,state_open=1,command_closed=.01/.054,
        command_open=1,closing_preload=0,source='offline test joint endpoints') for arm in ('arm1','arm2')}
    dojo=ArmGroup(opening_interface(RoboDojoAdapter(dojo_worker)),'robodojo')
    runtime=Runtime(dojo.capabilities,dojo,dojo,devices=dojo.devices,env=dojo.env)
    runtimes.append(runtime)
    server,port=await start_server(runtime);servers.append(server);ports.append(str(port))
    try:
        result=await asyncio.to_thread(subprocess.run,[sys.executable,'-c',CLIENT,*ports],capture_output=True,text=True,timeout=40)
        assert result.returncode==0,result.stdout+result.stderr
        # Two direct sessions and one platform-owned same-runtime session.
        assert sum(backends[0].calls)==3,backends[0].calls
        assert any(method=='prepare' and all(t['action']['mode']=='track' for t in params['targets'])
            for method,params in dojo_worker.calls if method=='prepare')
        assert worker.prepared
        assert abs(worker.prepared[0][0]['action']['steps'][0][0]-.5)<.002
        assert any(all(t['action']['steps'][-1][6]==.75 for t in batch) for batch in worker.prepared)
        assert not any(b.native or b.control_active for b in backends)
        native=[t for i,ts in batches for t in ts if t['capability']=='native_teleoperation']
        assert native
        assert all(t['instance_id']=='robot' for t in native)
        assert any(i==0 and {t['capability'] for t in ts}=={'hand_guiding'} for i,ts in batches)
        assert any(i==1 and {t['instance_id'] for t in ts}=={'arm1','arm2'} for i,ts in batches)
        assert any({t['instance_id'] for t in ts}=={'arm1','arm2','arm3','arm4'} for i,ts in batches)
        assert any(i==1 and {t['instance_id'] for t in ts}=={'arm3','arm4'} for i,ts in batches)
    finally:
        for server in servers:await server.stop(0)
        for runtime in runtimes:await runtime.close()
        for controller in controllers:controller.close()
asyncio.run(main())
'''


def test_native_split_teleop_and_replay_mirror_over_real_v3():
    if not all((RUNTIME / 'rap/adapters' / name).is_dir() for name in ('desktop', 'x2real')):
        pytest.skip('Desktop and X2Real adapters are required for multi-adapter teleoperation')
    env={**os.environ,'PYTHONPATH':os.pathsep.join([
        str(RUNTIME), str(Path(__file__).resolve().parents[3] / 'platform'),
        str(Path(__file__).resolve().parents[1] / 'src'),os.environ.get('PYTHONPATH','')])}
    result=subprocess.run([sys.executable,'-c','CLIENT='+repr(CLIENT)+'\n'+textwrap.dedent(SERVER)],
                          capture_output=True,text=True,env=env,timeout=55)
    assert result.returncode==0,result.stdout+result.stderr
