"""Run the Qwen connectivity test with a locally generated blue image."""

import json
import struct
from time import perf_counter
import zlib

from ..qwen_vision import MODEL, REASONING_EFFORT, LabeledImage, QwenError, QwenVision


def blue_test_image():
    size = 256

    def chunk(kind, data):
        payload = kind + data
        return struct.pack(">I", len(data)) + payload + struct.pack(">I", zlib.crc32(payload))

    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    rows = (b"\x00" + b"\x00\x00\xff" * size) * size
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def main():
    started = perf_counter()
    try:
        client = QwenVision.from_environment()
        print(f"测试 {MODEL} · reasoning_effort={REASONING_EFFORT} · 256×256 合成色块", flush=True)
        response = client.complete(
            'Name the dominant color in English. Return only a JSON object like {"color":"red"}.',
            images=(LabeledImage("合成测试图", "image/png", blue_test_image()),),
        )
        if response.has_reasoning:
            raise QwenError("服务返回了思考内容或思考 token，请核对网关是否接受 reasoning_effort=none。")
        try:
            text = response.text
            if text.startswith("```") and text.endswith("```"):
                text = text.split("\n", 1)[1].rsplit("```", 1)[0]
            color = json.loads(text)["color"].strip().lower()
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            raise QwenError("合成图测试的回答不是预期的颜色 JSON。") from None
        if color not in ("blue", "pure blue", "bright blue", "solid blue"):
            raise QwenError("模型已响应，但未正确识别蓝色色块。")
    except QwenError as error:
        print(f"测试失败 · 耗时 {perf_counter() - started:.2f} 秒 · {error}", flush=True)
        return 1
    print(f"测试通过 · 请求耗时 {response.elapsed_seconds:.2f} 秒 · 识别为蓝色 · 无思考输出", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
