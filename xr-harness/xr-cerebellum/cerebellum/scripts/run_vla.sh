#!/usr/bin/env bash
# Submit a task through the same cerebellum HTTP path used by the brain and WebUI.
# Usage: run_vla.sh "<instruction>" [cycles=50]
set -euo pipefail

INSTRUCTION="${1:?usage: run_vla.sh \"<instruction>\" [cycles]}"
CYCLES="${2:-50}"
# 端口归一（2026-10）：裸跑/容器统一 5006。默认对齐容器形态（自签 https）；
# 本机裸跑（无证书回落 http）显式覆盖 CEREBELLUM_URL=http://127.0.0.1:5006。
CEREBELLUM_URL="${CEREBELLUM_URL:-https://127.0.0.1:5006}"

python3 - "$INSTRUCTION" "$CYCLES" "$CEREBELLUM_URL" <<'PY'
import json
import ssl
import sys
import urllib.request

instruction, cycles, base_url = sys.argv[1], int(sys.argv[2]), sys.argv[3].rstrip("/")
request = urllib.request.Request(
    f"{base_url}/run",
    data=json.dumps({"instruction": instruction, "cycles": cycles}).encode("utf-8"),
    headers={"Content-Type": "application/json"},
    method="POST",
)
# 平台主端口现在是自签证书的 https——脚本级调用等价于 curl -k。
context = ssl._create_unverified_context() if base_url.startswith("https:") else None
with urllib.request.urlopen(request, timeout=30.0, context=context) as response:
    print(response.read().decode("utf-8"))
PY
