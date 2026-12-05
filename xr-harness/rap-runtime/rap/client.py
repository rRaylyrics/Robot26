"""Three methods, matching the three RAP RPCs. Read and Write always return streams."""
import grpc

from .model import GRPC_OPTIONS
from .protocol import rap_pb2 as pb, rap_pb2_grpc as rpc


class Client:
    def __init__(self, address="127.0.0.1:50055"):
        self.channel = grpc.aio.insecure_channel(address, options=GRPC_OPTIONS)
        self._rpc = rpc.RAPStub(self.channel)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.channel.close()

    def describe(self, request=None, **options):
        return self._rpc.Describe(request or pb.DescribeRequest(), **options)

    def write(self, requests=None, **options):
        return self._rpc.Write(requests, **options)

    def read(self, request=None, **options):
        return self._rpc.Read(request or pb.ReadRequest(), **options)
