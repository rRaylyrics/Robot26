"""Internal platform observation client. Standalone SDK operation stays explicit.

When the resident platform publishes an endpoint, child processes must use it.
A failed platform request is never retried directly against the device.
"""
from __future__ import annotations
import base64
import json
import os
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler
from .rap_protocol import rap_pb2 as pb

_LOCAL = None
_HTTP = threading.local()


def _http_opener():
    # Building urllib's default handlers also loads the TLS trust store, even
    # for this HTTP-only loopback request. Reuse the handlers within a worker
    # thread; each call still supplies its current URL, token and timeout.
    opener = getattr(_HTTP, 'opener', None)
    if opener is None:
        opener = build_opener(ProxyHandler({}))
        _HTTP.opener = opener
    return opener


def install_local(service):
    global _LOCAL
    _LOCAL=service


def local_service():
    return _LOCAL


def configured():
    return _LOCAL is not None or bool(os.environ.get('CEREBELLUM_OBSERVATION_URL'))


class ObservationClientError(RuntimeError):
    def __init__(self,code,detail):
        self.code=code
        super().__init__(detail)


def _invoke(operation,address,payload=b'',*,timeout=3,after=None):
    if _LOCAL is not None:
        if operation=='prepare_media':
            return json.dumps(_LOCAL.prepare_media(address,json.loads(payload),timeout=timeout)).encode()
        if operation=='generations':
            return json.dumps(_LOCAL.source_generations(address)).encode()
        if operation in ('native_read', 'native_read_batch'):
            from .rap_v3_protocol import rap_pb2 as v3
            query = v3.ReadRequest.FromString(payload)
            return _LOCAL.native_read(address, query, timeout=timeout,
                                      exact=operation == 'native_read_batch').SerializeToString()
        if operation=='raw_description': return _LOCAL.raw_description(address,timeout)
        if operation=='describe':
            return _LOCAL.describe(address,timeout).SerializeToString()
        if operation=='status':
            return _LOCAL.status(address,pb.StatusRequest.FromString(payload),timeout).SerializeToString()
        if operation=='rgb': return pack_rgb(_LOCAL.rgb(address,timeout=timeout,state_targets=pb.ReadRequest.FromString(payload).targets))
        return _LOCAL.snapshot(address,pb.ReadRequest.FromString(payload),
                               timeout=timeout,after=after).SerializeToString()
    url=os.environ.get('CEREBELLUM_OBSERVATION_URL','')
    if not url: raise RuntimeError('platform observation endpoint is not configured')
    body=json.dumps({'operation':operation,'address':address,'timeout':timeout,
                     'payload':base64.b64encode(payload).decode('ascii'),'after':after}).encode()
    request=Request(url,data=body,headers={'Content-Type':'application/json',
        'Authorization':'Bearer '+os.environ.get('CEREBELLUM_OBSERVATION_TOKEN','')})
    # Internal loopback traffic must not inherit workstation HTTP proxies.
    try:
        with _http_opener().open(request,timeout=timeout+1) as response:
            data=response.read(32*1024*1024+1)
            if len(data)>32*1024*1024: raise RuntimeError("observation response exceeds capacity")
            return data
    except HTTPError as exc:
        try: error=json.loads(exc.read(65536))
        except (ValueError,OSError): raise exc
        raise ObservationClientError(error.get('code','observation_failed'),
                                     error.get('error','observation failed')) from exc



def source_generations(address):
    return json.loads(_invoke('generations', address, timeout=.2))


def prepare_media(address, dimensions, *, timeout=10):
    return json.loads(_invoke('prepare_media', address, json.dumps(dimensions).encode(), timeout=timeout))


class Reader:
    def __init__(self,address,upstream):
        self.address,self.upstream=address,upstream
        self.managed=configured()

    def __getattr__(self,name):
        return getattr(self.upstream,name)

    def _managed(self):
        self.managed=self.managed or configured()
        return self.managed

    def Describe(self,request,timeout=3,**kwargs):
        if not self._managed(): return self.upstream.Describe(request,timeout=timeout,**kwargs)
        return pb.Description.FromString(_invoke('describe',self.address,timeout=timeout))

    def RawDescription(self):
        if not self._managed(): return self.upstream.RawDescription()
        from .rap_v3_protocol import rap_pb2 as v3
        data=_invoke('raw_description',self.address,timeout=3)
        return v3.Description.FromString(data) if data else None

    def GetStatus(self,request,timeout=None,**kwargs):
        if not self._managed(): return self.upstream.GetStatus(request,timeout=timeout,**kwargs)
        return _Status(self.address,request,timeout)

    def display_runtime_status(self, *, timeout, max_age_s):
        if _LOCAL is None:
            return None
        return _LOCAL.status(self.address, pb.StatusRequest(), timeout=timeout,
                             display_max_age_s=max_age_s).runtime

    def Read(self,request,timeout=None,**kwargs):
        if not self._managed(): return self.upstream.Read(request,timeout=timeout,**kwargs)
        return _Read(self.address,request,timeout)


class _Status:
    """Independent status cursor; WATCH coalesces changes just like RAP WATCH."""
    def __init__(self,address,request,timeout):
        if request.mode not in (pb.STATUS_ONCE,pb.WATCH): raise ValueError('invalid status mode')
        self.address=address
        self.request=pb.StatusRequest.FromString(request.SerializeToString())
        self.deadline=time.monotonic()+timeout if timeout is not None else None
        self.cancelled=threading.Event()
        self.previous=None
        self.done=False

    def __iter__(self): return self

    def __next__(self):
        while not self.done and not self.cancelled.is_set():
            if self.previous is not None and self.cancelled.wait(.1): break
            remaining=self.deadline-time.monotonic() if self.deadline is not None else 3
            if remaining<=0: raise TimeoutError('platform status deadline exceeded')
            data=_invoke('status',self.address,self.request.SerializeToString(),timeout=min(3,remaining))
            if self.cancelled.is_set(): break
            result=pb.StatusResponse.FromString(data)
            self.done=self.request.mode==pb.STATUS_ONCE or (
                result.WhichOneof('result')=='action' and result.action.status in ('succeeded','failed','cancelled'))
            if data!=self.previous:
                self.previous=data
                return result
        raise StopIteration

    def cancel(self):
        self.cancelled.set()
        return True


class _Read:
    def __init__(self,address,request,timeout):
        self.address=address
        self.request=pb.ReadRequest.FromString(request.SerializeToString())
        self.deadline=time.monotonic()+timeout if timeout is not None else None
        self.cancelled=threading.Event()
        self.after=None
        self.done=False
        self.sequence=0
        self.next_at=0.

    def __iter__(self): return self

    def __next__(self):
        if self.done or self.cancelled.is_set(): raise StopIteration
        wait=self.next_at-time.monotonic()
        if wait>0 and self.cancelled.wait(wait): raise StopIteration
        end=min(self.deadline,time.monotonic()+10) if self.deadline else time.monotonic()+10
        while True:
            if self.cancelled.is_set(): raise StopIteration
            remaining = max(0, end-time.monotonic())
            # ONCE can perform a fresh camera-group render. A 500ms polling
            # slice must not become that native RPC's hard deadline when the
            # caller granted several seconds. Continuous cached subscriptions
            # keep their short cancellable polling windows.
            timeout = remaining if self.request.mode == pb.ONCE else min(.5, remaining)
            if timeout<=0: raise TimeoutError('platform observation deadline exceeded')
            try:
                frame=pb.DataFrame.FromString(_invoke('read',self.address,self.request.SerializeToString(),
                                                     timeout=timeout,after=self.after))
                break
            except Exception as exc:
                if getattr(exc,'code',None) not in ('missing_source','stale_or_no_new_sample'):
                    raise
        if self.cancelled.is_set(): raise StopIteration
        self.sequence+=1
        frame.sequence=self.sequence
        self.done=self.request.mode!=pb.CONTINUOUS
        self.after=[sample.frame_id for sample in frame.samples]
        self.next_at=time.monotonic()+1/max(1.,self.request.rate_hz or 5.)
        return frame

    def cancel(self):
        self.cancelled.set()
        return True

    def is_active(self):
        return not self.done and not self.cancelled.is_set()


def pack_rgb(observation):
    """Length-prefixed JSON metadata plus contiguous RGB bytes, never pickle."""
    import struct
    header={k:v for k,v in observation.items() if k!='rgb_arrays'}
    header['arrays']=[]
    chunks=[];total=0
    for name,array in observation['rgb_arrays'].items():
        if str(array.dtype)!='uint8' or array.ndim!=3 or array.shape[2]!=3:
            raise ValueError('RGB must be uint8 HWC')
        total+=array.nbytes
        if total>31*1024*1024: raise ValueError('RGB response exceeds capacity')
        header['arrays'].append({'name':name,'shape':list(array.shape),'size':array.nbytes})
        chunks.append(array.tobytes())
    encoded=json.dumps(header).encode()
    if len(encoded)>65536: raise ValueError('RGB metadata exceeds capacity')
    return struct.pack('!I',len(encoded))+encoded+b''.join(chunks)


def unpack_rgb(data):
    import struct
    import numpy as np
    if len(data)<4: raise ValueError('truncated RGB response')
    length=struct.unpack('!I',data[:4])[0]
    if length>65536 or 4+length>len(data): raise ValueError('invalid RGB header')
    result=json.loads(data[4:4+length]);offset=4+length;views={}
    for spec in result.pop('arrays'):
        shape=spec['shape'];size=spec['size']
        if (len(shape)!=3 or shape[2]!=3 or any(type(n)!=int or n<=0 for n in shape)
                or size!=shape[0]*shape[1]*3 or offset+size>len(data)):
            raise ValueError('invalid RGB dimensions')
        views[spec['name']]=np.frombuffer(data,dtype=np.uint8,count=size,offset=offset).reshape(shape)
        offset+=size
    if offset!=len(data): raise ValueError('unexpected RGB trailing bytes')
    result['rgb_arrays']=views
    return result


def read_rgb(address,*,timeout=3,state_targets=()):
    timeout=min(float(timeout),10.)
    if _LOCAL is not None: return _LOCAL.rgb(address,timeout=timeout,state_targets=state_targets)
    return unpack_rgb(_invoke('rgb',address,pb.ReadRequest(targets=state_targets).SerializeToString(),timeout=timeout))


def native_read(address, request, *, timeout=3, exact=False):
    """Read native capabilities through the resident owner; exact preserves one RAP batch."""
    from .rap_v3_protocol import rap_pb2 as v3
    operation = 'native_read_batch' if exact else 'native_read'
    return v3.DataFrame.FromString(_invoke(operation, address,
        request.SerializeToString(), timeout=min(float(timeout), 10.)))


def read_model_snapshot(address,*,timeout=3,state_targets=(),view_sizes=None,quality=90,image_width=None):
    started=time.monotonic()
    timeout = min(float(timeout), 10.)
    service = _LOCAL
    if service is not None:
        result = service.model_snapshot(address, timeout=timeout, state_targets=state_targets,
                                        view_sizes=view_sizes, quality=quality,
                                        **({'image_width': image_width} if image_width is not None else {}))
    else:
        payload=json.dumps({'request':base64.b64encode(pb.ReadRequest(targets=state_targets).SerializeToString()).decode(),
            'view_sizes':view_sizes or {},'quality':quality,
            **({'image_width': image_width} if image_width is not None else {})}).encode()
        result=json.loads(_invoke('model_snapshot',address,payload,timeout=timeout))
    result.setdefault('capture_timing',{})['consumer_total_ms']=(time.monotonic()-started)*1000
    return result
