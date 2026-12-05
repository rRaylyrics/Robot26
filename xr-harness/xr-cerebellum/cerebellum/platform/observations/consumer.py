"""Independent bounded media subscriptions over the common observation store."""
from __future__ import annotations
import collections
import math
import threading
import time
from cerebellum_robot.rap_protocol import rap_pb2 as pb
from cerebellum_robot.rap_transport import camera_targets, project_unified, _needs_projection
from .store import ObservationError


def camera_sources(service,address, *, timeout=3):
    description=service.describe(address)
    mapping={}
    if _needs_projection(description):
        description,mapping,_=project_unified(description)
    result={}
    for slot,target in camera_targets(description).items():
        instance,capability=mapping.get((target.instance_id,target.capability),
                                       (target.instance_id,target.capability))
        result[slot.removeprefix('camera_')]=service.ensure(address,pb.TargetRef(
            instance_id=instance,capability=capability),timeout)
    return result


class Frames:
    """Recorder-compatible consumer. It never opens a device or media connection."""
    def __init__(self,service,address,name,*,maxlen=96,max_bytes=32*1024*1024,
                 min_received_mono=None, min_interval_s=0):
        if any(not isinstance(v,int) or isinstance(v,bool) or v<1 for v in (maxlen,max_bytes)):
            raise ValueError("invalid consumer bounds")
        if min_received_mono is not None and (
                isinstance(min_received_mono,bool)
                or not isinstance(min_received_mono,(int,float))
                or not math.isfinite(min_received_mono) or min_received_mono < 0):
            raise ValueError("invalid consumer start boundary")
        # Recording admission uses the local receipt clock. Source timestamps
        # remain untouched, including clocks unrelated to this host's wall time.
        # History viewers omit the boundary and retain their existing replay.
        self.min_received_mono=min_received_mono
        self.min_interval_s=min_interval_s
        self.last_queued={}
        self.skipped_before_start=0
        self.max_bytes=max_bytes
        self.pending_bytes=0
        self.service=service
        self.budget=service.consumer_budget
        self.address=address
        self.sources=camera_sources(service,address)
        self.whep_urls={name:'platform:'+key.instance for name,key in self.sources.items()}
        self.name=name
        self.frames=collections.deque(maxlen=maxlen)
        self.condition=threading.Condition()
        self.ready=set()
        self.received=self.dropped=0
        self.closed=False
        self.error=''
        self.cursors={}
        self.thread=threading.Thread(target=self._run,daemon=True,name='shared-media-consumer')
        self.thread.start()

    def _pop(self):
        # Caller holds the consumer condition; budget never calls back here.
        item=self.frames.popleft()
        size=item['_sample'].size
        self.pending_bytes-=size
        self.budget.release(self.address,size)
        return item

    def _clear(self):
        self.budget.release(self.address,self.pending_bytes)
        self.frames.clear();self.pending_bytes=0

    def _frame(self,sample):
        import av
        # AV frames contain mutable timestamps and native conversion state.
        # Consumers own their wrapper; pixels are derived once by the service.
        return av.VideoFrame.from_ndarray(self.service.sample_rgb(sample),format='rgb24')

    def _run(self):
        try:
            self._pump()
        except Exception as exc:
            self.error=str(exc)
        finally:
            with self.condition:
                self.closed=True
                self._clear()
                self.condition.notify_all()

    def _pump(self):
        store=self.service.store
        while not self.closed:
            self.service.touch(self.address,self.sources.values())
            pending=[]
            with store.condition:
                if store.closed: break
                for name,key in self.sources.items():
                    source=store.sources.get(key)
                    cursor=self.cursors.get(key)
                    if source is None or (cursor and cursor[0]!=source.epoch):
                        with self.condition:
                            retained=collections.deque((f for f in self.frames if f['camera']!=name),
                                                       maxlen=self.frames.maxlen)
                            size=sum(item['_sample'].size for item in retained)
                            self.budget.release(self.address,self.pending_bytes-size)
                            self.dropped+=len(self.frames)-len(retained)
                            self.frames=retained
                            self.pending_bytes=size
                            self.ready.discard(name)
                            self.condition.notify_all()
                        if source is None:
                            self.error='source_removed'
                            continue
                    if cursor and cursor[0]==source.epoch and source.samples:
                        self.dropped+=max(0,source.samples[0].sequence-cursor[1]-1)
                    for sample in source.samples:
                        if cursor is None or sample.epoch!=cursor[0] or sample.sequence>cursor[1]:
                            if (self.min_received_mono is not None
                                    and sample.received_mono < self.min_received_mono):
                                self.skipped_before_start+=1
                                continue
                            pending.append((name,sample))
                    if source.samples:
                        last=source.samples[-1]
                        self.cursors[key]=(last.epoch,last.sequence)
                if not pending:
                    store.condition.wait(.1)
                    continue
            for name,sample in sorted(pending,key=lambda pair:pair[1].received_mono):
                if self.closed: break
                if (self.min_interval_s and sample.received_mono
                        < self.last_queued.get(name,-math.inf)+self.min_interval_s):
                    continue
                # Queue source references, not a private decoded AV frame per
                # item. A slow consumer cannot multiply the decoded frame pool.
                payload={'camera':name,'frame_id':sample.identity,'_source':sample.source,
                    '_epoch':sample.epoch,'_sample':sample,
                    'timestamp_unix_ms':sample.timestamp_ns//1_000_000,
                    'timestamp_unix_ns':sample.timestamp_ns,
                    'timestamp_source':sample.timestamp_source,'clock_id':sample.clock_id}
                with self.condition:
                    if self.closed: break
                    if sample.size>self.max_bytes:
                        self.error='consumer_frame_exceeds_capacity';self.dropped+=1
                        continue
                    while self.frames and (len(self.frames)==self.frames.maxlen or
                                           self.pending_bytes+sample.size>self.max_bytes):
                        self._pop()
                        self.dropped+=1
                    while not self.budget.reserve(self.address,sample.size):
                        if not self.frames:
                            self.error='consumer_queue_budget_exhausted'
                            self.dropped+=1
                            self.condition.notify_all()
                            break
                        self._pop();self.dropped+=1
                    else:
                        self.frames.append(payload)
                        if self.min_interval_s:
                            self.last_queued[name]=sample.received_mono
                        self.pending_bytes+=sample.size
                        self.received+=1;self.ready.add(name)
                        self.condition.notify_all()
                    continue

    def take(self,timeout, *, materialize=True):
        deadline=time.monotonic()+timeout
        while True:
            with self.condition:
                if not self.frames and not self.closed:
                    self.condition.wait(max(0,deadline-time.monotonic()))
                item=self._pop() if self.frames else None
            if item is None: return None
            with self.service.store.condition:
                source=self.service.store.sources.get(item['_source'])
                valid=source is not None and source.epoch==item['_epoch']
            if valid:
                try:
                    frame=(self._frame(item['_sample']) if materialize else
                           self.service.decoded_frame(item['_sample']))
                    item.update(frame=frame,pts=getattr(frame,'pts',None),
                                width=frame.width,height=frame.height)
                    return item
                except Exception as exc:
                    self.error=str(exc)
            self.dropped+=1
            if time.monotonic()>=deadline: return None

    def wait_some(self,timeout):
        start=time.monotonic()
        with self.condition:
            while not self.ready and not self.closed:
                remaining=timeout-(time.monotonic()-start)
                if remaining<=0: break
                self.condition.wait(remaining)
        return (time.monotonic()-start)*1000

    def wait_ready(self,timeout):
        start=time.monotonic()
        with self.condition:
            while not set(self.sources)<=self.ready and not self.closed:
                remaining=timeout-(time.monotonic()-start)
                if remaining<=0: break
                self.condition.wait(remaining)
        return (time.monotonic()-start)*1000

    def discard_pending(self):
        with self.condition:
            count=len(self.frames);self._clear()
            return count

    def stats(self):
        with self.condition:
            return {'transport':'platform_shared','consumer':self.name,'received':self.received,
                    'skipped_before_start':self.skipped_before_start,
                    'pending':len(self.frames),'pending_bytes':self.pending_bytes,'max_bytes':self.max_bytes,'dropped':self.dropped,'error':self.error,
                    'cameras_ready':sorted(self.ready)}

    def stop(self):
        with self.condition:
            self.closed=True
            self._clear()
            self.condition.notify_all()
        with self.service.store.condition: self.service.store.condition.notify_all()
        self.thread.join(2)


class History:
    def __init__(self,service,address,ring):
        self.consumer=Frames(service,address,'history',min_interval_s=1/8)
        self.ring=ring
        self.stop_event=threading.Event()
        self.thread=threading.Thread(target=self._run,daemon=True,name='shared-media-history')
        self.thread.start()

    def _run(self):
        while not self.stop_event.is_set():
            item=self.consumer.take(.2)
            if item:
                try: self.ring.push_frame(item['camera'],item['frame'],t_ms=item['timestamp_unix_ms'])
                except Exception as exc: self.consumer.error=str(exc)

    def close(self):
        self.stop_event.set();self.consumer.stop();self.thread.join(2)
        close_encoders=getattr(self.ring,'stop_encoders',None)
        if close_encoders is not None:close_encoders()
