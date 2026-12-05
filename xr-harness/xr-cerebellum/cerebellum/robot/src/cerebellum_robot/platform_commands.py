"""Internal command RPC routing; managed clients never fall back to device writes."""
import os
import threading
import uuid

import grpc
from .rap_protocol import rap_pb2_grpc as rpc

_controller=None


def install_controller(token):
    global _controller
    _controller=(os.getpid(),token) if token else None


class Motion:
    rpc_type=rpc.MotionStub
    endpoint_env=None
    def __init__(self,address,upstream,*,owner=None,token=None,
                 command_endpoint=None,control_endpoint=None,env_endpoint=None):
        self.address=address;self.upstream=upstream
        # Explicit routing lets one in-process caller hold a scoped gateway
        # credential without mutating process-wide CEREBELLUM_COMMAND_* env
        # (which would leak into a concurrently launching worker).
        self.owner_override=owner
        self.token_override=token
        self.command_endpoint=command_endpoint
        self.control_endpoint=control_endpoint
        self.env_endpoint=env_endpoint
        self.owner=owner or os.environ.get('CEREBELLUM_COMMAND_OWNER') or uuid.uuid4().hex
        self.lock=threading.Lock();self.channels={};self.managed=False

    def _endpoint(self,control):
        if control and self.control_endpoint is not None:
            return self.control_endpoint
        if not control:
            if self.command_endpoint is not None:
                return self.command_endpoint
            if self.env_endpoint is not None:
                return self.env_endpoint
        return os.environ.get(self.endpoint_env or (
            'CEREBELLUM_CONTROL_ENDPOINT' if control else 'CEREBELLUM_COMMAND_ENDPOINT'),'')

    def _stub(self,control):
        endpoint=self._endpoint(control)
        if not endpoint:
            if self.managed: raise RuntimeError('platform command service is closed')
            return None,[]
        self.managed=True
        with self.lock:
            if endpoint not in self.channels:
                channel=grpc.insecure_channel(endpoint,options=(('grpc.max_receive_message_length',32*1024*1024),))
                self.channels[endpoint]=(channel,self.rpc_type(channel))
            stub=self.channels[endpoint][1]
        if self.token_override is not None:
            token=self.token_override
        elif self.owner_override is not None:
            # A caller that supplied a scoped owner must never fall back to
            # the process-wide controller token (which is privileged and
            # bypasses the gateway reservation check).
            token=os.environ.get('CEREBELLUM_COMMAND_TOKEN','')
        else:
            token=os.environ.get('CEREBELLUM_COMMAND_TOKEN','')
            if _controller is not None and _controller[0]==os.getpid(): token=_controller[1]
        return stub,[('x-platform-token',token),('x-platform-device',self.address),('x-platform-owner',self.owner)]

    def ExecuteAction(self,requests,**kwargs):
        stub,metadata=self._stub(False)
        if stub is None: return self.upstream.ExecuteAction(requests,**kwargs)
        kwargs['metadata']=tuple(kwargs.get('metadata') or ())+tuple(metadata)
        return stub.ExecuteAction(requests,**kwargs)

    def Control(self,request,**kwargs):
        stub,metadata=self._stub(True)
        if stub is None: return self.upstream.Control(request,**kwargs)
        kwargs['metadata']=tuple(kwargs.get('metadata') or ())+tuple(metadata)
        return stub.Control(request,**kwargs)

    def close(self):
        with self.lock:
            channels=list(self.channels.values());self.channels.clear()
        for channel,_ in channels: channel.close()


class Env(Motion):
    rpc_type=rpc.EnvStub
    endpoint_env='CEREBELLUM_ENV_ENDPOINT'

    def _read(self, capability, options, request, kwargs):
        from . import platform_observations as pool
        if not pool.configured():
            if self.managed: raise RuntimeError('platform observation service is closed')
            return getattr(self.upstream,'Describe' if capability == 'description' else 'GetState')(request,**kwargs)
        self.managed=True
        from .rap_v3_protocol import rap_pb2 as v3
        from .rap_protocol import rap_pb2 as pb
        from google.protobuf.json_format import ParseDict, MessageToDict
        value=v3.ReadRequest(targets=[v3.TargetRef(instance_id='environment',capability=capability)],max_age_ms=100)
        value.options.update(options)
        try:
            result=pool.native_read(self.address,value,timeout=kwargs.get('timeout',3)).samples[0].values
        except Exception as exc:
            if getattr(exc,'code',None) in ('capability_unavailable','unimplemented'):
                from .rap_connection import UnsupportedEnvironment
                raise UnsupportedEnvironment() from exc
            raise
        if capability == 'description': return result
        return ParseDict(MessageToDict(result,preserving_proto_field_name=True),pb.EnvState())

    def Describe(self,request,**kwargs): return self._read('description',{},request,kwargs)
    def GetState(self,request,**kwargs): return self._read('state',{'include_score':request.include_score},request,kwargs)

    def _write(self,method,request,kwargs):
        stub,metadata=self._stub(False)
        if stub is None:
            # Direct (no-gateway) fallback: the gateway's rap_addr pin check is
            # bypassed here, so verify the admitted endpoint matches this Env's
            # own address before opening any native Write. Prevents a rebound
            # device from receiving an env reset admitted for another address.
            expected_source = kwargs.get('expected_source')
            if expected_source is not None:
                from data_sources.registered_targets import _public_rap_addr
                pin = expected_source.get('pin') or {}
                admitted = _public_rap_addr(pin.get('rap_addr'))
                if admitted and admitted != _public_rap_addr(self.address):
                    from .rap_connection import SourceChanged
                    raise SourceChanged('admitted RAP endpoint changed')
            return getattr(self.upstream,method)(request,**kwargs)
        kwargs['metadata']=tuple(kwargs.get('metadata') or ())+tuple(metadata)
        return getattr(stub,method)(request,**kwargs)

    def Reset(self,request,**kwargs): return self._write('Reset',request,kwargs)
    def SetRecording(self,request,**kwargs): return self._write('SetRecording',request,kwargs)
