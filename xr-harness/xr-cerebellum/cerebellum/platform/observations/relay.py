"""Browser WebRTC delivery from platform-owned frames, never device I/O.

The HTTP adapter owns this object on one asyncio loop. Every viewer has its own
RTP clock and encoder; decoded source frames remain shared with models/recorders.
"""
from __future__ import annotations

import asyncio
from fractions import Fraction
import logging
import time
import uuid

import av
from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription, VideoStreamTrack
from aiortc.mediastreams import MediaStreamError

from cpu_accounting import cpu_scope
from data_sources.settings_store import camera_preview_fps
from .store import ObservationError

logger = logging.getLogger(__name__)


class SharedTrack(VideoStreamTrack):
    # A platform.receipt timestamp is wall-clock receipt time, so its age can be
    # compared with the local clock. Device/source clocks (including a source's
    # monotonic clock) have an unrelated epoch; their freshness is enforced by
    # Store.snapshot on received_mono instead.
    RECEIPT_CLOCK='platform.receipt'
    MAX_RECEIPT_AGE_NS=500_000_000

    def __init__(self,service,key,*,stale_timeout=5,startup_timeout=None,
                 preview_fps=None, max_dimension=None):
        super().__init__()
        self.service,self.key=service,key
        self.cursor=None
        # Capture the generation negotiated by Relay.offer. A replacement that
        # races the first recv must renegotiate, not silently reuse this track.
        with service.store.condition:
            source=getattr(service.store,'sources',{}).get(key)
        self.epoch=source.epoch if source is not None else None
        self.last_source_stamp=None
        self.started=time.monotonic()
        self.last_frame=self.started
        self.last_pts=-1
        self.stale_timeout=stale_timeout
        self.preview_fps=preview_fps
        self.last_frame_request=None
        self.max_dimension=max_dimension
        # No decoded frame yet is an upstream startup, not a previously live
        # camera going stale. Relay supplies its bounded connection budget;
        # direct callers retain the original timeout unless explicitly set.
        self.startup_timeout=stale_timeout if startup_timeout is None else startup_timeout

    def _wait_expired(self):
        budget=self.startup_timeout if self.last_pts<0 else self.stale_timeout
        return time.monotonic()-self.last_frame>budget

    @classmethod
    def _receipt_sample(cls,sample):
        # No clock identity cannot be trusted as a source-clock epoch; legacy
        # samples without one keep the wall-clock receipt check.
        return (sample.clock_id==cls.RECEIPT_CLOCK
                or sample.timestamp_source=='receive_wallclock'
                or not sample.clock_id)

    def _validate_timestamp(self,sample):
        if sample.timestamp_ns<=0:
            raise ObservationError('timestamp_unknown')
        if self.epoch is None:
            self.epoch=sample.epoch
        elif sample.epoch!=self.epoch:
            # Never bridge a viewer across a replaced upstream generation. The
            # browser renegotiates instead; this object opens no second source.
            raise ObservationError('source_generation_changed')
        if self._receipt_sample(sample):
            if time.time_ns()-sample.timestamp_ns>self.MAX_RECEIPT_AGE_NS:
                raise ObservationError('stale_preview_receipt')
            return
        # Source clocks are own-epoch values. Validate progression in that clock
        # rather than comparing them with wall time, and fail closed on replay.
        if (self.last_source_stamp is not None
                and sample.timestamp_ns<=self.last_source_stamp):
            raise ObservationError('stale_source_timestamp')
        self.last_source_stamp=sample.timestamp_ns

    def _next(self):
        self.service.touch(self.key.connection,[self.key])
        sample=self.service.store.snapshot([self.key],max_age_s=.5,timeout_s=.25,
            after={self.key:self.cursor} if self.cursor else None)[0]
        try:
            self._validate_timestamp(sample)
        except ObservationError:
            self.cursor=sample.identity
            raise
        return sample

    @staticmethod
    def _fatal(code):
        return code in ('closed','stale_source_timestamp','stale_preview_receipt','timestamp_unknown',
                        'source_generation_changed','source_replaced')

    def _end(self, reason):
        logger.info('shared preview ended target=%s.%s reason=%s',
                    self.key.instance, self.key.capability, reason)
        self.stop()

    @cpu_scope("preview_convert")
    def _encoder_frame(self, sample):
        rgb = self.service.sample_rgb(sample)
        # Own both pixels and RTP timestamps. Supply the encoder's YUV format
        # with a bounded converter instead of letting each short-lived RGB
        # frame create an automatic FFmpeg swscale thread pool at encode time.
        frame = av.VideoFrame.from_ndarray(rgb, format='rgb24')
        width,height=frame.width,frame.height
        if self.max_dimension and max(width,height)>self.max_dimension:
            scale=self.max_dimension/max(width,height)
            width=max(2,int(width*scale)//2*2)
            height=max(2,int(height*scale)//2*2)
        return frame.reformat(width=width,height=height,format='yuv420p',threads=1)

    async def recv(self):
        if self.preview_fps is not None:
            if self.last_frame_request is not None:
                delay=self.last_frame_request+1/self.preview_fps()-time.monotonic()
                if delay>0:
                    await asyncio.sleep(delay)
            self.last_frame_request=time.monotonic()
        while self.readyState=='live':
            try:
                sample=await asyncio.to_thread(self._next)
            except ObservationError as exc:
                with self.service.store.condition:
                    removed=self.key not in self.service.store.sources
                transient_receipt = exc.code == 'stale_preview_receipt' and self.last_pts >= 0
                if ((self._fatal(exc.code) and not transient_receipt) or removed
                        or self._wait_expired()):
                    self._end(exc.code)
                    raise MediaStreamError from exc
                continue
            self.cursor=sample.identity
            try:
                frame=await asyncio.to_thread(self._encoder_frame,sample)
            except ObservationError as exc:
                if self._fatal(exc.code) or self._wait_expired():
                    self._end(exc.code)
                    raise MediaStreamError from exc
                continue
            except Exception as exc:
                self._end(type(exc).__name__)
                raise MediaStreamError from exc
            # A conversion can finish after the upstream generation was replaced.
            # Do not hand an old-generation frame to the encoder.
            state=self.service.store.sample_state(sample)
            if state=='replaced':
                self._end('source_replaced')
                raise MediaStreamError('source_replaced')
            if (time.monotonic()-sample.received_mono>.5
                    or (self._receipt_sample(sample)
                        and time.time_ns()-sample.timestamp_ns>self.MAX_RECEIPT_AGE_NS)):
                # The immutable conversion remains valid after cache eviction
                # (Store.derive guarantees this), while a completed conversion
                # from a replaced epoch is forbidden above. Check actual age,
                # not cache retention: otherwise a busy cache can starve a live
                # viewer forever by evicting every just-converted fresh frame.
                if self._wait_expired():
                    self._end('conversion_freshness_timeout')
                    raise MediaStreamError('conversion_freshness_timeout')
                continue
            if self.readyState!='live': break
            # Encoder-owned frame: assigning RTP timestamps must not mutate the
            # source av.Frame retained by other viewers, VLA or the recorder.
            self.last_frame=time.monotonic()
            self.last_pts=max(self.last_pts+1,int((time.monotonic()-self.started)*90000))
            frame.pts=self.last_pts
            frame.time_base=Fraction(1,90000)
            return frame
        raise MediaStreamError


class Relay:
    def __init__(self,service,*,max_sessions=32,connect_timeout=15,session_timeout=3600):
        if (not isinstance(max_sessions,int) or max_sessions<1
                or connect_timeout<=0 or session_timeout<=0):
            raise ValueError("invalid media session limits")
        self.service=service
        self.max_sessions=max_sessions
        self.connect_timeout,self.session_timeout=connect_timeout,session_timeout
        self.sessions={}
        self.closed=False

    async def offer(self,address,target,sdp):
        if self.closed: raise ObservationError('closed')
        if len(self.sessions)>=self.max_sessions: raise ObservationError('media_capacity')
        if not isinstance(sdp,str) or len(sdp.encode())>65536:
            raise ValueError('invalid SDP size')
        # Reserve capacity before any await, including capability discovery.
        token=uuid.uuid4().hex
        pc=RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self.sessions[token]=(pc,None,None)
        try:
            key=await asyncio.to_thread(self.service.ensure,address,target)
            if self.closed or token not in self.sessions: raise ObservationError('closed')
            await pc.setRemoteDescription(RTCSessionDescription(sdp,'offer'))
            videos=[t for t in pc.getTransceivers() if t.kind=='video']
            if len(videos)!=1 or any(t.kind!='video' for t in pc.getTransceivers()):
                raise ValueError('one video track required')
            if self.closed or token not in self.sessions: raise ObservationError('closed')
            track=SharedTrack(self.service,key,startup_timeout=min(15,self.connect_timeout),
                              preview_fps=camera_preview_fps,max_dimension=960)
            pc.addTrack(track)
            @track.on('ended')
            def track_ended():
                if token in self.sessions: asyncio.create_task(self.delete(token))
            @pc.on('connectionstatechange')
            async def state_changed():
                if pc.connectionState in ('failed','closed','disconnected'):
                    await self.delete(token)
            async def expire():
                await asyncio.sleep(self.connect_timeout)
                if pc.connectionState!='connected':
                    await self.delete(token)
                    return
                await asyncio.sleep(self.session_timeout)
                await self.delete(token)
            timer=asyncio.create_task(expire())
            self.sessions[token]=(pc,track,timer)
            await asyncio.wait_for(pc.setLocalDescription(await pc.createAnswer()),10)
            if token not in self.sessions: raise ObservationError("media_session_expired")
            return token,pc.localDescription.sdp
        except BaseException:
            await self.delete(token)
            raise

    async def delete(self,token):
        session=self.sessions.pop(token,None)
        if session is None: return False
        pc,track,timer=session
        if timer is not None and timer is not asyncio.current_task(): timer.cancel()
        if track is not None: track.stop()
        await pc.close()
        return True

    async def close(self):
        self.closed=True
        await asyncio.gather(*(self.delete(token) for token in list(self.sessions)))
