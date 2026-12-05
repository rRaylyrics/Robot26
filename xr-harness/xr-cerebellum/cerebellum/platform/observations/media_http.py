"""Synchronous HTTP adapter for the shared-frame WebRTC sender."""
import asyncio
import threading
import io
import time
import os
from urllib.parse import unquote,quote,urlsplit

from cpu_accounting import cpu_scope
from cerebellum_robot.rap_transport import camera_targets,project_unified,_needs_projection
from .store import ObservationError


class Endpoint:
    def __init__(self,service,address_for,selection=None):
        self.service,self.address_for=service,address_for
        self.selection=selection
        self.preview_slots=threading.BoundedSemaphore(32)
        self.public_origin=os.environ.get("CEREBELLUM_MEDIA_PUBLIC_ORIGIN", "").rstrip("/")
        if self.public_origin:
            parsed=urlsplit(self.public_origin)
            if (parsed.scheme not in ("http","https") or not parsed.hostname
                    or parsed.hostname in ("localhost","127.0.0.1","::1")
                    or parsed.username or parsed.path or parsed.query or parsed.fragment):
                raise ValueError("media public origin must be an HTTP(S) non-loopback origin")
        self.ready=threading.Event()
        self.loop=None
        self.relay=None
        self.startup_error=None
        self.thread=threading.Thread(target=self._run,daemon=True,name='platform-media-relay')

    @cpu_scope("media_transport")
    def _run(self):
        self.loop=asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            from .media_cpu import RelayExecutor, start_loop_accounting

            self.loop.set_default_executor(RelayExecutor())
            start_loop_accounting(self.loop)
            self.relay=self._relay_factory(self.service)
        except Exception as exc:
            self.startup_error=exc
            self.loop.close()
            self.ready.set()
            return
        self.ready.set()
        try: self.loop.run_forever()
        finally:
            self.loop.run_until_complete(self.relay.close())
            pending=asyncio.all_tasks(self.loop)
            for task in pending: task.cancel()
            self.loop.run_until_complete(asyncio.gather(*pending,return_exceptions=True))
            self.loop.run_until_complete(self.loop.shutdown_asyncgens())
            self.loop.close()

    def start(self):
        # Native-library import can be slow on a clean installation. Load it
        # before measuring thread readiness, and surface dependency errors to
        # the caller rather than reporting an unrelated thread timeout.
        from .relay import Relay
        self._relay_factory=Relay
        self.thread.start()
        if not self.ready.wait(5): raise RuntimeError('media relay startup timeout')
        if self.startup_error is not None:
            self.thread.join(1)
            raise RuntimeError('media relay initialization failed') from self.startup_error
        return self

    def call(self,method,*args):
        if self.loop is None or not self.thread.is_alive(): raise ObservationError('closed')
        future=asyncio.run_coroutine_threadsafe(getattr(self.relay,method)(*args),self.loop)
        try: return future.result(15)
        except BaseException:
            future.cancel()
            raise

    def target(self,device,camera):
        address=self.address_for(device)
        if not address: raise ObservationError('unregistered_device')
        description=self.service.describe(address)
        mapping={}
        if _needs_projection(description): description,mapping,_=project_unified(description)
        target=camera_targets(description).get(camera)
        if target is None: raise ObservationError('capability_unavailable')
        from cerebellum_robot.rap_protocol import rap_pb2 as pb
        instance,capability=mapping.get((target.instance_id,target.capability),
                                       (target.instance_id,target.capability))
        return address,pb.TargetRef(instance_id=instance,capability=capability)

    def offer(self,device,camera,sdp):
        address,target=self.target(device,camera)
        return self.call('offer',address,target,sdp)

    def urls(self,device,camera):
        # The unchanged browser has several event streams on this HTTP/1 origin.
        # Three additional long-lived MJPEG requests can exhaust its connection
        # pool, so MJPEG stays opt-in. WHEP itself is the platform relay: its
        # default same-origin relative path makes the browser use the platform
        # host instead of inferring one from a request or from adapter URLs.
        # Keep the explicit MJPEG route available to individual consumers.
        path='/media/whep/'+quote(str(device),safe='')+'/'+quote(str(camera),safe='')
        return {'mjpeg_url':'',
                'whep_url':(self.public_origin+path) if self.public_origin else path}

    def close(self):
        if self.thread.is_alive():
            self.call('close')
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(5)


def dispatch(handler,path,endpoint):
    """Return True only for this adapter's routes; body is SDP, never JSON."""
    prefix='/media/whep/'
    sessions='/media/sessions/'
    if not path.startswith((prefix,sessions)): return False
    if endpoint is None:
        handler.close_connection=True
        handler._send(503,{'error':'media_unavailable'})
        return True
    try:
        if handler.command=='DELETE' and path.startswith(sessions):
            token=path[len(sessions):]
            if len(token)!=32 or any(c not in '0123456789abcdef' for c in token):
                handler._send(404,{'error':'unknown_media_session'})
            else:
                endpoint.call('delete',token)
                handler._send_bytes(b'', 'application/octet-stream',code=204)
        elif handler.command=='POST' and path.startswith(prefix):
            parts=path[len(prefix):].split('/')
            if len(parts)!=2 or not all(parts): raise ValueError('invalid media target')
            if handler.headers.get('Content-Type','').split(';')[0].strip()!='application/sdp':
                handler.close_connection=True
                handler._send(415,{'error':'expected application/sdp'})
                return True
            length=int(handler.headers.get('Content-Length','0'))
            if not 0<length<=65536:
                handler.close_connection=True
                handler._send(413,{'error':'invalid SDP size'})
                return True
            previous_timeout=handler.connection.gettimeout()
            try:
                handler.connection.settimeout(5)
                raw=handler.rfile.read(length)
            finally: handler.connection.settimeout(previous_timeout)
            if len(raw)!=length: raise ValueError('truncated SDP')
            sdp=raw.decode('utf-8')
            token,answer=endpoint.offer(*(unquote(p) for p in parts),sdp)
            handler._send_bytes(answer.encode(),'application/sdp',code=201,headers={
                'Location':'/media/sessions/'+token,'Access-Control-Expose-Headers':'Location'})
        else: handler._send(405,{'error':'method_not_allowed'})
    except ObservationError as exc:
        code=404 if exc.code in ('unregistered_device','capability_unavailable') else 503
        handler._send(code,{'error':exc.code})
    except (ValueError,UnicodeError):
        handler.close_connection=True
        handler._send(400,{'error':'invalid_media_request'})
    except Exception:
        handler.close_connection=True
        handler._send(503,{'error':'media_negotiation_failed'})
    return True


def serve_mjpeg(handler,endpoint,camera):
    if not endpoint.preview_slots.acquire(blocking=False):
        handler._send(503,{"error":"media_capacity"})
        return
    try: _serve_mjpeg(handler,endpoint,camera)
    finally: endpoint.preview_slots.release()


def _serve_mjpeg(handler,endpoint,camera):
    """Existing browser multipart contract, sourced from the shared frame pool."""
    handler.close_connection=True
    try:
        selection=endpoint.selection()
        device=selection[0]
        address,target=endpoint.target(device,camera)
        key=endpoint.service.ensure(address,target)
        sample=endpoint.service.store.snapshot([key],timeout_s=3,max_age_s=.5)[0]
    except (ObservationError,ValueError):
        handler._send(503,{'error':'media_source_unavailable'})
        return
    handler._response_started=True
    handler.send_response(200)
    handler.send_header('Content-Type','multipart/x-mixed-replace; boundary=frame')
    handler.send_header('Cache-Control','no-store')
    handler.send_header('X-Accel-Buffering','no')
    handler.send_header('Connection','close')
    handler.end_headers()
    handler.connection.settimeout(5)
    try:
        while endpoint.selection()==selection:
            began=time.monotonic()
            if sample.timestamp_ns<=0 or time.time_ns()-sample.timestamp_ns>500_000_000:
                raise ObservationError("stale_source_timestamp")
            endpoint.service.touch(address,[key])
            body=endpoint.service.sample_jpeg(sample)
            if len(body)>8*1024*1024: raise ObservationError('preview_frame_too_large')
            if endpoint.selection()!=selection: break
            handler.wfile.write(b'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: '+
                                str(len(body)).encode()+b'\r\n\r\n'+body+b'\r\n')
            handler.wfile.flush()
            time.sleep(max(0,.1-(time.monotonic()-began)))
            sample=endpoint.service.store.snapshot([key],timeout_s=2,max_age_s=.5,
                                                   after={key:sample.identity})[0]
    except (OSError,ObservationError):
        pass
