"""Separate action and control RPC pools so a long action cannot queue a stop."""
from concurrent.futures import ThreadPoolExecutor
import copy
import hmac
import os
import secrets
import threading
import uuid

import grpc
from cerebellum_robot.rap_protocol import rap_pb2_grpc as rpc
from cerebellum_robot import platform_commands
from .gateway import ControlError


class Server:
    def __init__(self,gateway):
        self.gateway=gateway
        self.credentials={}
        self.tasks={}
        self.expected_sources={}
        self.reserved_workers=set()
        self.credential_lock=threading.Lock()
        self.controller_token=secrets.token_urlsafe(32)
        owner=self
        class Handler(rpc.MotionServicer,rpc.EnvServicer):
            def __init__(self,mode): self.mode=mode
            def identity(self,context):
                values=dict(context.invocation_metadata())
                token=values.get('x-platform-token','')
                privileged=hmac.compare_digest(token,owner.controller_token)
                address=values.get('x-platform-device','');identity=values.get('x-platform-owner','')
                if not privileged:
                    with owner.credential_lock: credential=owner.credentials.get(token)
                    if credential is None or identity!=credential[0] or address not in credential[1]:
                        context.abort(grpc.StatusCode.PERMISSION_DENIED,'invalid platform credential or owner')
                if not address or not identity:
                    context.abort(grpc.StatusCode.INVALID_ARGUMENT,'device and owner required')
                return address,identity,privileged
            def revalidate(self,context,address,identity,privileged):
                if privileged: return
                token=dict(context.invocation_metadata()).get('x-platform-token','')
                with owner.credential_lock: credential=owner.credentials.get(token)
                if credential is None or identity!=credential[0] or address not in credential[1]:
                    raise ControlError('owner_mismatch','worker credential revoked')
            def fail(self,context,exc):
                if isinstance(exc,grpc.RpcError): context.abort(exc.code(),exc.details())
                code=getattr(exc,'code','command_failed')
                status={'owner_mismatch':grpc.StatusCode.PERMISSION_DENIED,
                        'owner_revoked':grpc.StatusCode.PERMISSION_DENIED,
                        'unregistered_device':grpc.StatusCode.PERMISSION_DENIED,
                        'control_busy':grpc.StatusCode.RESOURCE_EXHAUSTED,
                        'control_reserved':grpc.StatusCode.RESOURCE_EXHAUSTED,
                        'reset_in_progress':grpc.StatusCode.RESOURCE_EXHAUSTED,
                        'request_id_required':grpc.StatusCode.INVALID_ARGUMENT,
                        'recording_enabled_required':grpc.StatusCode.INVALID_ARGUMENT,
                        'unknown_owned_action':grpc.StatusCode.NOT_FOUND}.get(code,grpc.StatusCode.FAILED_PRECONDITION)
                context.abort(status,str(exc))
            def ExecuteAction(self,requests,context):
                if self.mode!='action': context.abort(grpc.StatusCode.UNIMPLEMENTED,'action endpoint required')
                address,identity,privileged=self.identity(context)
                try:
                    with owner.credential_lock:
                        source=copy.deepcopy(owner.expected_sources.get(identity,{}).get(address))
                    source_args={'expected_source':source} if source is not None else {}
                    yield from owner.gateway.execute(address,identity,requests,register_cancel=context.add_callback,authorize=lambda:self.revalidate(context,address,identity,privileged),privileged=privileged,**source_args)
                except Exception as exc: self.fail(context,exc)
            def Control(self,request,context):
                if self.mode!='control': context.abort(grpc.StatusCode.UNIMPLEMENTED,'control endpoint required')
                address,identity,privileged=self.identity(context)
                timeout=min(10.,context.time_remaining() or 10.)
                try: return owner.gateway.control(address,identity,request,timeout=timeout,privileged=privileged,authorize=lambda:self.revalidate(context,address,identity,privileged))
                except Exception as exc: self.fail(context,exc)
            def env_write(self,method,request,context):
                if self.mode!='environment': context.abort(grpc.StatusCode.UNIMPLEMENTED,'environment endpoint required')
                address,identity,privileged=self.identity(context)
                limit = 1200. if method == 'Reset' else 300.
                timeout=min(limit,context.time_remaining() or limit)
                try:
                    with owner.credential_lock:
                        source=copy.deepcopy(owner.expected_sources.get(identity,{}).get(address))
                    source_args={'expected_source':source} if source is not None else {}
                    return owner.gateway.env_write(address,identity,method,request,timeout=timeout,
                        privileged=privileged,register_cancel=context.add_callback,
                        authorize=lambda:self.revalidate(context,address,identity,privileged),**source_args)
                except Exception as exc: self.fail(context,exc)
            def Reset(self,request,context): return self.env_write('Reset',request,context)
            def SetRecording(self,request,context): return self.env_write('SetRecording',request,context)
        self.pools=[];self.servers=[];self.endpoints=[]
        for mode in ('action','control','environment'):
            pool=ThreadPoolExecutor(8,thread_name_prefix=mode+'-rpc')
            server=grpc.server(pool,maximum_concurrent_rpcs=32,options=(('grpc.max_receive_message_length',32*1024*1024),))
            handler=Handler(mode)
            rpc.add_MotionServicer_to_server(handler,server)
            rpc.add_EnvServicer_to_server(handler,server)
            port=server.add_insecure_port('127.0.0.1:0')
            self.pools.append(pool);self.servers.append(server);self.endpoints.append(f'127.0.0.1:{port}')

    def start(self):
        for server in self.servers: server.start()
        os.environ['CEREBELLUM_COMMAND_ENDPOINT']=self.endpoints[0]
        os.environ['CEREBELLUM_CONTROL_ENDPOINT']=self.endpoints[1]
        os.environ['CEREBELLUM_ENV_ENDPOINT']=self.endpoints[2]
        platform_commands.install_controller(self.controller_token)
        return self

    def worker_environment(self,addresses,*,task_id=None,expected_sources=None):
        addresses=frozenset(addresses)
        if not addresses or not addresses<=set(self.gateway.allowed()):
            raise ValueError('worker commands require registered devices')
        sources=copy.deepcopy(expected_sources or {})
        if not set(sources)<=addresses:
            raise ValueError('source pins require authorized addresses')
        identity=uuid.uuid4().hex;token=secrets.token_urlsafe(32)
        with self.credential_lock:
            if len(self.credentials)>=4096: raise RuntimeError('command credential capacity reached')
            if task_id is not None and task_id in self.tasks:
                raise RuntimeError('task already has an active command identity')
            self.credentials[token]=(identity,addresses)
            self.expected_sources[identity]=sources
            if task_id is not None: self.tasks[task_id]=identity
        return {'CEREBELLUM_COMMAND_OWNER':identity,'CEREBELLUM_COMMAND_TOKEN':token}

    def task_owner(self,task_id):
        with self.credential_lock: return self.tasks.get(task_id)

    def pin_owner_sources(self,identity,sources):
        """Trusted in-process controller scope (teleop); never accepted via RPC."""
        sources=copy.deepcopy(sources)
        if not set(sources)<=set(self.gateway.allowed()):
            raise ValueError('source pins require registered addresses')
        with self.credential_lock:
            previous=self.expected_sources.get(identity,{})
            if any(address in previous and previous[address]!=source
                   for address,source in sources.items()):
                raise ValueError('an admitted task source cannot be rebound')
            self.expected_sources.setdefault(identity,{}).update(sources)

    def clear_owner_sources(self,identity):
        with self.credential_lock: self.expected_sources.pop(identity,None)

    def _drop_worker_authorization_locked(self,identity):
        # Caller holds credential_lock.
        self.reserved_workers.discard(identity)
        self.expected_sources.pop(identity,None)
        for task,owner in list(self.tasks.items()):
            if owner==identity: self.tasks.pop(task)
        for token,credential in list(self.credentials.items()):
            if credential[0]==identity: self.credentials.pop(token)

    def reserve_worker(self,identity,*,with_tokens=False):
        with self.credential_lock:
            addresses=next((scope for owner,scope in self.credentials.values() if owner==identity),None)
            if addresses is None: raise ControlError('owner_revoked')
            self.reserved_workers.add(identity)
        try:
            if with_tokens:
                tokens=self.gateway.reserve_many(addresses,identity,with_tokens=True)
            else:
                self.gateway.reserve_many(addresses,identity)
                tokens=None
            with self.credential_lock:
                valid=any(owner==identity for owner,_ in self.credentials.values())
            if not valid: raise ControlError('owner_revoked')
            return tokens if with_tokens else None
        except BaseException:
            self.revoke_worker(identity)
            raise

    def allow_task_devices(self,task_id,addresses,*,expected_sources=None):
        """Reserve new follow devices before publishing configuration/authority.
        Old scope stays valid for cancellation until the task is revoked.
        """
        addresses=frozenset(addresses)
        if not addresses or not addresses<=set(self.gateway.allowed()):
            raise ValueError('worker commands require registered devices')
        sources=copy.deepcopy(expected_sources or {})
        if not set(sources)<=addresses:
            raise ValueError('source pins require authorized addresses')
        while True:
            with self.credential_lock:
                identity=self.tasks.get(task_id)
                if identity is None: return False
                previous=self.expected_sources.get(identity,{})
                if any(address in previous and previous[address]!=source
                       for address,source in sources.items()):
                    raise ValueError('an admitted task source cannot be rebound')
                reserved=identity in self.reserved_workers
            if reserved: self.gateway.reserve_many(addresses,identity)
            with self.credential_lock:
                if not reserved and identity in self.reserved_workers:
                    continue  # startup began reservation while scope was read
                for token,(owner,current) in self.credentials.items():
                    if owner==identity:
                        previous=self.expected_sources.get(identity,{})
                        if any(address in previous and previous[address]!=source
                               for address,source in sources.items()):
                            raise ValueError('an admitted task source cannot be rebound')
                        self.expected_sources.setdefault(identity,{}).update(sources)
                        self.credentials[token]=(owner,current|addresses)
                        return True
            break
        # Revocation raced acquisition; never leave a reservation for a dead worker.
        self.gateway.revoke_owner(identity,release_delegated=False)
        return False

    def revoke_worker(self,identity,*,reservation_token=None):
        if reservation_token is None:
            # Legacy callers keep the conservative revoke-everything path.
            with self.credential_lock:
                self._drop_worker_authorization_locked(identity)
            return self.gateway.revoke_owner(identity,release_delegated=False)
        # Validate the exact generation/owner while holding the gateway
        # admission lock, then remove authorization in the same critical
        # section.  Lock order matches Gateway.execute: gateway.lock ->
        # credential_lock.  A stale scoped token is a complete no-op.
        with self.gateway.lock:
            if not self.gateway.reservation_token_current_locked(
                    identity,reservation_token):
                return {}
            if any(device.reservation == identity and device.transferring
                   for device in self.gateway.devices.values()):
                # The first finalizer still owns stop/idle/stream proof.
                # Do not revoke that same owner a second time.
                return {'stop_in_progress': 'ownership handoff already in progress'}
            with self.credential_lock:
                self._drop_worker_authorization_locked(identity)
        return self.gateway.revoke_owner(identity,release_delegated=False,
                                         reservation_token=reservation_token)

    def close(self):
        self.gateway.close()
        for server in self.servers: server.stop(0).wait(3)
        for pool in self.pools: pool.shutdown(wait=False,cancel_futures=True)
        if os.environ.get('CEREBELLUM_COMMAND_ENDPOINT')==self.endpoints[0]:
            for name in ('CEREBELLUM_COMMAND_ENDPOINT','CEREBELLUM_CONTROL_ENDPOINT','CEREBELLUM_ENV_ENDPOINT','CEREBELLUM_COMMAND_TOKEN'):
                os.environ.pop(name,None)
            platform_commands.install_controller(None)
