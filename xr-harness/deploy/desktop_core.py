"""Run the laptop's XR Brain and Cerebellum under the Windows operator console."""
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

import stack


def run_core(config, config_path, options, stop):
    env, specs = stack.core_spec(config, config_path, options)
    env['XR_VISION_BRIDGE_TOKEN'] = secrets.token_hex(32)
    children = []
    root = stack.state_root(config)
    try:
        for name, args, cwd in specs:
            if name == 'harness':
                deadline = time.monotonic() + 90
                while not stack.harness_dependency_ready(config):
                    if stop.wait(0.3):
                        return
                    if children[0].poll() is not None or time.monotonic() >= deadline:
                        raise RuntimeError(f'Cerebellum startup failed; see {root / "platform.log"}')
            if stop.is_set():
                return
            with (root / (name + '.log')).open('ab') as log:
                children.append(subprocess.Popen(
                    [str(value) for value in args], cwd=cwd, env=env,
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                ))
        ready = Request('http://127.0.0.1:18766/health',
                        headers={'Authorization': 'Bearer ' + options['XR_DESKTOP_TOKEN']})
        deadline = time.monotonic() + 90
        while not stop.is_set():
            if any(child.poll() is not None for child in children) or time.monotonic() >= deadline:
                raise RuntimeError(f'XR Brain startup failed; see {root / "harness.log"}')
            try:
                with urlopen(ready, timeout=1) as response:
                    if json.load(response).get('ready') is True:
                        break
            except (URLError, ValueError, TimeoutError):
                pass
            stop.wait(0.3)
        if stop.is_set():
            return
        stack.link(config)
        print('Desktop XR Harness is ready', flush=True)
        while not stop.wait(0.3):
            if any(child.poll() is not None for child in children):
                raise RuntimeError(f'A Harness service exited; see {root}')
    finally:
        for child in reversed(children):
            if child.poll() is None:
                child.terminate()
        for child in children:
            child.wait(timeout=10)


def main():
    values = json.loads(sys.stdin.buffer.readline(16385))
    options = {
        'XR_API_KEY': values['XR_API_KEY'],
        'XR_EX001_CLIENT_TOKEN': values['XR_EX001_CLIENT_TOKEN'],
        'XR_DESKTOP_TOKEN': values['XR_DESKTOP_TOKEN'],
        'XR_DESKTOP_MODEL': values['QWEN_VISION_MODEL'],
    }
    stop = threading.Event()

    def wait_for_parent():
        os.read(sys.stdin.fileno(), 1)
        stop.set()

    config_path = stack.ROOT / 'var' / 'desktop-windows' / 'site.json'
    config = stack.read(stack.ROOT / 'deploy' / 'site.example.json')
    config['dataRoot'] = 'var/desktop-windows/runtime'
    config['platform'].update(port=5106, python=sys.executable)
    config['harness'].update(profile='robot26-desktop', port=5108, mailPort=5157,
                             mailURL='http://127.0.0.1:5157/mail', fastFly=False)
    config['harness']['model'].update(baseURL=values['QWEN_BASE_URL'], id=values['QWEN_VISION_MODEL'])
    config['environment']['XR_EX001_CLIENT_URL'] = 'http://127.0.0.1:18767'
    stack.validate(config)
    stack.check_port(18766)
    receipt = stack.state_root(config) / 'built-sources.json'
    reusable = receipt.is_file() and stack.read(receipt) == stack.verify(allow_worktree=True)
    stack.prepare_core(config, config_path, reuse=reusable, overrides=options, allow_worktree=True)
    threading.Thread(target=wait_for_parent, daemon=True).start()
    run_core(config, config_path, options, stop)


if __name__ == '__main__':
    main()
