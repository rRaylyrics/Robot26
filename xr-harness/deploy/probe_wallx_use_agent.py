"""Compare documented Wall-X modes without connecting to a robot.

Dependencies: msgpack, Pillow, python-dotenv, websockets (sync client).
Run from the repository root: python xr-harness/deploy/probe_wallx_use_agent.py
"""

import argparse
import hashlib
import io
import json
import time
from pathlib import Path
from urllib.parse import urlsplit

import msgpack
from dotenv import dotenv_values
from PIL import Image, ImageDraw
from websockets.exceptions import InvalidStatus, WebSocketException
from websockets.sync.client import connect


def test_payload(embodiment):
    image = Image.new("RGB", (448, 336), "#c9b39c")
    ImageDraw.Draw(image).rectangle((130, 100, 315, 245), fill="#316da2")
    buffer = io.BytesIO()
    image.save(buffer, "JPEG")
    jpeg = buffer.getvalue()
    return {
        "embodiment": embodiment,
        "normalization": "provided",
        "instruction": "Fold the blue towel in half, then place it on the left side of the table.",
        "observation": {
            "images": dict.fromkeys(("front", "left_wrist", "right_wrist"), jpeg),
            "state": {
                "left_ee": {"position": [0.2905, 0.0224, 0.3754],
                            "rotation_rpy": [0.2968, -0.3565, -0.1049], "gripper": 0.107},
                "right_ee": {"position": [0.2825, -0.0510, 0.3906],
                             "rotation_rpy": [0.0270, -0.5094, -0.3716], "gripper": 0.119},
            },
        },
        "return_body": {"car_pose": False, "head_pose": False, "lift": False},
    }


def summarize(reply):
    if not isinstance(reply, dict):
        return {"response_type": type(reply).__name__}
    actions = reply.get("actions")
    result = {"fields": sorted(reply)}
    for field in ("error", "usage", "valid_rows", "subtask", "plan", "success"):
        if field in reply:
            result[field] = reply[field]
    for field, key in (("server_timing", "infer_ms"), ("_sampling", "seed_source")):
        if isinstance(reply.get(field), dict) and key in reply[field]:
            result[key] = reply[field][key]
    if isinstance(actions, dict):
        result["action_frames"] = {
            part: {field: len(values) for field, values in block.items() if isinstance(values, list)}
            for part, block in actions.items() if isinstance(block, dict)
        }
        result["actions_sha256"] = hashlib.sha256(
            json.dumps(actions, sort_keys=True, default=repr).encode()
        ).hexdigest()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", type=Path, default=Path(__file__).resolve().parents[2] / ".env")
    parser.add_argument("--embodiment", choices=("quanta_x1_pro/gripper-g", "quanta_x1_pro/gripper-h"),
                        default="quanta_x1_pro/gripper-g")
    args = parser.parse_args()
    config = dotenv_values(args.env, encoding="utf-8-sig", interpolate=False)
    address = config.get("WALLX_MODEL_ADDRESS") or ""
    key = config.get("WALLX_API_KEY") or ""
    endpoint = urlsplit(address)
    if endpoint.scheme != "wss" or not endpoint.hostname or endpoint.username is not None or not key:
        parser.error("The env file must provide a wss WALLX_MODEL_ADDRESS and a WALLX_API_KEY.")

    def report(value):
        line = json.dumps(value, ensure_ascii=True, default=repr)
        for secret in (key, address, endpoint.query):
            if secret:
                line = line.replace(secret, "<redacted>")
        print(line, flush=True)

    base = test_payload(args.embodiment)
    for mode in (None, False, True, False, True):
        payload = base if mode is None else dict(base, use_agent=mode)
        result = {"use_agent": "omitted" if mode is None else mode}
        phase = "connect"
        try:
            with connect(address, additional_headers={"Authorization": "Bearer " + key},
                         open_timeout=12, close_timeout=2, max_size=8 * 1024 * 1024) as ws:
                phase = "metadata"
                metadata = msgpack.unpackb(ws.recv(timeout=12), raw=False)
                if not isinstance(metadata, dict):
                    raise ValueError("Unexpected metadata type")
                result["metadata_fields"] = sorted(metadata)
                phase = "inference"
                started = time.monotonic()
                ws.send(msgpack.packb(payload, use_bin_type=True))
                reply = msgpack.unpackb(ws.recv(timeout=50), raw=False)
                result["elapsed_s"] = round(time.monotonic() - started, 3)
                result.update(summarize(reply))
        except (WebSocketException, OSError, ValueError) as error:
            result.update(phase=phase, failure=type(error).__name__)
            if isinstance(error, InvalidStatus):
                result["http_status"] = error.response.status_code
            report(result)
            if phase != "inference":
                return 1
            continue
        report(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
