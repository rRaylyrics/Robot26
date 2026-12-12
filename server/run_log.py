"""Persist MCP requests, robot feedback, and camera evidence on the laptop."""
import asyncio
import base64
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import re
from pathlib import Path
import threading
import time
import uuid

from mcp.server.mcpserver import MCPServer


RUNS = Path(__file__).resolve().parents[1] / "data" / "runs"
BEIJING = timezone(timedelta(hours=8), name="Asia/Shanghai")
SECRET_FIELDS = {"api_key", "authorization", "key", "password", "token",
                 "wallx_api_key", "ex001_ssh_password"}
LOGGER = logging.getLogger(__name__)


class RunLog:
    def __init__(self, wallx_key, root=RUNS):
        self.wallx_key = wallx_key
        stamp = datetime.now(BEIJING).strftime("%Y%m%dT%H%M%S+0800")
        self.path = root / f"mcp-{stamp}-{uuid.uuid4().hex[:8]}"
        self.lock = threading.Lock()

    def _redact(self, value, secrets):
        if isinstance(value, dict):
            return {key: "[redacted]" if key.lower() in SECRET_FIELDS else self._redact(item, secrets)
                    for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._redact(item, secrets) for item in value]
        if isinstance(value, str):
            for secret in secrets:
                if len(secret) >= 8:
                    value = value.replace(secret, "[redacted]")
                else:
                    value = re.sub(r"(?<!\w)" + re.escape(secret) + r"(?!\w)", "[redacted]", value)
        return value

    def write(self, event, *, image_blocks=None, **fields):
        try:
            try:
                api_key = self.wallx_key()
            except (OSError, ValueError):
                api_key = os.getenv("WALLX_API_KEY")
            secrets = tuple(filter(None, (api_key, os.getenv("EX001_SSH_PASSWORD"))))
            with self.lock:
                self.path.mkdir(parents=True, exist_ok=True)
                if image_blocks:
                    self._save_images(image_blocks, fields["call_id"])
                record = {"time": datetime.now(BEIJING).isoformat(timespec="milliseconds"),
                          "event": event, **self._redact(fields, secrets)}
                line = json.dumps(record, ensure_ascii=False)
                with (self.path / "events.jsonl").open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
            return True
        except (OSError, ValueError, TypeError) as error:
            # Logging failures must not turn a submitted motion into a tool failure.
            LOGGER.warning("EX001 run log write failed (%s)", type(error).__name__)
            return False

    def _save_images(self, images, call_id):
        directory = self.path / "frames"
        for index, block in enumerate(images, 1):
            data = block.pop("data")
            try:
                frame = base64.b64decode(data, validate=True)
                directory.mkdir(exist_ok=True)
                suffix = {"image/jpeg": ".jpg", "image/png": ".png"}.get(block.get("mimeType"), ".bin")
                path = directory / f"{call_id}-{index}{suffix}"
                path.write_bytes(frame)
                block.update(file=path.relative_to(self.path).as_posix(), bytes=len(frame))
            except (OSError, ValueError) as error:
                block["save_error"] = type(error).__name__


class LoggedServer(MCPServer):
    def __init__(self, *args, run_log, **kwargs):
        super().__init__(*args, **kwargs)
        self.run_log = run_log

    async def call_tool(self, name, arguments, context=None):
        call_id = uuid.uuid4().hex
        started = time.monotonic()
        self.run_log.write("tool_request", call_id=call_id, tool=name, arguments=arguments)
        try:
            result = await super().call_tool(name, arguments, context)
        except (Exception, asyncio.CancelledError) as error:
            cause = error.__cause__ or error
            self.run_log.write("tool_error", call_id=call_id, tool=name,
                               elapsed_ms=round((time.monotonic() - started) * 1000),
                               error_type=type(cause).__name__, error_code=getattr(cause, "code", None),
                               message=str(cause))
            raise
        body = result.model_dump(mode="json", by_alias=True, exclude_none=True)
        blocks = body.get("content", [])
        images = [block for block in blocks if block.get("type") == "image"]
        self.run_log.write("tool_result", call_id=call_id, tool=name, response=body,
                           elapsed_ms=round((time.monotonic() - started) * 1000),
                           image_blocks=images)
        return result
