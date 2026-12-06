"""Configure and start the desktop's XR Harness profile inside laptop Linux/WSL."""
import json
import sys
from pathlib import Path

import stack


def main():
    values = json.loads(sys.stdin.buffer.read(16385))
    config = stack.ROOT / "var" / "desktop" / "site.json"
    secrets = config.with_name("secrets.json")
    previous = stack.read(config) if config.exists() else None
    previous_secrets = stack.read(secrets) if secrets.exists() else None
    options = {
        "XR_API_KEY": values["XR_API_KEY"],
        "XR_EX001_CLIENT_TOKEN": values["XR_EX001_CLIENT_TOKEN"],
        "XR_DESKTOP_TOKEN": values["XR_DESKTOP_TOKEN"],
        "XR_DESKTOP_MODEL": values["QWEN_VISION_MODEL"],
    }
    selected = stack.read(stack.ROOT / "deploy" / "site.example.json")
    selected["dataRoot"] = "var/desktop/runtime"
    selected["platform"].update(port=5106)
    selected["harness"].update(profile="robot26-desktop", port=5108, mailPort=5157,
                               mailURL="http://127.0.0.1:5157/mail", fastFly=False)
    selected["harness"]["model"].update(baseURL=values["QWEN_BASE_URL"], id=values["QWEN_VISION_MODEL"])
    selected["environment"]["XR_EX001_CLIENT_URL"] = "http://127.0.0.1:18767"
    stack.validate(selected)
    try:
        healthy = stack.request(stack.platform_url(selected) + "/healthz", timeout=2).get("ok")
    except (ValueError, OSError):
        healthy = False
    sources = stack.verify()
    receipt = stack.state_root(selected) / "built-sources.json"
    reusable = receipt.is_file() and stack.read(receipt) == sources
    if healthy and reusable and previous == selected and previous_secrets == options:
        print("Desktop XR Harness is ready", flush=True)
        return
    if healthy:
        if previous is None:
            raise ValueError("A different service owns desktop port 5106")
        stack.stop(previous, config)
    stack.write(config, selected, private=True)
    stack.write(secrets, options, private=True)
    stack.prepare_core(selected, config, reuse=reusable)
    stack.start(selected, config)
    print("Desktop XR Harness is ready", flush=True)


if __name__ == "__main__":
    main()
