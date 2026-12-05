"""Public operation delivery, read-only shutdown and failed cleanup admission."""
import asyncio
import grpc
import pytest
from rap.tests.support.client_helpers import collect_write
from rap.protocol import rap_pb2 as pb
from rap.tests.test_runtime import running

def test_operation_finishing_during_delivery_still_emits_terminal_snapshot():
    from rap.tests.support.mock import MockAdapter
    from rap.io import CapabilityIO
    from rap.runtime import Runtime
    async def run():
        adapter=MockAdapter()
        runtime=Runtime(adapter.capabilities,adapter,adapter,devices=adapter.devices)
        io=CapabilityIO(runtime)
        operation=pb.OperationStatus(request_id='race',operation_id='op',status='running')
        io.history['race']=(None,operation,None)
        stream=io.read(pb.ReadRequest(mode=pb.CONTINUOUS,operation=pb.OperationQuery(request_id='race')))
        assert (await anext(stream)).operation.status=='running'
        operation.status='cancelled'
        assert (await anext(stream)).operation.status=='cancelled'
        with pytest.raises(StopAsyncIteration): await anext(stream)
        await runtime.close()
    asyncio.run(run())


def test_read_only_discovery_has_no_writers_and_shutdown_does_not_stop():
    from rap.tests.support.mock import MockAdapter
    from rap.io import CapabilityIO
    from rap.runtime import Runtime
    async def run():
        adapter=MockAdapter()
        runtime=Runtime(adapter.capabilities,adapter,adapter,devices=adapter.devices,env=adapter,read_only=True)
        io=CapabilityIO(runtime)
        desc=await io.describe(pb.DescribeRequest())
        assert all(c.definition.access=='read' for c in desc.capabilities)
        assert not any(c.capability in ('control','reset','set_position') for c in desc.capabilities)
        await runtime.close()
        assert adapter.stops==0
    asyncio.run(run())


def test_native_cleanup_failure_blocks_next_action():
    from rap.tests.support.mock import MockAdapter
    from rap.tests.test_runtime import action
    class BrokenCleanup(MockAdapter):
        def finish_action(self,context): raise RuntimeError('device drain failed')
    async def run():
        adapter=BrokenCleanup()
        async with running(adapter) as (runtime,_,client):
            result=await collect_write(client,action(),request_id='cleanup-failure')
            assert result.status=='failed' and runtime.control_error
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await collect_write(client,action(),request_id='must-not-start')
            assert error.value.code()==grpc.StatusCode.FAILED_PRECONDITION
            assert adapter.executions==1
    asyncio.run(run())
