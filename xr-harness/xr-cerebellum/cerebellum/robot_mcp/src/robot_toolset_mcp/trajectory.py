"""Canonical MCP trajectories: raw tool names and lossless, content-addressed payloads."""
import asyncio
import hashlib
import json
import logging
import threading
import time
import uuid
from pathlib import Path

from jsonschema import Draft202012Validator
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult

log = logging.getLogger(__name__)


def json_value(value):
    if hasattr(value, 'model_dump'):
        return json_value(value.model_dump(mode='json', by_alias=True, exclude_none=True))
    if isinstance(value, dict):
        return {str(k): ('<redacted>' if any(s in str(k).lower() for s in
                ('api_key', 'password', 'secret', 'token')) else json_value(v)) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [json_value(v) for v in value]
    return value


class Trajectory:
    def __init__(self, root, description, binding):
        self.root = Path(root) / uuid.uuid4().hex
        (self.root / 'payloads').mkdir(parents=True)
        self.lock = threading.Lock()
        self.description = description
        self.binding = dict(binding)

    def payload(self, value):
        data = json.dumps(json_value(value), ensure_ascii=False, allow_nan=False,
                          sort_keys=True, separators=(',', ':')).encode()
        digest = hashlib.sha256(data).hexdigest()
        relative = f'payloads/{digest}.json'
        with self.lock:
            path = self.root / relative
            if not path.exists():
                path.write_bytes(data)
        return {'path': relative, 'sha256': digest}

    def event(self, **values):
        record = {'schema_version': 1, 'server': 'rap', 'time_unix_ns': time.time_ns(), **values}
        with self.lock, (self.root / 'calls.jsonl').open('a') as stream:
            stream.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + '\n')


class TracedMCP(FastMCP):
    def __init__(self, *args, trajectory, **kwargs):
        self.trajectory = trajectory
        self._manifest = None
        super().__init__(*args, **kwargs)

    async def list_tools(self):
        tools = await super().list_tools()
        if self._manifest is None:
            from importlib.metadata import version, PackageNotFoundError
            try:
                package_version = version('robot-toolset-mcp')
            except PackageNotFoundError:
                package_version = '0.3.0+vendored'
            self._manifest = self.trajectory.payload({
                'schema_version': 1, 'server': 'rap', 'package_version': package_version,
                'rap': self.trajectory.description, 'vla_binding': self.trajectory.binding, 'tools': tools})
            self.trajectory.event(event='manifest', manifest=self._manifest)
        return tools

    async def call_tool(self, name, arguments):
        call_id = uuid.uuid4().hex
        tools = {tool.name: tool for tool in await self.list_tools()}
        # Persist inputs before executing.
        self.trajectory.event(event='start', call_id=call_id, tool=name,
                              arguments=self.trajectory.payload(arguments), manifest=self._manifest)
        try:
            Draft202012Validator(tools[name].inputSchema).validate(arguments or {})
            result = await super().call_tool(name, arguments)
        except BaseException as exc:
            self._finish(call_id, name, is_error=True,
                         status='cancelled' if isinstance(exc, asyncio.CancelledError) else 'error',
                         result={'error': str(exc), 'type': type(exc).__name__})
            raise
        if isinstance(result, CallToolResult):
            value = result.model_dump(mode='json', exclude_none=True)
        elif isinstance(result, tuple):
            content, structured = result
            value = {'content': content, 'structuredContent': structured}
        else:
            value = {'content': result}
        self._finish(call_id, name, is_error=getattr(result, 'isError', False) or
                     value.get('structuredContent', {}).get('ok') is False, status='returned', result=value)
        return result

    def _finish(self, call_id, name, *, result, **values):
        try:
            self.trajectory.event(event='end', call_id=call_id, tool=name,
                                  result=self.trajectory.payload(result), **values)
        except Exception:
            # Never turn an already executed action into a retryable tool error.
            log.exception('Trajectory end write failed for call_id=%s; execution outcome unchanged', call_id)
