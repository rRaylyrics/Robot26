from concurrent.futures import ThreadPoolExecutor
import threading
import time

import grpc
import pytest
from cerebellum_robot.rap_protocol import rap_pb2 as pb,rap_pb2_grpc as rpc
from cerebellum_robot import platform_observations as client
from observations.service import Service
from observations.ipc import Server
from observations.store import ObservationError


class Runtime(rpc.StateServicer):
    def __init__(self):
        self.calls=0
        self.entered=threading.Event()
        self.release=threading.Event();self.release.set()
        self.busy=False
        self.actions=['running','running','succeeded']

    def GetStatus(self,request,context):
        self.calls+=1
        self.entered.set()
        while not self.release.wait(.01):
            if not context.is_active(): return
        assert request.mode==pb.STATUS_ONCE
        if request.WhichOneof('query')=='action':
            if request.action.action_id=='missing': context.abort(grpc.StatusCode.NOT_FOUND,'unknown action')
            state=self.actions.pop(0) if len(self.actions)>1 else self.actions[0]
            yield pb.StatusResponse(action=pb.ActionStatus(action_id=request.action.action_id,status=state))
        else:
            yield pb.StatusResponse(runtime=pb.RuntimeStatus(healthy=True,busy=self.busy))


@pytest.fixture
def system():
    upstream=grpc.server(ThreadPoolExecutor(8));runtime=Runtime()
    rpc.add_StateServicer_to_server(runtime,upstream)
    port=upstream.add_insecure_port('127.0.0.1:0');upstream.start()
    address=f'127.0.0.1:{port}'
    service=Service(allowed=lambda:[address])
    try:
        # These tests exercise status sharing/cancellation, not server startup.
        # Establish the actual service channel before asserting RPC behavior;
        # ephemeral ports may be reused during the full integration suite.
        grpc.channel_ready_future(service.device(address).channel).result(timeout=3)
        yield service,runtime,address
    finally:
        runtime.release.set();client.install_local(None)
        service.close();upstream.stop(0).wait()


def test_overlapping_status_queries_share_rpc_but_completed_result_is_not_cached(system):
    service,runtime,address=system
    runtime.release.clear()
    barrier=threading.Barrier(8)
    def read(index):
        barrier.wait()
        request=pb.StatusRequest() if index%2 else pb.StatusRequest(runtime=pb.RuntimeQuery())
        return service.status(address,request)
    with ThreadPoolExecutor(8) as pool:
        futures=[pool.submit(read,n) for n in range(8)]
        assert runtime.entered.wait(1)
        time.sleep(.05)
        assert runtime.calls==1
        runtime.release.set()
        results=[f.result(2) for f in futures]
    assert runtime.calls==1
    results[0].runtime.busy=True
    assert all(not result.runtime.busy for result in results[1:])
    runtime.busy=True
    assert service.status(address,pb.StatusRequest()).runtime.busy
    assert runtime.calls==2


def test_worker_status_watch_coalesces_changes_and_stops_at_terminal(system):
    service,runtime,address=system
    server=Server(service).start()
    try:
        client.install_local(None)  # authenticate through the actual IPC endpoint
        reader=client.Reader(address,None)
        call=reader.GetStatus(pb.StatusRequest(action=pb.ActionQuery(action_id='a'),mode=pb.WATCH),timeout=2)
        assert [reply.action.status for reply in call]==['running','succeeded']
        assert runtime.calls==3
        assert reader.GetStatus(pb.StatusRequest(),timeout=1).__next__().runtime.healthy
        with pytest.raises(client.ObservationClientError) as error:
            next(reader.GetStatus(pb.StatusRequest(action=pb.ActionQuery(action_id='missing')),timeout=1))
        assert error.value.code=='status_not_found'
    finally: server.close()
    with pytest.raises(RuntimeError,match='not configured'):
        next(reader.GetStatus(pb.StatusRequest(),timeout=1))


def test_action_progress_deadline_is_recognized_across_observation_ipc(system):
    from cerebellum_robot.rap_transport import _rtc_read_timed_out

    service, runtime, address = system
    server = Server(service).start()
    client.install_local(None)
    reader = client.Reader(address, None)
    request = pb.StatusRequest(action=pb.ActionQuery(action_id="active-chunk"))
    try:
        runtime.release.clear()
        with pytest.raises(client.ObservationClientError) as error:
            next(reader.GetStatus(request, timeout=.15))
        assert _rtc_read_timed_out(error.value)
        runtime.release.set()
        assert next(reader.GetStatus(request, timeout=1)).action.status == "running"
    finally:
        runtime.release.set()
        server.close()


def test_retire_rejects_pending_status_and_allows_new_connection(system):
    service,runtime,address=system
    runtime.release.clear()
    with ThreadPoolExecutor(1) as pool:
        future=pool.submit(service.status,address,pb.StatusRequest(),3)
        assert runtime.entered.wait(1)
        service.retire(address)
        with pytest.raises(ObservationError): future.result(2)
    assert not service.status_pending
    runtime.release.set()
    assert service.status(address,pb.StatusRequest()).runtime.healthy


def test_status_cancel_does_not_close_other_consumers(system):
    service,runtime,address=system
    client.install_local(service)
    reader=client.Reader(address,None)
    watch=reader.GetStatus(pb.StatusRequest(mode=pb.WATCH),timeout=2)
    assert next(watch).runtime.healthy
    watch.cancel()
    with pytest.raises(StopIteration): next(watch)
    runtime.busy=True
    assert next(reader.GetStatus(pb.StatusRequest())).runtime.busy


def test_display_status_never_replaces_fresh_control_status(system):
    service,runtime,address=system
    request=pb.StatusRequest()
    assert not service.status(address,request,display_max_age_s=5).runtime.busy
    runtime.busy=True
    assert not service.status(address,request,display_max_age_s=5).runtime.busy
    assert runtime.calls==1
    assert service.status(address,request).runtime.busy
    assert runtime.calls==2
    service.retire(address)
    assert service.status(address,request,display_max_age_s=5).runtime.busy
    assert runtime.calls==3
