"""HTTP workbench forwarding explicit requests to the current RAP protocol."""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse
from urllib.error import URLError
from urllib.request import urlopen

import grpc
from google.protobuf.json_format import MessageToDict, ParseDict, ParseError

from ..model import GRPC_OPTIONS
from ..protocol import rap_pb2 as pb, rap_pb2_grpc as rpc
from .catalog import METHODS
from ..nodes import NodeAPI, NodeIndex

HERE = Path(__file__).resolve().parent
# Loopback ports probed by "本机 RAP"; RAP_LOCAL_PORTS appends custom ports.
LOCAL_PORTS = (50055, 50056, 50057, 50058, 50054, 50059)


def plain(message):
    return MessageToDict(message, preserving_proto_field_name=True, always_print_fields_with_no_presence=True)


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False).encode()


def validate_address(value):
    if not isinstance(value, str) or not re.fullmatch(r'(?:[a-zA-Z0-9_.-]+|\[[0-9a-fA-F:]+\]):[0-9]{1,5}', value):
        raise ValueError('请输入 host:port，而非 HTTP URL')
    if not 1 <= int(value.rsplit(':', 1)[1]) <= 65535:
        raise ValueError('端口超出范围')
    return value


def local_addresses(explicit=None):
    """Loopback addresses to probe for a local RAP service, most specific first."""
    ports = []
    for item in os.environ.get('RAP_LOCAL_PORTS', '').split(','):
        item = item.strip()
        if item.isdigit():
            ports.append(int(item))
    ports.extend(LOCAL_PORTS)
    seen, addresses = set(), []
    for address in ([explicit] if explicit else []) + [f'127.0.0.1:{port}' for port in ports]:
        if address not in seen:
            seen.add(address)
            addresses.append(address)
    return addresses


def compact(value):
    if isinstance(value, list):
        return [compact(item) for item in value]
    if isinstance(value, dict):
        return {key: compact(item) for key, item in value.items()}
    if isinstance(value, str) and len(value) > 3000:
        return {'length': len(value), 'sha256': hashlib.sha256(value.encode()).hexdigest(), 'preview': value[:100]}
    return value


def previews(response):
    images = []
    for frame in (response or {}).get('messages', [])[-4:]:
        samples = [image for sample in frame.get('samples', [])
                   for image in (sample.get('values', {}).get('images', [])
                                 if sample.get('encoding') == 'application/json' else [sample])]
        for sample in samples:
            encoding = sample.get('encoding', '').lower()
            if encoding not in ('png', 'jpeg', 'jpg') or not sample.get('data'):
                continue
            raw = base64.b64decode(sample['data'], validate=True)
            if not (raw.startswith(b'\x89PNG\r\n\x1a\n') or raw.startswith(b'\xff\xd8')):
                continue
            target = sample['target']
            images.append({'label': target['instance_id'] + '.' + target['capability'],
                           'src': 'data:image/' + ('png' if encoding == 'png' else 'jpeg') + ';base64,' + sample['data']})
    return images[:12]


class Device:
    def __init__(self, address, label='', tls=False, local=False):
        self.address = validate_address(address)
        if type(tls) is not bool or type(local) is not bool or not isinstance(label, str) or len(label) > 200:
            raise ValueError('设备名称或 TLS 参数无效')
        self.id = hashlib.sha256((address + str(tls)).encode()).hexdigest()[:12]
        self.label, self.tls, self.local = label or address, tls, local
        self.channel = (grpc.secure_channel(address, grpc.ssl_channel_credentials(), options=GRPC_OPTIONS)
                        if tls else grpc.insecure_channel(address, options=GRPC_OPTIONS))
        self.rpc = rpc.RAPStub(self.channel)
        self.connected = False

    def info(self):
        return dict(id=self.id, address=self.address, label=self.label, tls=self.tls, local=self.local)

    def discover(self, timeout=4):
        self.connected = False
        description, errors = {}, []
        try:
            description = plain(self.rpc.Describe(pb.DescribeRequest(), timeout=timeout))
            if description['protocol_version'] != '3' or not description['runtime_id']:
                raise ValueError('设备未返回有效 RAP v3 Describe')
            self.connected = True
        except grpc.RpcError as exc:
            errors.append('Describe: ' + exc.code().name + ' · ' + exc.details())
        except ValueError as exc:
            errors.append(str(exc))
        catalog = [{**info, 'available': self.connected} for _, _, info in METHODS.values()]
        return {**self.info(), 'node_map': NodeIndex(ParseDict(description, pb.Description())).tree() if self.connected else None,
                'connected': self.connected, 'describe': description, 'methods': catalog, 'errors': errors}


class App:
    def __init__(self, data, address, local=False, label='', *, platform_url=None):
        self.data = Path(data)
        self.platform_url = platform_url.rstrip('/') if platform_url else None
        # Read-only containers (for example the EX002 deployment) cannot persist
        # the address book; the console still works, only bookmarks are lost.
        self.persist = True
        try:
            self.data.mkdir(parents=True, exist_ok=True)
        except OSError:
            self.persist = False
        self.token = secrets.token_urlsafe(32)
        self.devices, self.active = {}, {}
        self.lock, self.audit_lock = threading.Lock(), threading.Lock()
        # Embedded consoles remember their own runtime so "本机 RAP" can restore it.
        self.local_address = address if local and address else None
        # The embedded console registers the local runtime first so the page
        # shows the machine it was started with, even if other addresses were saved.
        if address:
            self.add(address, label=label, local=local)
        path = self.data / 'devices.json'
        if self.persist and path.exists():
            try:
                for item in json.loads(path.read_text()):
                    self.add(**item)
            except (OSError, ValueError, TypeError):
                pass

    def _platform_read(self, path):
        try:
            with urlopen(self.platform_url + '/cerebellum/' + path, timeout=3) as response:
                return json.load(response)
        except (URLError, OSError, ValueError) as exc:
            raise ValueError('无法读取 XR Harness 平台状态') from exc

    def platform_device(self, machine_id):
        if not self.platform_url or not isinstance(machine_id, str) or not machine_id:
            raise ValueError('XR Harness 未提供设备连接')
        inventory = self._platform_read('system0/machines')
        for machine in inventory.get('machines') or ():
            if machine.get('id') == machine_id and str(machine.get('protocol_version')) == '3':
                return self.add(machine['address'], label=machine['label']).info()
        raise ValueError('XR Harness 中没有找到此 RAP v3 设备')

    def _persist(self):
        """Rewrite the address book; local-only devices are intentionally transient."""
        if not self.persist:
            return
        path = self.data / 'devices.json'
        saved = [{k: v for k, v in d.info().items() if k != 'id'}
                 for d in self.devices.values() if not d.local]
        try:
            if saved:
                temp = path.with_suffix('.tmp')
                temp.write_bytes(json_bytes(saved))
                temp.replace(path)
            elif path.exists():
                path.unlink()
        except OSError:
            self.persist = False

    def _register(self, device):
        with self.lock:
            if device.id in self.devices:
                device.channel.close()
                return self.devices[device.id]
            if len(self.devices) >= 32:
                device.channel.close()
                raise ValueError('最多保存 32 个设备')
            self.devices[device.id] = device
            self._persist()
        return device

    def add(self, address, label='', tls=False, local=False):
        return self._register(Device(address, label, tls, local))

    def remove(self, device_id):
        with self.lock:
            device = self.devices.pop(device_id, None)
            if device is None:
                raise KeyError('未知设备')
            for call, owner in list(self.active.values()):
                if owner == device_id:
                    call.cancel()
            self._persist()
        device.channel.close()
        return {'removed': device.id, 'label': device.label, 'address': device.address}

    def discover_local(self):
        """Probe loopback for RAP services and register them as local devices."""
        addresses = local_addresses(self.local_address)
        found, probed = [], []

        def probe(address):
            device = Device(address, local=True)
            try:
                result = device.discover(timeout=1.5)
                if not result['connected']:
                    device.channel.close()
                    return None
                device.label = '本机 RAP · ' + (result['describe'].get('runtime_id') or address)
                return device
            except Exception:  # noqa: BLE001 - an unreachable port is a normal probe result
                device.channel.close()
                return None

        def register(device):
            if device is None:
                return None
            existing = self.devices.get(device.id)
            if existing is not None:
                device.channel.close()
                return existing
            return self._register(device)

        # The embedded runtime is authoritative and answers immediately.
        if self.local_address:
            probed.append(self.local_address)
            device = register(probe(self.local_address))
            if device is not None:
                return {'found': [device.info()], 'probed': probed}
        remaining = [address for address in addresses if address != self.local_address]
        if remaining:
            with ThreadPoolExecutor(max_workers=min(8, len(remaining))) as pool:
                results = list(pool.map(probe, remaining))
            probed.extend(remaining)
            for device in results:
                registered = register(device)
                if registered is not None:
                    found.append(registered.info())
        return {'found': found, 'probed': probed}

    def invoke(self, data, emit=None):
        device = self.devices[data['device']]
        req_type, res_type, info = METHODS[data['method']]
        if not device.connected:
            raise ValueError('请先成功发现该设备的 RAP 服务')
        timeout, limit = float(data.get('timeout', 30)), data.get('limit', 100)
        if not math.isfinite(timeout) or not .1 <= timeout <= 900 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('超时须为 0.1–900 秒；预览条数须为 1–100')
        if self.platform_url and not info['read_only']:
            status = self._platform_read('status')
            if (status.get('busy') is not False or status.get('run_slot_busy')
                    or status.get('teleop', {}).get('active') or status.get('zeroing', {}).get('active')):
                raise ValueError('XR Harness 正在占用设备，请等待任务、遥操或回零结束')
        args = data.get('args', {})
        if info['client_stream']:
            if not isinstance(args, list) or not 1 <= len(args) <= 100 or not all(isinstance(a, dict) for a in args):
                raise ValueError('Write 输入须为 1–100 条消息的 JSON 数组')
            requests = [ParseDict(a, req_type()) for a in args]
        else:
            if not isinstance(args, dict):
                raise ValueError('参数须为 JSON 对象')
            requests = ParseDict(args, req_type())
        call_id = data['call_id']
        if not isinstance(call_id, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', call_id):
            raise ValueError('call_id 无效')
        kind = ('stream' if info['client_stream'] else 'unary') + '_' + ('stream' if info['server_stream'] else 'unary')
        method = getattr(device.channel, kind)('/' + info['key'], request_serializer=lambda m: m.SerializeToString(),
                                               response_deserializer=res_type.FromString)
        started = time.monotonic()
        response, error, status, truncated = None, None, 'OK', False
        with self.lock:
            if call_id in self.active:
                raise ValueError('call_id 正在执行')
            if len(self.active) >= 32:
                raise ValueError('调试台并发请求已达上限')
            payload = iter(requests) if info['client_stream'] else requests
            call = method(payload, timeout=timeout) if info['server_stream'] else method.future(payload, timeout=timeout)
            self.active[call_id] = (call, device.id)
        try:
            if emit:
                emit({'kind': 'started', 'call_id': call_id})
            if info['server_stream']:
                messages, size = [], 0
                response = dict(messages=messages, stream_complete=False)
                for message in call:
                    value = plain(message)
                    messages.append(value)
                    size += len(json_bytes(value))
                    if emit:
                        emit({'kind': 'message', 'message': value})
                    # Retention bounds never cancel a Write or continuous Read.
                    while len(messages) > limit or (size > 8 * 1024 * 1024 and len(messages) > 1):
                        size -= len(json_bytes(messages.pop(0)))
                        truncated = True
                else:
                    response['stream_complete'] = True
            else:
                response = plain(call.result())
                if emit:
                    emit({'kind': 'message', 'message': response})
        except grpc.FutureCancelledError:
            status, error = 'CANCELLED', '原 RPC 已取消；可 Read.operation 核对操作收尾。Reset 不会撤销。'
        except grpc.RpcError as exc:
            status, error = exc.code().name, exc.details()
        finally:
            call.cancel()
            with self.lock:
                self.active.pop(call_id, None)
        receipt = dict(call_id=call_id, device=device.address, device_id=device.id, method=info['key'], request=args,
                       time=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), duration_ms=round((time.monotonic()-started)*1000),
                       grpc_status=status, error=error, response=response, truncated=truncated, read_only=info['read_only'])
        with self.audit_lock:
            try:
                with (self.data / 'requests.jsonl').open('ab') as file:
                    file.write(json_bytes(compact(receipt)) + b'\n')
            except OSError:
                # A lost audit line must not turn a successful call into an HTTP error.
                pass
        return {**receipt, 'previews': previews(response)}

    def close(self):
        with self.lock:
            for call, _ in self.active.values():
                call.cancel()
        for device in self.devices.values():
            device.channel.close()


class Server(ThreadingHTTPServer):
    daemon_threads = True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    @property
    def app(self):
        return self.server.app

    def send(self, status, data, content='application/json; charset=utf-8'):
        raw = data if isinstance(data, bytes) else json_bytes(data)
        self.send_response(status)
        for name, value in {'Content-Type': content, 'Content-Length': str(len(raw)), 'Cache-Control': 'no-store',
                            'X-Content-Type-Options': 'nosniff', 'X-Frame-Options': 'DENY'}.items():
            self.send_header(name, value)
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _local_host(self):
        if not self.app.platform_url:
            return True
        port = self.server.server_port
        return self.headers.get('Host', '').lower() in {f'127.0.0.1:{port}', f'localhost:{port}'}

    def do_GET(self):
        if not self._local_host():
            return self.send(403, {'error': '仅允许本机访问'})
        path = urlparse(self.path).path
        if path.startswith('/api/nodes/'):
            try:
                device_id, node_path = path[len('/api/nodes/'):].split('/', 1)
                device = self.app.devices[device_id]
                if not device.connected:
                    raise ValueError('请先发现设备')
                return self.send(200, NodeAPI(device.channel).get('/' + node_path, urlparse(self.path).query))
            except KeyError as exc:
                return self.send(404, {'error': str(exc)})
            except (ValueError, TypeError) as exc:
                return self.send(400, {'error': str(exc)})
            except grpc.RpcError as exc:
                return self.send(502, {'error': exc.details(), 'grpc_status': exc.code().name})
        if path == '/api/config':
            with self.app.lock:
                devices = [d.info() for d in self.app.devices.values()]
            return self.send(200, {'csrf': self.app.token, 'devices': devices})
        if path == '/api/map':
            return self.send(200, (HERE / 'data/map-catalog.json').read_bytes())
        files = {'/': ('index.html', 'text/html'), '/app.js': ('app.js', 'text/javascript'), '/video-preview.js': ('video-preview.js', 'text/javascript'), '/map-view.js': ('map-view.js', 'text/javascript'), '/schema-form.js': ('schema-form.js', 'text/javascript'), '/style.css': ('style.css', 'text/css')}
        if path in files:
            name, content = files[path]
            return self.send(200, (HERE / name).read_bytes(), content + '; charset=utf-8')
        self.send(404, {'error': 'Not found'})

    def do_POST(self):
        origin = self.headers.get('Origin')
        if self.headers.get('X-Debug-Token') != self.app.token or (origin and urlparse(origin).netloc != self.headers.get('Host')):
            return self.send(403, {'error': '仅允许同源调试台请求'})
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 4 * 1024 * 1024:
                raise ValueError('请求长度须为 1 字节至 4 MiB')
            def reject_constant(value):
                raise ValueError('JSON 不支持非有限数值')
            data = json.loads(self.rfile.read(size), parse_constant=reject_constant)
            if not isinstance(data, dict):
                raise ValueError('请求须为 JSON 对象')
            path = urlparse(self.path).path
            if path == '/api/devices':
                return self.send(200, self.app.add(**data).info())
            if path == '/api/platform-device':
                return self.send(200, self.app.platform_device(data.get('machine')))
            if path == '/api/devices/remove':
                if not isinstance(data.get('device'), str):
                    raise ValueError('device 参数无效')
                return self.send(200, self.app.remove(data['device']))
            if path == '/api/local':
                return self.send(200, self.app.discover_local())
            if path == '/api/discover':
                return self.send(200, self.app.devices[data['device']].discover())
            if path == '/api/call':
                streaming = False
                def emit(event):
                    nonlocal streaming
                    if not streaming:
                        self.send_response(200)
                        self.send_header('Content-Type', 'application/x-ndjson; charset=utf-8')
                        self.send_header('Cache-Control', 'no-store')
                        self.send_header('X-Accel-Buffering', 'no')
                        self.send_header('Connection', 'close')
                        self.end_headers()
                        self.close_connection = streaming = True
                    self.wfile.write(json_bytes(event) + b'\n')
                    self.wfile.flush()
                try:
                    receipt = self.app.invoke(data, emit)
                    emit({'kind': 'finished', 'receipt': receipt})
                except (BrokenPipeError, ConnectionResetError):
                    pass  # invoke's finally cancels the original gRPC call.
                except Exception as exc:
                    if not streaming:
                        raise
                    emit({'kind': 'error', 'error': str(exc)})
                return
            if path == '/api/cancel':
                with self.app.lock:
                    entry = self.app.active.get(data['call_id'])
                    cancelled = entry[0].cancel() if entry else False
                return self.send(200, {'cancelled': cancelled, 'note': '已请求取消 RPC；动作请核对状态。Reset 不会撤销。'})
            self.send(404, {'error': 'Not found'})
        except (ValueError, KeyError, TypeError, ParseError) as exc:
            self.send(400, {'error': str(exc)})
        except Exception as exc:
            self.send(500, {'error': type(exc).__name__ + ': ' + str(exc)})


def serve_in_thread(app, host='127.0.0.1', port=0):
    """Bind the console HTTP server and serve it from a daemon thread."""
    server = Server((host, port), Handler)
    server.app = app
    thread = threading.Thread(target=server.serve_forever, name='rap-web', daemon=True)
    thread.start()
    return server, thread


def main():
    parser = argparse.ArgumentParser(description='RAP v3 Describe / Write / Read test tool')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=2889)
    parser.add_argument('--address', help='Initial RAP gRPC host:port; no device is started')
    parser.add_argument('--data', default='.rap/debug')
    parser.add_argument('--platform-url', help='XR Harness URL for opening registered devices')
    args = parser.parse_args()
    app = App(args.data, args.address, platform_url=args.platform_url)
    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    server, _ = serve_in_thread(app, args.host, args.port)
    print(f'RAP Workbench http://{args.host}:{server.server_port}', flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
        app.close()


if __name__ == '__main__':
    main()
