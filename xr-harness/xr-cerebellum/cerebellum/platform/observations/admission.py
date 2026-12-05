"""RAP v3 enforces subscription capacity at the provider; v2 reserves two of eight slots for polling."""
from collections import deque
from contextlib import contextmanager
import threading

from .store import ObservationError


class Admission:
    def __init__(self,streams=None,polls=2):
        if (streams is not None and streams<0) or polls<1: raise ValueError('invalid read admission bounds')
        self.streams,self.polls=streams,polls
        self.condition=threading.Condition()
        self.active_streams=0
        self.active_polls=0
        self.queue=deque()

    def use_legacy_read_limit(self):
        with self.condition:
            if self.streams is None:
                self.streams = 6

    def status(self):
        with self.condition:
            return {"streams": self.active_streams, "stream_limit": self.streams,
                    "polls": self.active_polls, "poll_limit": self.polls,
                    "waiting": len(self.queue)}

    def acquire_stream(self):
        with self.condition:
            if self.streams is not None and self.active_streams>=self.streams: return False
            self.active_streams+=1
            return True

    def release_stream(self):
        with self.condition:
            self.active_streams-=1
            self.condition.notify_all()

    @contextmanager
    def poll(self,stop):
        ticket=object()
        admitted=False
        with self.condition:
            self.queue.append(ticket)
            try:
                while True:
                    if stop.is_set(): raise ObservationError('source_stopped')
                    if self.queue[0] is ticket and self.active_polls<self.polls:
                        self.queue.popleft()
                        self.active_polls+=1
                        admitted=True
                        self.condition.notify_all()
                        break
                    self.condition.wait(.1)
            finally:
                if not admitted:
                    self.queue.remove(ticket)
                    self.condition.notify_all()
        try: yield
        finally:
            with self.condition:
                self.active_polls-=1
                self.condition.notify_all()
