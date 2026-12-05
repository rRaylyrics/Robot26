"""Bounded authenticated loopback access for platform-owned worker processes."""
from __future__ import annotations
import base64
import hmac
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
import math
import os
import secrets
import threading

from cerebellum_robot.rap_protocol import rap_pb2 as pb
from cerebellum_robot import platform_observations


class _BoundedHTTPServer(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self,*args,**kwargs):
        self.slots=threading.BoundedSemaphore(32)
        super().__init__(*args,**kwargs)
    def process_request(self,request,address):
        if not self.slots.acquire(blocking=False):
            try: request.sendall(b'HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
            finally: self.shutdown_request(request)
            return
        try: super().process_request(request,address)
        except BaseException:
            self.slots.release()
            raise
    def process_request_thread(self,request,address):
        try: super().process_request_thread(request,address)
        finally: self.slots.release()


class Server:
    def __init__(self,service):
        self.service=service
        self.token=secrets.token_urlsafe(32)
        owner=self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_POST(self):
                if self.path!='/observations': return self.reply(404,b'not found')
                if not hmac.compare_digest(self.headers.get('Authorization',''),'Bearer '+owner.token):
                    return self.reply(403,b'unauthorized')
                try:
                    length=int(self.headers.get('Content-Length','0'))
                    if not 0<length<=65536: return self.reply(413,b'request too large')
                    self.connection.settimeout(5)
                    args=json.loads(self.rfile.read(length))
                    timeout=float(args.get('timeout',3))
                    if not math.isfinite(timeout) or not 0<timeout<=10: raise ValueError('invalid timeout')
                    address=args['address']
                    if args['operation']=='prepare_media':
                        dimensions=json.loads(base64.b64decode(args['payload'],validate=True))
                        result=json.dumps(owner.service.prepare_media(address,dimensions,timeout=timeout)).encode()
                    elif args['operation'] in ('native_read', 'native_read_batch'):
                        from cerebellum_robot.rap_v3_protocol import rap_pb2 as v3
                        request=v3.ReadRequest.FromString(base64.b64decode(args['payload'],validate=True))
                        result=owner.service.native_read(address, request, timeout=timeout,
                            exact=args['operation'] == 'native_read_batch')
                    elif args['operation']=='raw_description':
                        result=owner.service.raw_description(address,timeout)
                    elif args['operation']=='describe':
                        result=owner.service.describe(address,timeout)
                    elif args['operation']=='generations':
                        result=json.dumps(owner.service.source_generations(address)).encode()
                    elif args['operation']=='status':
                        request=pb.StatusRequest.FromString(base64.b64decode(args['payload'],validate=True))
                        result=owner.service.status(address,request,timeout)
                    elif args['operation']=='model_snapshot':
                        policy=json.loads(base64.b64decode(args['payload'],validate=True))
                        request=pb.ReadRequest.FromString(base64.b64decode(policy['request'],validate=True))
                        result=json.dumps(owner.service.model_snapshot(address,timeout=timeout,state_targets=request.targets,
                            view_sizes=policy.get('view_sizes'),quality=policy.get('quality',90),
                            **({'image_width': policy['image_width']} if 'image_width' in policy else {}))).encode()
                    elif args['operation']=='rgb':
                        request=pb.ReadRequest.FromString(base64.b64decode(args['payload'],validate=True))
                        result=platform_observations.pack_rgb(owner.service.rgb(address,timeout=timeout,state_targets=request.targets))
                    elif args['operation']=='read':
                        request=pb.ReadRequest.FromString(base64.b64decode(args['payload'],validate=True))
                        result=owner.service.snapshot(address,request,timeout=timeout,after=args.get('after'))
                    else: raise ValueError('unsupported operation')
                    self.reply(200,result if isinstance(result,bytes) else result.SerializeToString())
                except Exception as exc:
                    code=getattr(exc,'code','observation_failed')
                    if callable(code): code=code()
                    code=getattr(code,'name',code)
                    self.reply(503,json.dumps({'error':str(exc),'code':str(code).lower()}).encode())
            def reply(self,status,data):
                if len(data)>32*1024*1024:
                    status,data=413,b'observation response exceeds capacity'
                self.send_response(status)
                self.send_header('Content-Type','application/octet-stream')
                self.send_header('Content-Length',str(len(data)))
                self.end_headers()
                try: self.wfile.write(data)
                except OSError: pass
        self.http=_BoundedHTTPServer(('127.0.0.1',0),Handler)
        self.http.daemon_threads=True
        self.thread=threading.Thread(target=self.http.serve_forever,daemon=True,name='observation-ipc')
        self.url=f'http://127.0.0.1:{self.http.server_port}/observations'

    def start(self):
        platform_observations.install_local(self.service)
        os.environ['CEREBELLUM_OBSERVATION_URL']=self.url
        os.environ['CEREBELLUM_OBSERVATION_TOKEN']=self.token
        self.thread.start()
        return self

    def close(self):
        # Workers retain their inherited endpoint and fail closed after shutdown.
        if os.environ.get('CEREBELLUM_OBSERVATION_URL')==self.url:
            os.environ.pop('CEREBELLUM_OBSERVATION_URL',None)
            os.environ.pop('CEREBELLUM_OBSERVATION_TOKEN',None)
        platform_observations.install_local(None)
        self.http.shutdown();self.http.server_close()
        self.service.close()
        self.thread.join(2)
