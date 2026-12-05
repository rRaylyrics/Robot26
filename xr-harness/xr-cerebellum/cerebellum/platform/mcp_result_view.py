"""Optional model-facing result projection; original HTTP/RAP results stay intact."""
from __future__ import annotations

import copy
import functools
import hashlib
import inspect
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any



COMPACT_INSTRUCTIONS = (
    "\nCompact results retain execution feedback and all capability contracts in each profiles/describe result. "
    "definition_ref/contract_ref refer to capability_definitions in the same result. No extra query is needed. "
    "Read full_receipt with attachment(ref=..., format='json') for archived recording details or the original JSON."
)


class ResultViewConfigError(ValueError):
    """The HTTP/stdio result-view environment is invalid."""


@functools.lru_cache(maxsize=4)
def _configured_view(mode, directory):
    raw_mode = str(mode or 'full').strip()
    normalized = raw_mode.lower()
    if normalized == 'full':
        return None
    if normalized != 'compact':
        raise ResultViewConfigError(
            "CEREBELLUM_MCP_RESULT_DETAIL must be full or compact "
            f"(got {raw_mode!r})")
    if not directory:
        raise ResultViewConfigError(
            "CEREBELLUM_MCP_RESULT_DETAIL=compact requires "
            "CEREBELLUM_MCP_RECEIPT_DIR (receipt archive directory)")
    return ModelResultView(directory)


def native_result_view():
    return _configured_view(os.environ.get('CEREBELLUM_MCP_RESULT_DETAIL', 'full'),
                            os.environ.get('CEREBELLUM_MCP_RECEIPT_DIR', ''))


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


ARCHIVED_BINARY_PREFIX = "[binary field archived:"
ARCHIVED_BINARY_SUFFIX = "see full_receipt]"
IMAGE_MEDIA_FIELDS = ("content_type", "mimeType", "mime_type", "media_type", "mediaType")
IMAGE_ENCODINGS = {"png", "jpeg", "jpg", "webp", "gif"}


def archived_binary_marker(size: int) -> str:
    return f"{ARCHIVED_BINARY_PREFIX} {size} base64 characters; {ARCHIVED_BINARY_SUFFIX}"


def is_archived_binary(value: Any) -> bool:
    """True for the archive placeholder this module writes (prefix is stable)."""
    return isinstance(value, str) and value.startswith(ARCHIVED_BINARY_PREFIX)


def _image_media_type(value: dict) -> str:
    for field in IMAGE_MEDIA_FIELDS:
        media = value.get(field)
        if isinstance(media, str) and media.lower().startswith("image/"):
            return media.lower()
    return ""


def _is_image_binary_field(key: str, value: dict, item: Any, *,
                           image_carrier: bool = False) -> bool:
    """Image bytes are decision input; projection must leave them for the encoder."""
    if not isinstance(item, str) or is_archived_binary(item):
        return False
    if key == "inline_base64":
        return image_carrier or bool(_image_media_type(value))
    if key == "base64":
        # ``images``/``_rap_inline_images`` entries are known pixel envelopes.
        # Bare payload fields still need an image content type so ordinary
        # base64 metadata can be archived as before.
        if image_carrier:
            return True
        for field in ("content_type", "mimeType", "mime_type"):
            media = value.get(field)
            if isinstance(media, str) and media.lower().startswith("image/"):
                return True
        return False
    if key == "data":
        encoding = value.get("encoding")
        if isinstance(encoding, str):
            encoding = encoding.strip().lower()
            if encoding.startswith("image/"):
                return True
            if encoding.rsplit("/", 1)[-1] in IMAGE_ENCODINGS:
                return True
        return bool(_image_media_type(value))
    return False


#: One-time run-scoped secrets that may appear in a live tool result but must
#: never be written into the long-lived receipt archive.  The archive keeps the
#: rest of the receipt (the queue/task data remains inspectable); only the
#: token value is replaced.
RECEIPT_SECRET_KEYS = {"credential", "watcher_token"}
RECEIPT_SECRET_MARKER = "[redacted: one-time watcher credential]"


def _receipt_safe(value: Any) -> Any:
    """Copy ``value`` with one-time run credentials replaced, never dropped."""
    if isinstance(value, list):
        return [_receipt_safe(item) for item in value]
    if not isinstance(value, dict):
        return value
    out = {}
    for key, item in value.items():
        if key in RECEIPT_SECRET_KEYS and isinstance(item, str) and item.strip():
            out[key] = RECEIPT_SECRET_MARKER
        else:
            out[key] = _receipt_safe(item)
    return out


class ReceiptStore:
    """Content-addressed full JSON receipts, readable through the existing attachment tool."""

    def __init__(self, directory: str):
        if not directory:
            raise ValueError(
                "compact results require --receipt-dir "
                "(CEREBELLUM_MCP_RECEIPT_DIR for the HTTP /mcp endpoint)")
        self.root = Path(directory).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)

    def save(self, value: dict) -> str:
        # The live result is returned once by the caller; the archived copy is
        # long-lived and must not retain a still-valid bearer token.
        value = _receipt_safe(value)
        raw = _json(value).encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        path = self.root / (digest + ".json")
        fd, temporary = tempfile.mkstemp(prefix=".receipt-", dir=self.root)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temporary, path)  # Publish a complete file without replacing an existing one.
            except FileExistsError:
                if path.read_bytes() != raw:
                    raise ValueError("Receipt archive integrity mismatch")
        finally:
            Path(temporary).unlink(missing_ok=True)
        return "receipt:" + digest

    def read(self, ref: str) -> dict:
        if not re.fullmatch(r"receipt:[0-9a-f]{64}", ref):
            raise ValueError("Invalid receipt reference")
        raw = (self.root / (ref[8:] + ".json")).read_bytes()
        if hashlib.sha256(raw).hexdigest() != ref[8:]:
            raise ValueError("Receipt archive integrity mismatch")
        return json.loads(raw)


CONTRACT_FIELDS = (
    "profile", "kind", "summary", "semantics", "input_schema", "output_schema",
)
RECORDING_ARCHIVE_FIELDS = {"manifest", "directory", "files", "keyframes"}
IMAGE_ARCHIVE_FIELDS = {"path", "file_path", "sha256", "bytes", "byte_size"}
CONTRACT_TREES = {"input_schema", "output_schema", "semantics", "definition"}


def _recording_issues(value: Any, path: str = "") -> list[dict]:
    issues = []
    if isinstance(value, dict):
        for key, item in value.items():
            location = f"{path}.{key}" if path else key
            if key in {"error", "errors", "warning", "warnings"} and item:
                issues.append({"at": location, "value": copy.deepcopy(item)})
            elif isinstance(item, (dict, list)):
                issues.extend(_recording_issues(item, location))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            issues.extend(_recording_issues(item, f"{path}[{index}]"))
    return issues


def _describe(value: dict) -> None:
    """Keep raw contracts; remove the flattened duplicate only when it is lossless."""
    description = value.get("description")
    if not isinstance(description, dict):
        return
    caps = description.get("capabilities")
    if not isinstance(caps, list):
        return
    expected = []
    for item in caps:
        if not isinstance(item, dict):
            return
        definition = item.get("definition") or {}
        expected.append({
            "instance_id": item.get("instance_id", ""),
            "capability": item.get("capability", ""),
            "key": f"{item.get('instance_id', '')}.{item.get('capability', '')}",
            "kind": definition.get("kind", ""),
            "access": definition.get("access", ""),
            "profile": definition.get("profile", ""),
            "summary": definition.get("summary", ""),
            "semantics": definition.get("semantics") or {},
            "verification": item.get("verification", ""),
            "channels": item.get("channels") or [],
            "input_schema": definition.get("input") or {},
            "output_schema": definition.get("output") or {},
        })
    if value.get("capabilities") == expected:
        del value["capabilities"]
    # Preserve every definition field, including future execution semantics.
    definitions: dict[str, dict] = {}
    keys: dict[str, str] = {}
    for item in caps:
        definition = item.get("definition")
        if not isinstance(definition, dict):
            continue
        encoded = _json(definition)
        key = keys.setdefault(encoded, f"d{len(keys) + 1}")
        definitions[key] = definition
        item.pop("definition")
        item["definition_ref"] = key
    if definitions:
        description["capability_definitions"] = definitions


def _profiles(value: dict) -> None:
    """Share identical per-instance contracts, preserving availability/delivery data."""
    definitions: dict[str, dict] = {}
    keys: dict[str, str] = {}
    schemas: dict[str, str] = {}
    for runtime in value.get("runtimes") or []:
        for row in runtime.get("capabilities") or []:
            if not isinstance(row, dict):
                continue
            contract = {key: row[key] for key in CONTRACT_FIELDS if key in row}
            if not contract:
                continue
            encoded = _json(contract)
            key = keys.setdefault(encoded, f"c{len(keys) + 1}")
            definitions[key] = contract
            if "input_schema" in contract:
                schemas[_json(contract["input_schema"])] = key + ".input_schema"
            for field in contract:
                del row[field]
            row["contract_ref"] = key
    for tool in (value.get("dynamic_tools") or {}).get("tools") or []:
        if isinstance(tool, dict) and "input_schema" in tool:
            reference = schemas.get(_json(tool["input_schema"]))
            if reference:
                del tool["input_schema"]
                tool["input_schema_ref"] = reference
    if definitions:
        value["capability_definitions"] = definitions


def _walk(value: Any, *, camera_metadata: bool = False,
          image_carrier: bool = False) -> Any:
    """Remove only named archive fields; never drop unknown state/error fields."""
    if isinstance(value, list):
        return [_walk(item, camera_metadata=camera_metadata,
                      image_carrier=image_carrier) for item in value]
    if not isinstance(value, dict):
        return value
    out = {}
    for key, item in value.items():
        if key in CONTRACT_TREES:
            out[key] = copy.deepcopy(item)
            continue
        if camera_metadata and key in IMAGE_ARCHIVE_FIELDS:
            continue
        binary_field = key in {"base64", "inline_base64"} or (
            key == "data" and ("content_type" in value or "encoding" in value)
        )
        carrier = image_carrier or key in {"images", "views", "_rap_inline_images"}
        if binary_field and _is_image_binary_field(key, value, item,
                                                   image_carrier=carrier):
            # The HTTP encoder still needs these pixels to emit a native image
            # block.  It removes the base64 from the JSON it returns, so keeping
            # the carrier here does not duplicate bytes in the model context.  A
            # placeholder here would be handed to the client as undecodable image
            # data when the optional ``mcp`` package is absent.
            out[key] = item
            continue
        if binary_field and isinstance(item, str) and len(item) > 4096 and re.fullmatch(r"[A-Za-z0-9+/=\s]+", item):
            out[key] = archived_binary_marker(len(item))
            continue
        if key == "recording" and isinstance(item, dict) and "status" in item:
            recording = {k: copy.deepcopy(v) for k, v in item.items()
                         if k not in RECORDING_ARCHIVE_FIELDS}
            for name in ("files", "keyframes"):
                if isinstance(item.get(name), (list, dict)):
                    recording[name + "_count"] = len(item[name])
                    issues = _recording_issues(item[name], name)
                    if issues:
                        recording[name + "_issues"] = issues
            out[key] = recording
        else:
            out[key] = _walk(item, camera_metadata=key == "images",
                             image_carrier=carrier)
    # Remove exact outer/inner duplicates only. Disagreement remains visible.
    result = out.get("result")
    if out.get("op") in {"call", "action_status"} and isinstance(result, dict):
        for key in ("action_id", "request_id", "status", "accepted_sequence", "executed_sequence"):
            if key in out and key in result and out[key] == result[key]:
                del result[key]
    if out.get("op") == "describe":
        _describe(out)
    elif out.get("op") == "profiles":
        _profiles(out)
    return out


class ModelResultView:
    """Keep tool names, arguments, execution and image blocks; compact JSON only."""

    def __init__(self, directory: str):
        self.store = ReceiptStore(directory)

    def project(self, value: Any) -> Any:
        if isinstance(value, list):
            return [self.project(item) for item in value]
        if not isinstance(value, dict):
            return value  # FastMCP Image instances pass through unchanged.
        original = copy.deepcopy(value)
        try:
            compact = _walk(original)
        except (ValueError, TypeError, KeyError):
            # An unfamiliar future result must remain inspectable in full.
            return value
        if compact == value:
            return value
        reference_overhead = len(_json({"full_receipt": "receipt:" + "0" * 64}))
        if len(_json(compact)) + reference_overhead >= len(_json(value)):
            return value
        # Archive must succeed before the reduced result is returned to the model.
        try:
            compact["full_receipt"] = self.store.save(value)
        except (OSError, ValueError):
            # The robot may already have moved. Return its full receipt, not a
            # projection error that could invite resubmitting a completed action.
            full = copy.deepcopy(value)
            full["result_view_warning"] = "Full result retained because receipt archival failed."
            return full
        return compact

    def wrap(self, function, name: str, *, native=False):
        signature = inspect.signature(function)
        try:
            import mcp_wire
        except Exception:  # noqa: BLE001 - result view remains usable standalone
            mcp_wire = None

        @functools.wraps(function)
        def invoke(*args, **kwargs):
            try:
                bound = signature.bind(*args, **kwargs)
                bound.apply_defaults()
            except TypeError:
                bound = None
            # The compact wire multiplexers preserve the legacy result/image/
            # receipt semantics.  Resolve the effective old operation from the
            # op argument before applying those projections.
            effective = name
            wire_params = None
            if mcp_wire is not None and name in mcp_wire.MULTIPLEXED_WIRE_TOOLS and bound:
                op = str(bound.arguments.get("op") or "")
                params = bound.arguments.get("params")
                wire_params = params if isinstance(params, dict) else {}
                mapping = (mcp_wire.PLATFORM_OP_TARGET if name == "platform"
                           else mcp_wire.MOTION_OP_TARGET)
                effective = mapping.get(op, name)
            if effective == "attachment":
                if wire_params is not None:
                    ref = wire_params.get("ref", "")
                    fmt = wire_params.get("format", "meta")
                else:
                    ref = bound.arguments.get("ref", "") if bound else ""
                    fmt = bound.arguments.get("format", "meta") if bound else "meta"
                if isinstance(ref, str) and ref.startswith("receipt:"):
                    result = self.store.read(ref)
                    if fmt == "meta":
                        return {"ok": True, "ref": ref, "format": "json",
                                "bytes": len(_json(result).encode("utf-8"))}
                    if fmt in {"json", "text"}:
                        return result  # Explicit full read is never compacted again.
                    raise ValueError("Receipt attachments support meta/json/text")
                return function(*args, **kwargs)  # Other explicit asset reads stay full.
            result = function(*args, **kwargs)
            if (effective == "rap" and isinstance(result, dict)
                    and isinstance(result.get("_rap_inline_images"), list)):
                # The optional mcp SDK may be absent; platform_mcp then returns
                # a neutral carrier so the /mcp encoder can still emit native
                # image blocks.  Never run the text compaction over the carrier:
                # that would replace the only pixels with an archive placeholder.
                from platform_mcp import _image_block
                images = [
                    image for image in result["_rap_inline_images"]
                    if (isinstance(image, dict) and isinstance(image.get("base64"), str)
                        and image["base64"] and not is_archived_binary(image["base64"]))
                ]
                if not images:
                    return result
                blocks = []
                for image in images:
                    block = _image_block({"base64": image["base64"],
                                          "content_type": image.get("mimeType") or "image/jpeg",
                                          "frame_id": image.get("frame_id")})
                    if block is None:
                        # Let the platform's own /mcp encoder use the carrier.
                        blocks = None
                        break
                    blocks.append(block)
                payload = result.get("_rap_payload")
                if not isinstance(payload, dict):
                    return result
                if blocks is not None:
                    projected = copy.deepcopy(self.project(payload))
                    try:
                        projected["full_receipt"] = self.store.save(result)
                    except (OSError, ValueError):
                        return [*blocks, payload]
                    return [*blocks, projected]
                # No optional SDK here.  Keep the pixel carrier intact for
                # agent_mcp._content, but compact its metadata and publish the
                # original carrier as a receipt, exactly like the native path.
                try:
                    compact_payload = _walk(copy.deepcopy(payload))
                    receipt = self.store.save(result)
                except (OSError, ValueError, TypeError, KeyError):
                    return result
                carrier = copy.deepcopy(result)
                carrier["_rap_payload"] = compact_payload
                carrier["_rap_payload"]["full_receipt"] = receipt
                return carrier
            if effective == "rap" and isinstance(result, dict) and result.get("ok") and result.get("op") == "obs":
                # RAP observation samples carry image bytes as data/encoding,
                # not as the platform's base64/content_type image envelope.
                # These pixels are decision input, never optional archive data.
                from platform_mcp import _image_block
                blocks, indexes = [], []
                for index, sample in enumerate((result.get("frame") or {}).get("samples") or []):
                    if not isinstance(sample, dict):
                        continue
                    encoding = str(sample.get("encoding", "")).lower()
                    if encoding not in {"png", "jpeg", "jpg"} or not isinstance(sample.get("data"), str):
                        continue
                    block = _image_block({"base64": sample["data"], "content_type": "image/" + encoding})
                    if block is not None:
                        blocks.append(block)
                        indexes.append(index)
                if blocks:
                    projected = copy.deepcopy(self.project(result))
                    try:
                        projected["full_receipt"] = self.store.save(result)
                    except (OSError, ValueError):
                        return [*blocks, result]
                    for content_index, sample_index in enumerate(indexes):
                        sample = projected["frame"]["samples"][sample_index]
                        sample.pop("data", None)
                        sample["image_content_index"] = content_index
                    return [*blocks, projected]
            if (effective in {"rap", "motion_action", "look", "platform_read",
                              "pipeline", "motion_run"}
                    or name.startswith("rap_")):
                projected = self.project(result)
                if (effective == "rap" and isinstance(projected, dict)
                        and projected.get("op") in {"profiles", "describe"}
                        and "full_receipt" in projected):
                    # FastMCP normally pretty-prints dictionaries. Send the same
                    # complete contracts without indentation so its text view
                    # does not needlessly hit the Harness output limit.
                    if native:
                        return projected
                    from mcp.types import CallToolResult, TextContent
                    return CallToolResult(
                        content=[TextContent(type="text", text=_json(projected))],
                        structuredContent=projected,
                    )
                return projected
            return result

        return invoke
