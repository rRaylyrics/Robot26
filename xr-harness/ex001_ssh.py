"""Relay EX001 requests from the laptop over OpenSSH into the Client container."""

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


MAX_RESPONSE = 9 * 1024 * 1024
ROUTE = re.compile(r"/v1/(?:status|observe|runs(?:/[A-Za-z0-9][A-Za-z0-9_-]{0,63}(?:/stop)?)?)")


def relay(port):
    request = json.loads(sys.stdin.buffer.read(8193))
    method, path = request["method"], request["path"]
    if method not in ("GET", "POST") or not ROUTE.fullmatch(path):
        raise ValueError("Unsupported EX001 operation")
    connection = HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        connection.request(method, path, body=request["body"], headers={
            "Authorization": request["authorization"], "Content-Type": "application/json",
        })
        reply = connection.getresponse()
        body = reply.read(MAX_RESPONSE + 1)
        if len(body) > MAX_RESPONSE:
            raise ValueError("EX001 observation exceeded response limit")
        sys.stdout.buffer.write(str(reply.status).encode("ascii") + b"\n" + body)
    finally:
        connection.close()


def ssh_command(host, container, remote_dir, remote_port):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@:-]*", host):
        raise ValueError("Use an SSH host alias or user@host")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", container) or not remote_dir.startswith("/"):
        raise ValueError("Use the official container name and an absolute container path")
    remote = ["docker", "exec", "-i", container, "python3",
              remote_dir.rstrip("/") + "/ex001_ssh.py", "relay", "--port", str(remote_port)]
    executable = "ssh.exe" if os.name == "nt" else "ssh"
    return [executable, "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", host, shlex.join(remote)]


def handler(command):
    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def dispatch(self):
            if not ROUTE.fullmatch(self.path):
                self.send_error(404)
                return
            try:
                self.connection.settimeout(5)
                length = int(self.headers.get("Content-Length", "0"))
                auth = self.headers.get("Authorization", "")
                if not 0 <= length <= 4096 or len(auth) > 540:
                    raise ValueError("Invalid payload")
                request = json.dumps({
                    "method": self.command, "path": self.path, "authorization": auth,
                    "body": self.rfile.read(length).decode("utf-8") if length else None,
                }).encode()
            except (ValueError, OSError):
                self.send_error(400)
                return
            try:
                response = subprocess.run(command, input=request, capture_output=True, timeout=19, check=True,
                                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                raw_status, _, body = response.stdout.partition(b"\n")
                status = int(raw_status)
                if not 200 <= status < 600 or not body or len(body) > MAX_RESPONSE:
                    raise ValueError("Invalid EX001 SSH reply")
            except (OSError, ValueError, subprocess.SubprocessError):
                status = 502
                # The Brain must reconcile an ambiguous start with the same run ID.
                body = b'{"error":"EX001 SSH transport failed"}'
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except ConnectionError:
                pass

        do_GET = do_POST = dispatch
    return Proxy


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    remote = sub.add_parser("relay")
    remote.add_argument("--port", type=int, default=8765)
    laptop = sub.add_parser("laptop")
    laptop.add_argument("--host", required=True)
    laptop.add_argument("--container", required=True)
    laptop.add_argument("--remote-dir", required=True)
    laptop.add_argument("--remote-port", type=int, default=8765)
    laptop.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if args.mode == "relay":
        relay(args.port)
        return
    command = ssh_command(args.host, args.container, args.remote_dir, args.remote_port)
    with ThreadingHTTPServer(("127.0.0.1", args.port), handler(command)) as server:
        print(f"EX001 SSH relay at http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
