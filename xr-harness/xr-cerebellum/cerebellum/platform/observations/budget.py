"""Nonblocking accounting for references retained by media consumer queues.

Payloads shared by multiple queues are charged to each queue conservatively.
This budget is separate from the source store and codec working memory.
"""
from collections import deque
import math
import threading
import time


class QueueBudget:
    def __init__(self, *, total_bytes=128*1024*1024, device_bytes=64*1024*1024):
        if any(not isinstance(n,int) or isinstance(n,bool) or n<1
               for n in (total_bytes,device_bytes)):
            raise ValueError('invalid queue budget')
        self.total_bytes,self.device_bytes=total_bytes,device_bytes
        self.used=0
        self.devices={}
        self.lock=threading.Lock()

    def reserve(self,address,size):
        if not isinstance(size,int) or size<0:raise ValueError('invalid allocation')
        with self.lock:
            current=self.devices.get(address,0)
            if self.used+size>self.total_bytes or current+size>self.device_bytes:
                return False
            self.used+=size
            if size:self.devices[address]=current+size
            return True

    def release(self,address,size):
        if not isinstance(size,int) or size<0:raise ValueError('invalid allocation')
        with self.lock:
            current=self.devices.get(address,0)
            if size>current:raise RuntimeError('queue budget release exceeds allocation')
            self.used-=size
            if current==size:self.devices.pop(address,None)
            else:self.devices[address]=current-size

    def status(self):
        with self.lock:
            return {'used_bytes':self.used,'max_bytes':self.total_bytes,
                    'device_max_bytes':self.device_bytes,'devices':dict(self.devices)}


class ConversionBudget:
    """Bound simultaneous conversion jobs and their estimated pixel buffers.

    ``enter`` keeps its historical non-blocking contract by default.  Callers
    that can tolerate a short stall pass ``wait_s``: they join a bounded FIFO
    queue for their device and are admitted when the previous conversion exits.
    A waiter still fails with an explicit ``conversion_capacity`` after the
    deadline, when the bounded waiter pool is full, or when its source is
    retired/closed.  Waiting never allocates pixel memory or queues frames, so
    all existing slot/byte bounds remain in force.
    """
    def __init__(self, *, total_bytes=256*1024*1024, device_bytes=128*1024*1024,
                 slots=4, device_slots=2, max_waiters=32, max_device_waiters=16):
        if any(not isinstance(n,int) or isinstance(n,bool) or n<1
               for n in (slots,device_slots,max_waiters,max_device_waiters)):
            raise ValueError('invalid conversion concurrency')
        self.bytes=QueueBudget(total_bytes=total_bytes,device_bytes=device_bytes)
        self.slots,self.device_slots=slots,device_slots
        self.max_waiters,self.max_device_waiters=max_waiters,max_device_waiters
        self.active=0;self.devices={}
        self.waiters=0;self.device_waiters={}
        self.queues={}
        self.condition=threading.Condition(threading.RLock())

    @property
    def max_job_bytes(self):
        """Largest single conversion cost this budget can ever admit."""
        return min(self.bytes.total_bytes,self.bytes.device_bytes)

    @staticmethod
    def _cancelled(cancel):
        if cancel is None:return False
        if callable(cancel):return bool(cancel())
        is_set=getattr(cancel,'is_set',None)
        return bool(is_set()) if callable(is_set) else bool(cancel)

    def _try_enter(self,address,size):
        count=self.devices.get(address,0)
        if self.active>=self.slots or count>=self.device_slots:return False
        if not self.bytes.reserve(address,size):return False
        self.active+=1;self.devices[address]=count+1
        return True

    def enter(self,address,size,*,wait_s=0.0,cancel=None):
        if not isinstance(size,int) or isinstance(size,bool) or size<0:
            raise ValueError('invalid allocation')
        if not isinstance(wait_s,(int,float)) or isinstance(wait_s,bool) or \
                not math.isfinite(wait_s) or wait_s<0:
            raise ValueError('invalid conversion wait')
        with self.condition:
            queue=self.queues.get(address)
            if not queue and self._try_enter(address,size):
                return True
            if wait_s<=0 or self._cancelled(cancel):return False
            if (self.waiters>=self.max_waiters or
                    self.device_waiters.get(address,0)>=self.max_device_waiters):
                return False
            if queue is None:
                queue=deque();self.queues[address]=queue
            ticket=object()
            queue.append(ticket)
            self.waiters+=1
            self.device_waiters[address]=self.device_waiters.get(address,0)+1
            deadline=time.monotonic()+wait_s
            try:
                while True:
                    if self._cancelled(cancel):return False
                    # FIFO per device: a later request cannot jump the queue.
                    if queue[0] is ticket and self._try_enter(address,size):
                        return True
                    remaining=deadline-time.monotonic()
                    if remaining<=0:return False
                    self.condition.wait(min(remaining,.05))
            finally:
                try:queue.remove(ticket)
                except ValueError:pass
                if not queue:self.queues.pop(address,None)
                self.waiters-=1
                count=self.device_waiters.get(address,1)-1
                if count>0:self.device_waiters[address]=count
                else:self.device_waiters.pop(address,None)
                self.condition.notify_all()

    def leave(self,address,size):
        if not isinstance(size,int) or isinstance(size,bool) or size<0:
            raise ValueError('invalid allocation')
        with self.condition:
            self.bytes.release(address,size)
            self.active-=1
            count=self.devices[address]-1
            if count:self.devices[address]=count
            else:self.devices.pop(address,None)
            self.condition.notify_all()

    def status(self):
        with self.condition:
            return {**self.bytes.status(),'active':self.active,'slots':self.slots,
                    'device_active':dict(self.devices),'device_slots':self.device_slots,
                    'waiters':self.waiters,'device_waiters':dict(self.device_waiters),
                    'max_waiters':self.max_waiters,
                    'max_device_waiters':self.max_device_waiters}
