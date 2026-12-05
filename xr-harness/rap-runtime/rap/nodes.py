"""Device URLs are a view of Describe; execution always goes through RAP v3."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from urllib.parse import parse_qs, quote, urlsplit

import grpc
from google.protobuf.json_format import MessageToDict, ParseDict, ParseError

from .model import GRPC_OPTIONS, validate_devices
from .protocol import rap_pb2 as pb, rap_pb2_grpc as rpc


def plain(message):
    return MessageToDict(message, preserving_proto_field_name=True,
                         always_print_fields_with_no_presence=True)


class NodeIndex:
    def __init__(self, description):
        self.description = description
        devices = validate_devices(description.devices, description.capabilities)
        self.paths = {}
        for ident in devices:
            parts, current = [], ident
            while current:
                segment = quote(current, safe='')
                if segment in ('.', '..'):
                    segment = segment.replace('.', '%2E')
                parts.append(segment)
                current = devices[current].parent_id
            self.paths[ident] = '/rap/' + '/'.join(reversed(parts))
        self.nodes = {}
        for ident, device in devices.items():
            caps = [plain(c) for c in description.capabilities if c.instance_id == ident]
            self.nodes[self.paths[ident]] = {
                **plain(device), 'url': self.paths[ident],
                'parent_url': self.paths.get(device.parent_id),
                'children': [{'instance_id': child.instance_id, 'type': child.type,
                              'url': self.paths[child.instance_id]}
                             for child in devices.values() if child.parent_id == ident],
                'capabilities': caps,
                'structural_only': not caps,
            }

    def tree(self):
        return {'protocol_version': self.description.protocol_version,
                'runtime_id': self.description.runtime_id, 'nodes': list(self.nodes.values())}

    def get(self, path):
        if path not in self.nodes:
            raise KeyError('Unknown device node')
        return self.nodes[path]


class NodeAPI:
    def __init__(self, channel):
        self.rpc = rpc.RAPStub(channel)

    def index(self):
        description = self.rpc.Describe(pb.DescribeRequest(), timeout=5)
        if description.protocol_version != '3':
            raise ValueError('Node URLs require RAP v3')
        return NodeIndex(description)

    @staticmethod
    def capability(node, name):
        for cap in node['capabilities']:
            if cap['capability'] == name:
                return cap
        raise KeyError('Capability is not declared on this node')

    def get(self, path, query=''):
        index = self.index()
        if path in ('/rap', '/rap/'):
            if query:
                raise ValueError('Select a device node first')
            return index.tree()
        node = index.get(path)
        args = parse_qs(query, keep_blank_values=True)
        if not args:
            return node
        if set(args) != {'capability'} or len(args['capability']) != 1:
            raise ValueError('Only one capability query is supported')
        cap = self.capability(node, args['capability'][0])
        if cap['definition']['access'] == 'write':
            return {'node': node['url'], 'capability': cap, 'method': 'POST',
                    'note': 'GET never executes motion; POST requires confirm_write=true'}
        call = self.rpc.Read(pb.ReadRequest(mode=pb.ONCE, targets=[pb.TargetRef(
            instance_id=node['instance_id'], capability=cap['capability'])]), timeout=15)
        try:
            return plain(next(call))
        finally:
            call.cancel()

    def execute(self, path, body):
        if not isinstance(body, dict) or set(body) - {'capability', 'values', 'data', 'encoding', 'expected_binding_digest', 'request_id', 'confirm_write'}:
            raise ValueError('Expected capability, values/data, encoding, expected_binding_digest, request_id and confirm_write')
        node = self.index().get(path)
        cap = self.capability(node, body.get('capability'))
        if cap['definition']['access'] != 'write':
            raise ValueError('This capability is read-only')
        if body.get('confirm_write') is not True:
            raise ValueError('Execution requires confirm_write=true')
        request_id = body.get('request_id')
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError('A nonempty request_id is required; retain it to query uncertain outcomes')
        if ('values' in body) == ('data' in body):
            raise ValueError('Provide exactly one values object or base64 data payload')
        if 'values' in body and not isinstance(body['values'], dict):
            raise ValueError('values must be an object')
        request = ParseDict({'request_id': request_id, 'sequence': '1', 'targets': [{
            'instance_id': node['instance_id'], 'capability': cap['capability'],
            **{k: body[k] for k in ('values', 'data', 'encoding', 'expected_binding_digest') if k in body}}]}, pb.WriteInput())
        call = self.rpc.Write(iter([request]), timeout=120)
        last = None
        try:
            for event in call:
                last = event
            if last is None or last.type not in ('completed', 'failed', 'cancelled'):
                raise RuntimeError('No terminal action result; read runtime.status by request_id before retry')
            return {'request_id': request_id, 'operation': plain(last.operation)}
        finally:
            call.cancel()


class NodeHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, value):
        payload = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def dispatch(self, write=False):
        try:
            url = urlsplit(self.path)
            if write:
                origin = self.headers.get('Origin')
                if origin and urlsplit(origin).netloc != self.headers.get('Host'):
                    return self.reply(403, {'error': 'Cross-origin control is not allowed'})
                if self.headers.get_content_type() != 'application/json' or url.query:
                    raise ValueError('POST requires application/json and a node URL without query')
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 1024 * 1024:
                    raise ValueError('Body must be 1 byte to 1 MiB')
                def reject(value):
                    raise ValueError('Non-finite JSON numbers are not allowed')
                body = json.loads(self.rfile.read(size), parse_constant=reject)
                value = self.server.api.execute(url.path, body)
            else:
                value = self.server.api.get(url.path, url.query)
            self.reply(200, value)
        except KeyError as exc:
            self.reply(404, {'error': str(exc)})
        except (ValueError, TypeError, ParseError) as exc:
            self.reply(400, {'error': str(exc)})
        except grpc.RpcError as exc:
            status = {grpc.StatusCode.INVALID_ARGUMENT: 400, grpc.StatusCode.NOT_FOUND: 404,
                      grpc.StatusCode.ALREADY_EXISTS: 409, grpc.StatusCode.FAILED_PRECONDITION: 409,
                      grpc.StatusCode.RESOURCE_EXHAUSTED: 409, grpc.StatusCode.UNIMPLEMENTED: 501,
                      grpc.StatusCode.DEADLINE_EXCEEDED: 504}.get(exc.code(), 502)
            self.reply(status, {'error': exc.details(), 'grpc_status': exc.code().name,
                                'note': 'Do not retry uncertain motion; query RAP by request_id'})
        except Exception as exc:
            self.reply(500, {'error': str(exc)})

    def do_GET(self):
        self.dispatch()

    def do_POST(self):
        self.dispatch(write=True)


def serve_nodes(address, bind):
    host, port = bind.rsplit(':', 1)
    channel = grpc.insecure_channel(address, options=GRPC_OPTIONS)
    try:
        server = ThreadingHTTPServer((host, int(port)), NodeHandler)
    except BaseException:
        channel.close()
        raise
    server.daemon_threads = True
    server.api = NodeAPI(channel)
    server.channel = channel
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
