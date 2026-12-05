from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import grpc
import pytest
from google.protobuf.empty_pb2 import Empty
from cerebellum_robot.rap_protocol import rap_pb2 as pb,rap_pb2_grpc as rpc
from cerebellum_robot.rap_transport import RapTransport
from execution.gateway import Gateway
from execution.ipc import Server


class Runtime(rpc.MotionServicer,rpc.StateServicer):
    def __init__(self):
        self.busy=False;self.stop=threading.Event();self.started=0;self.controls=[]
    def GetStatus(self,request,context):
        yield pb.StatusResponse(runtime=pb.RuntimeStatus(healthy=True,busy=self.busy))
    def ExecuteAction(self,requests,context):
        first=next(requests);self.started+=1;self.busy=True
        status=pb.ActionStatus(request_id=first.request_id,action_id='action-'+first.request_id,status='running')
        try:
            yield pb.ActionEvent(type='accepted',action=status)
            while context.is_active() and not self.stop.wait(.01): pass
        finally:self.busy=False
        status.status='cancelled'
        yield pb.ActionEvent(type='cancelled',action=status)
    def Control(self,request,context):
        self.controls.append(request.WhichOneof('command'))
        if request.WhichOneof('command')=='stop':
            self.stop.set();self.busy=False
            return pb.ControlResponse(stopped=Empty())
        if request.WhichOneof('command')=='cancel':
            self.stop.set()
            deadline=time.monotonic()+1
            while self.busy and time.monotonic()<deadline:time.sleep(.005)
            return pb.ControlResponse(action=pb.ActionStatus(request_id=request.cancel.request_id,status='cancelled'))
        return pb.ControlResponse(action=pb.ActionStatus(status='running',pause_requested=True))


def test_existing_transport_routes_commands_and_worker_cannot_control_another_owner():
    runtime=Runtime();pool=ThreadPoolExecutor(8);upstream=grpc.server(pool)
    rpc.add_MotionServicer_to_server(runtime,upstream);rpc.add_StateServicer_to_server(runtime,upstream)
    port=upstream.add_insecure_port('127.0.0.1:0');upstream.start()
    address=f'127.0.0.1:{port}'
    gateway=Gateway(lambda:[address]);server=Server(gateway).start()
    channel=grpc.insecure_channel(address);transport=RapTransport(channel,address=address)
    def packets(name):
        yield pb.ActionInput(request_id=name,sequence=1,targets=[pb.ActionTarget(instance_id='arm',capability='move')])
    try:
        call=transport.motion.ExecuteAction(packets('owner-one'))
        assert next(call).action.status=='running'
        assert gateway.snapshot(address)['request_id']=='owner-one'
        other=RapTransport(channel,address=address)
        with pytest.raises(grpc.RpcError) as conflict:
            next(other.motion.ExecuteAction(packets('owner-two')))
        assert conflict.value.code()==grpc.StatusCode.RESOURCE_EXHAUSTED
        assert runtime.started==1
        code='''
import sys,grpc
from cerebellum_robot.platform_commands import Motion
from cerebellum_robot.rap_protocol import rap_pb2 as pb
class Forbidden:
 def __getattr__(self,name):raise AssertionError('direct device call')
try:
 Motion(sys.argv[1],Forbidden()).Control(pb.ControlRequest(pause=pb.ActionQuery(request_id='owner-one')),timeout=2)
except grpc.RpcError as exc:
 assert exc.code()==grpc.StatusCode.PERMISSION_DENIED,exc
else:raise AssertionError('foreign worker was allowed to pause')
'''
        root=Path(__file__).resolve().parents[2]/'robot/src'
        result=subprocess.run([sys.executable,'-c',code,address],env={**os.environ,**server.worker_environment([address]),'PYTHONPATH':str(root)},
                              capture_output=True,text=True,timeout=5)
        assert result.returncode==0,result.stderr
        assert not runtime.controls
        assert other.motion.Control(pb.ControlRequest(stop=pb.StopRequest()),timeout=3).WhichOneof('result')=='stopped'
        assert not runtime.busy and not gateway.snapshot(address)['blocked']
        terminal = next(call)
        assert terminal.type == 'cancelled'
        assert terminal.action.request_id == 'owner-one'
        with pytest.raises(StopIteration): next(call)
        runtime.stop.clear()
        crash_code="""
import os,sys
from cerebellum_robot.platform_commands import Motion
from cerebellum_robot.rap_protocol import rap_pb2 as pb
class Forbidden:
 def __getattr__(self,name):raise AssertionError('direct device call')
call=Motion(sys.argv[1],Forbidden()).ExecuteAction(iter([pb.ActionInput(request_id='crashed-worker',sequence=1,
 targets=[pb.ActionTarget(instance_id='arm',capability='move')])]))
assert next(call).action.status=='running'
os._exit(0)
"""
        result=subprocess.run([sys.executable,'-c',crash_code,address],env={**os.environ,**server.worker_environment([address]),'PYTHONPATH':str(root)},
                              capture_output=True,text=True,timeout=5)
        assert result.returncode==0,result.stderr
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            state=gateway.snapshot(address)
            if state['owner'] is None and not runtime.busy:break
            time.sleep(.01)
        assert runtime.started==2
        assert not runtime.busy and gateway.snapshot(address)['owner'] is None
        assert not gateway.snapshot(address)['blocked']
        assert 'cancel' in runtime.controls
    finally:
        server.close();channel.close();upstream.stop(0).wait();pool.shutdown(wait=True)
