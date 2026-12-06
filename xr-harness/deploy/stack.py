#!/usr/bin/env python3
"""Deploy the XR Harness core and RAP Runtime."""
import argparse
import getpass
import hashlib
import http.cookiejar
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
import zipfile

ROOT = Path(__file__).resolve().parents[1]
COMPONENTS = ('xr-brain', 'xr-cerebellum', 'rap-runtime')


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def write(path, value, private=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    with temporary.open('w', encoding='utf-8') as stream:
        if private:
            os.chmod(temporary, 0o600)
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
    temporary.replace(path)


def run(args, cwd=None, env=None):
    # Configuration values are argv entries, never shell fragments.
    subprocess.run([str(a) for a in args], cwd=cwd, env=env, check=True, stdin=subprocess.DEVNULL)


def output(args, cwd=None, env=None):
    return subprocess.check_output([str(a) for a in args], cwd=cwd, env=env,
                                   stdin=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                   text=True, timeout=30).strip()


def sources():
    return {name: ROOT / name for name in COMPONENTS}


def rap_package_root(checkout):
    for path in (Path(checkout) / 'rap', Path(checkout) / 'src/rap'):
        if (path / '__init__.py').is_file():
            return path
    raise ValueError('RAP package not found in the checkout')


def verify(*, allow_worktree=False):
    """Find the component source trees in the current XR Harness checkout."""
    entries = {}
    for line in output(['git', 'ls-tree', 'HEAD', '--', *COMPONENTS], ROOT).splitlines():
        metadata, name = line.split('\t', 1)
        _, kind, revision = metadata.split()
        if kind == 'tree':
            entries[name] = revision
    components = sources()
    for name, path in components.items():
        if name not in entries or not path.is_dir():
            raise ValueError(f'{name}: expected a source directory tracked by XR Harness')
    result = {name: dict(revision=entries[name], path=str(path))
              for name, path in components.items()}
    if allow_worktree:
        def git_bytes(*args):
            return subprocess.check_output(['git', *args], cwd=ROOT, stdin=subprocess.DEVNULL,
                                           stderr=subprocess.PIPE, timeout=30)

        tracked = git_bytes('diff', '--binary', '--no-ext-diff', 'HEAD', '--', *COMPONENTS)
        untracked = git_bytes('ls-files', '-z', '--others', '--exclude-standard', '--', *COMPONENTS)
        if tracked or untracked:
            digest = hashlib.sha256(tracked)
            for name in untracked.decode('utf-8').split('\0'):
                if name:
                    path = ROOT / name
                    digest.update(name.encode('utf-8') + b'\0')
                    digest.update(hashlib.sha256(path.read_bytes()).digest())
            result['worktree_sha256'] = digest.hexdigest()
        return result
    clean = subprocess.run(['git', 'diff', '--quiet', 'HEAD', '--', *COMPONENTS],
                           cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    if clean.returncode == 1:
        raise ValueError('Commit tracked component source changes before deploying')
    clean.check_returncode()
    return result


def validate(c, *, role="core"):
    if c.get('schema') != 1:
        raise ValueError('site schema must be 1')
    for section in ('platform', 'harness', 'rap'):
        if not isinstance(c.get(section), dict):
            raise ValueError(f'missing {section} configuration')
    for section in ('platform', 'harness'):
        port = c[section].get('port')
        if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
            raise ValueError(f'invalid {section} port')
    if c['platform']['port'] == c['harness']['port']:
        raise ValueError('platform and harness must use different ports')
    debug_port = c['platform'].get('rapDebugPort')
    if debug_port is not None and (type(debug_port) is not int or not 0 < debug_port < 65536
            or debug_port in (c['platform']['port'], c['harness']['port'], c['harness'].get('mailPort'))):
        raise ValueError('platform.rapDebugPort must be a separate local listener port')
    if not re.fullmatch(r'[a-zA-Z0-9_-]+', c['harness'].get('profile', '')):
        raise ValueError('invalid harness profile')
    rap = c['rap']
    if rap.get('address'):
        if not rap.get('id'):
            raise ValueError('A configured RAP address requires a stable machine id')
    elif role in ('rap', 'all') or rap.get('select') or rap.get('master') or rap.get('sameMachineMaster'):
        raise ValueError('A RAP address and stable machine id are required to deploy or select RAP')
    return c


def configure(path):
    if path.exists():
        raise ValueError(f'{path} exists; edit it or choose --config for another site')
    c = read(ROOT / 'deploy/site.example.json')
    def ask(text, default):
        return input(f'{text} [{default}]: ').strip() or default
    rap = c['rap']
    rap['address'] = ask('RAP host:port (empty = add a device later)', '')
    if rap['address']:
        rap['id'] = ask('Stable machine id', 'site-robot')
        rap['label'] = rap['id']
        rap['sameMachineMaster'] = ask('Use this machine for both master and slave? y/N', 'n').lower() == 'y'
        if not rap['sameMachineMaster']:
            master = ask('Separate master RAP host:port (empty = no master)', '')
            if master:
                identity = ask('Separate master stable id', 'site-master')
                rap['master'] = dict(id=identity, address=master, label=identity)
    c['harness']['model']['baseURL'] = ask('Brain model API base URL', c['harness']['model']['baseURL'])
    c['harness']['model']['id'] = ask('Brain model id (must support images for fast startup)', c['harness']['model']['id'])
    c['platform']['vlaRegistry'] = ask('VLA registry JSON path (empty = observation/configuration only)', '')
    if c['platform']['vlaRegistry']:
        registry = read(Path(c['platform']['vlaRegistry']).expanduser())
        c['platform']['vlaBackend'] = ask('VLA backend id from that registry', registry.get('default', ''))
    c['platform']['watcher'] = ask('Watcher: human/agent/none (other configured plugins also supported)', 'human')
    validate(c)
    secret = getpass.getpass('Brain API key (empty = use XR_API_KEY environment): ')
    write(path, c, private=True)
    if secret:
        write(path.parent / 'secrets.json', {'XR_API_KEY': secret}, private=True)
    print(f'Configuration written: {path}; next: ./xr-harness install --config {path}')


def managed_model(c):
    model = c['harness'].get('model') or {}
    url = model.get('baseURL')
    name = model.get('id')
    if bool(url) != bool(name):
        raise ValueError('Provide both harness.model.baseURL and harness.model.id, or leave both empty')
    return model if url else None


def configure_ex001(path, *, model_url, model_id, client_url):
    """Create the laptop Brain profile for the robot-side EX001 Client."""
    if path.exists():
        raise ValueError(f'{path} already exists; edit it or choose another --config')
    if not model_url or not model_id or not model_id.strip():
        raise ValueError('Set --model-url and --model-id for an image-capable model')
    endpoint = urlsplit(model_url)
    if endpoint.scheme not in ('http', 'https') or not endpoint.hostname or endpoint.username is not None:
        raise ValueError('--model-url must be an HTTP(S) model endpoint without credentials')
    bridge = urlsplit(client_url)
    if (bridge.scheme != 'http' or bridge.hostname not in ('127.0.0.1', 'localhost', '::1')
            or not bridge.port or bridge.username is not None or bridge.path not in ('', '/')
            or bridge.query or bridge.fragment):
        raise ValueError('--client-url must be a loopback HTTP origin with an explicit port')
    c = read(ROOT / 'deploy/site.example.json')
    c['dataRoot'] = 'var/robot26-folding'
    c['harness'].update(profile='robot26-folding', fastFly=False)
    c['harness']['model'].update(baseURL=model_url, id=model_id)
    c['environment']['XR_EX001_CLIENT_URL'] = client_url.rstrip('/')
    validate(c)
    write(path, c, private=True)
    print(f'Created folding site {path}. Supply XR_API_KEY and XR_EX001_CLIENT_TOKEN on the laptop.')


def environment(c, cfg, overrides=None):
    env = os.environ.copy()
    secret = cfg.parent / 'secrets.json'
    if secret.exists():
        values = read(secret)
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in values.items()):
            raise ValueError('secrets.json must map environment names to strings')
        env.update(values)
    env.update(c.get('environment', {}))
    env.update(overrides or {})
    return env


def state_root(c):
    path = Path(c['dataRoot']).expanduser()
    return (path if path.is_absolute() else ROOT / path).resolve()


def node_is_supported():
    if not shutil.which('node'):
        return False
    version = output(['node', '-p', 'process.versions.node']).split('.')
    return tuple(map(int, version[:2])) >= (24, 9)


def request(url, body=None, timeout=15):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            value = json.load(response)
    except urllib.error.HTTPError as exc:
        # Do not dump model config, tokens or arbitrary response bodies.
        raise ValueError(f'{req.get_method()} {req.host}{req.selector}: HTTP {exc.code}') from exc
    if value.get('ok') is False:
        raise ValueError(f'API rejected {req.selector}: {value.get("error", "unspecified error")}')
    return value


def platform_url(c):
    return c['platform'].get('url') or f'http://127.0.0.1:{c["platform"]["port"]}'


def link(c):
    base = platform_url(c) + '/cerebellum'
    rap = c['rap']
    select_rap = bool(rap.get('address') and rap.get('select', True))
    if rap.get('address'):
        request(base + '/system0/configure', dict(id=rap['id'], motion_addr=rap['address'],
                                                label=rap.get('label') or rap['id'], role='executor'))
        master = rap.get('master')
        if master:
            request(base + '/system0/configure', dict(id=master['id'], motion_addr=master['address'],
                                                    label=master.get('label') or master['id'], role='executor'))
        if select_rap:
            request(base + '/system0', {'system0': rap['id']})
            request(base + '/system0', {'system0': rap['id'], 'slave': {'system0': rap['id']},
                                       'master': {'system0': rap['id'] if rap.get('sameMachineMaster')
                                                  else master['id'] if master else None}})
    settings = {'watcher_scheme': c['platform']['watcher']}
    if c['platform'].get('vlaRegistry'):
        settings['vla_backend'] = vla_backend(c)
    request(base + '/api/v1/config', settings)
    if settings.get('vla_backend') and select_rap:
        system = request(base + '/system0')
        if settings['vla_backend'] not in system.get('vla_compatible_ids', []):
            raise ValueError('Configured VLA does not match this RAP declaration; inspect platform vla_compatibility before execution')
    response = request(base + '/mcp', {'jsonrpc': '2.0', 'id': 'xr-harness-link', 'method': 'tools/call',
        'params': {'name': 'platform', 'arguments': {'op': 'control', 'params': {
            'domain': 'ops', 'operation': 'mail_subscribe',
            'payload': {'url': c['harness']['mailURL'], 'name': 'xr-harness harness'}}}}})
    if response.get('error') or response.get('result', {}).get('isError'):
        raise ValueError('Platform rejected mailbox subscription; inspect the platform ops interface')
    for item in response.get('result', {}).get('content', []):
        if item.get('type') == 'text':
            try:
                value = json.loads(item['text'])
            except (ValueError, KeyError):
                continue
            nested = value.get('value') if isinstance(value, dict) else None
            if isinstance(value, dict) and (value.get('ok') is False or isinstance(nested, dict) and nested.get('ok') is False):
                raise ValueError('Platform rejected mailbox subscription')
    print('Watcher, model and Brain mailbox settings applied')
    if rap.get('address'):
        print('Configured RAP connection registered')


def check_port(port, host='127.0.0.1'):
    try:
        with socket.create_connection((host, port), timeout=1):
            pass
    except OSError:
        return
    raise ValueError(f'port {port} on {host} is occupied; configure another port or stop its known owner')


def rap_health_endpoint(bind):
    """Return the host, port and gRPC dial target for a RAP listen address."""
    listener = urlsplit('//' + bind)
    host, port = listener.hostname, listener.port
    if not host or not port or listener.username is not None or listener.path or listener.query or listener.fragment:
        raise ValueError('rap.deployment.bind must be a host:port listen address')
    host = {'0.0.0.0': '127.0.0.1', '::': '::1'}.get(host, host)
    address = f'[{host}]' if ':' in host else host
    return host, port, f'{address}:{port}'


def vla_backend(c):
    registry = read(Path(c['platform']['vlaRegistry']).expanduser().resolve())
    if not isinstance(registry, dict) or not isinstance(registry.get('backends'), list):
        raise ValueError('VLA registry must contain a backends list; use a validated native model profile')
    selected = c['platform'].get('vlaBackend') or registry.get('default')
    if not selected or selected not in {backend.get('id') for backend in registry['backends']}:
        raise ValueError('Set platform.vlaBackend or a valid default in the provided VLA registry')
    return selected


def platform_python(root):
    return root / ('platform-venv/Scripts/python.exe' if os.name == 'nt' else 'platform-venv/bin/python')


def core_spec(c, cfg, overrides=None):
    src = sources()
    root = state_root(c)
    env = environment(c, cfg, overrides)
    env.setdefault('DSH_TELEMETRY_MODE', 'DISABLED')
    env.update(DSH_HOME=str(root / 'harness'), XR_CEREBELLUM_URL=platform_url(c),
               CEREBELLUM_DATA_ROOT=str(root / 'platform'), CEREBELLUM_SELF_URL=platform_url(c),
               TLS_CERT=str(root / 'no-tls-cert'), TLS_KEY=str(root / 'no-tls-key'),
               PYTHONUNBUFFERED='1', PYTHONPATH=str(src['xr-cerebellum'] / 'cerebellum'))
    # Browser restart exits only the managed platform child; supervise relaunches it.
    env['CEREBELLUM_SUPERVISED_RESTART'] = '1'
    provider_dir = root / 'platform/device_providers'
    if provider_dir.is_dir():
        env.setdefault('CEREBELLUM_DEVICE_PROVIDERS_DIR', str(provider_dir))
    env['CEREBELLUM_XRH_HARNESS_URL'] = f'http://127.0.0.1:{c["harness"]["port"]}'
    env['CEREBELLUM_XRH_LAUNCH_LOG'] = str(root / 'harness.log')
    origin = urlsplit(platform_url(c))
    if origin.scheme == 'http' and origin.hostname in ('127.0.0.1', 'localhost', '::1'):
        env['CEREBELLUM_XRH_PUBLIC_ORIGIN'] = platform_url(c).rstrip('/')
    if c['platform'].get('vlaRegistry'):
        env['VLA_BACKENDS_PATH'] = str(Path(c['platform']['vlaRegistry']).expanduser().resolve())
        env['VLA_BACKEND'] = vla_backend(c)
    platform = [platform_python(root), '-m', 'client', 'serve', '--host', c['platform']['host'],
                '--port', str(c['platform']['port']), '--web-dist', src['xr-cerebellum'] / 'web/dist']
    harness = [shutil.which('node') or 'node', src['xr-brain'] / 'apps/cli/lib/bin.js', '--profile',
               c['harness']['profile'], '--no-open']
    specs = [('platform', platform, src['xr-cerebellum']), ('harness', harness, src['xr-brain'])]
    debug_port = c['platform'].get('rapDebugPort')
    if debug_port is not None:
        env['CEREBELLUM_RAP_DEBUG_URL'] = f'http://127.0.0.1:{debug_port}'
        debug = [platform_python(root), '-m', 'rap.debug.server',
                 '--host', '127.0.0.1', '--port', str(debug_port), '--data', root / 'rap-debug',
                 '--platform-url', platform_url(c)]
        specs.append(('rap-debug', debug, src['rap-runtime']))
    return env, specs


def check_harness_runtime(checkout):
    """Load the session consumer's native addon and verify real lock semantics."""
    node = shutil.which('node')
    if not node:
        raise ValueError('Node is required to check the Harness session runtime')
    try:
        result = subprocess.run([node, str(ROOT / 'deploy/check-harness-runtime.mjs'), str(checkout)],
                                cwd=checkout, capture_output=True, text=True, timeout=15)
    except subprocess.TimeoutExpired as exc:
        raise ValueError('Harness session runtime check timed out; inspect the native build') from exc
    if result.returncode:
        raise ValueError((result.stderr or result.stdout).strip() or 'Harness session runtime check failed')
    report = json.loads(result.stdout)
    if report.get('ok') is not True:
        raise ValueError('Harness session runtime did not pass its native lock check')
    return report


def pnpm_command():
    if os.name != 'nt':
        if shutil.which('pnpm'):
            return ['pnpm']
    elif node := shutil.which('node'):
        corepack_launcher = shutil.which('corepack')
        managed_paths = [Path(node).parent]
        if corepack_launcher:
            managed_paths.append(Path(corepack_launcher).parent)
        for directory in managed_paths:
            corepack = directory / 'node_modules/corepack/dist/corepack.js'
            if corepack.is_file():
                return [node, corepack, 'pnpm']
    raise ValueError('Install pnpm (on Windows use Corepack from the Node.js installation)')


def prepare_core(c, cfg, reuse=False, overrides=None, *, allow_worktree=False):
    source_trees = verify(allow_worktree=allow_worktree)
    model = managed_model(c)
    if model and not environment(c, cfg, overrides).get('XR_API_KEY'):
        raise ValueError('The configured Brain model requires XR_API_KEY or a private secrets.json entry')
    if c['platform'].get('vlaRegistry'):
        vla_backend(c)
    root = state_root(c)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    for port in (c['platform']['port'], c['harness']['port'], c['harness']['mailPort']):
        check_port(port)
    src = sources()
    if not reuse:
        if not node_is_supported():
            raise ValueError('Install Node >=24.9; each component selects its own packageManager version')
        pnpm = pnpm_command()
        build_env = dict(os.environ, CI='true', COREPACK_ENABLE_DOWNLOAD_PROMPT='0')
        # The upstream lifecycle installer leaves developer Git hooks out of CI builds.
        run([*pnpm, 'install', '--frozen-lockfile'], src['xr-brain'], build_env)
        run([*pnpm, 'run', 'build'], src['xr-brain'], build_env)
        web = src['xr-cerebellum'] / 'web'
        run([*pnpm, 'install', '--frozen-lockfile'], web, build_env)
        run([*pnpm, 'build'], web, build_env)
    for path in (src['xr-brain'] / 'apps/cli/lib/bin.js',
                 src['xr-brain'] / 'apps/web/dist/index.html',
                 src['xr-cerebellum'] / 'web/dist/index.html'):
        if not path.is_file():
            raise ValueError(f'missing build artifact: {path}')
    check_harness_runtime(src['xr-brain'])
    python = c['platform'].get('python', 'python3.12')
    run([python, '-c', 'import sys; assert sys.version_info >= (3,12), "Python >=3.12 is required"'])
    if not platform_python(root).exists():
        run([python, '-m', 'venv', root / 'platform-venv'])
    run([platform_python(root), '-m', 'pip', 'install', '-r',
         src['xr-cerebellum'] / 'requirements-platform.txt'])
    env, _ = core_spec(c, cfg, overrides)
    run(['node', 'contrib/xr-agent-plugin/install.mjs', c['harness']['profile']], src['xr-brain'], env)
    patch = root / 'harness/profiles' / c['harness']['profile'] / 'cordis.patch.yml'
    rows = [dict(id='webserver', config=dict(host=c['harness']['host'], port=c['harness']['port'])),
        dict(id='xr-cerebellum', config=dict(cerebellumUrl=platform_url(c))),
        dict(id='xr-mail', config=dict(mailHost=c['harness']['mailHost'], mailPort=c['harness']['mailPort'],
                                     brainUrl=c['harness']['mailURL'])),
        dict(id='xr-fast-fly', config=dict(enabled=c['harness']['fastFly'])),
        dict(id='xr-preset', config=dict(taskPlanningSkill=c['harness']['taskPlanningSkill']))]
    if model:
        provider = model.get('provider', 'xr')
        default_model = dict(provider=provider, model=model['id'])
        if model.get('reasoningEfforts') and model.get('reasoningEffort'):
            default_model['reasoningEffort'] = model['reasoningEffort']
        rows += [
            dict(id='agent-default-model', config=default_model),
            dict(id='llm-pi-ai', config=dict(providers={provider: dict(displayName='XR model',
                apiKeyEnv='XR_API_KEY', api='openai-completions', baseURL=model['baseURL'],
                models=[dict(id=model['id'], name=model['id'], input=model['input'],
                    contextWindow=model['contextWindow'], reasoningEfforts=model['reasoningEfforts'],
                    compat=model.get('compat', {}))])})),
        ]
    write(patch, rows, private=True)  # JSON is valid YAML 1.2; preserves the key "off".
    write(root / 'built-sources.json', source_trees)


def rap_wheel_manifest(wheel, revision):
    """Hash the RAP files actually shipped, excluding source-only tests and metadata."""
    with zipfile.ZipFile(wheel) as archive:
        files = {name.removeprefix('rap/'): hashlib.sha256(archive.read(name)).hexdigest()
                 for name in archive.namelist() if name.startswith('rap/') and not name.endswith('/')}
    if not files:
        raise ValueError('wheel contains no RAP package files')
    return {'revision': revision, 'files': files}


def install_rap(c):
    source_trees = verify()
    spec = c['rap']['deployment']
    if not spec.get('baseImage'):
        raise ValueError('rap.deployment.baseImage is required: use a verified simulator base image (prefer an image digest)')
    health_host, port, health_address = rap_health_endpoint(spec['bind'])
    check_port(port, health_host)
    if subprocess.run(['docker', 'container', 'inspect', spec['container']], stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL).returncode == 0:
        raise ValueError('RAP container already exists; inspect ownership and preserve rollback before replacing it')
    sha = source_trees['rap-runtime']['revision']
    root = state_root(c) / 'rap-build' / sha
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    archive = root / 'source.tar'
    run(['git', 'archive', '--format=tar', '--prefix=source/', '--output', archive, sha], ROOT)
    with tempfile.TemporaryDirectory(prefix='source-build-', dir=root) as temporary:
        run(['tar', '-xf', archive, '-C', temporary])
        run([c['platform'].get('python', 'python3.12'), '-m', 'pip', 'wheel', '--no-deps', '.', '--wheel-dir', root],
            Path(temporary) / 'source')
    shutil.copy2(ROOT / 'deploy/RAP.Dockerfile', root / 'Dockerfile')
    shutil.copy2(ROOT / 'deploy/rap-entrypoint.sh', root / 'rap-entrypoint.sh')
    shutil.copy2(ROOT / 'deploy/probe_rap.py', root / 'probe_rap.py')
    shutil.copy2(ROOT / 'deploy/rap_health.py', root / 'rap_health.py')
    wheels = list(root.glob('rap_runtime-*.whl'))
    if len(wheels) != 1:
        raise ValueError('expected exactly one RAP wheel for the fixed source revision')
    write(root / 'source-manifest.json', rap_wheel_manifest(wheels[0], sha))
    tag = 'xr-harness/rap:' + sha
    if spec.get('baseImageId'):
        actual = output(['docker', 'image', 'inspect', '--format', '{{.Id}}', spec['baseImage']])
        if actual != spec['baseImageId']:
            raise ValueError('The local RAP base image changed; verify the image and update the site configuration')
    build = ['docker', 'build', '--build-arg', 'BASE_IMAGE=' + spec['baseImage'],
             '--build-arg', 'RAP_PYTHON=' + spec['python'], '--build-arg', 'RAP_REVISION=' + sha]
    run(build + ['-t', tag, root])
    # Never remove or replace an unknown container or competing actuator writer.
    args = ['docker', 'run', '-d', '--name', spec['container'], '--network', 'host', '--restart', 'unless-stopped']
    for mount in spec.get('mounts', []):
        args += ['-v', mount]
    for key, value in spec.get('environment', {}).items():
        args += ['-e', f'{key}={value}']
    args += ['-e', 'RAP_REVISION=' + sha,
             '-e', 'RAP_HEALTH_ADDRESS=' + health_address,
             '-e', 'RAP_HEALTH_ID=' + c['rap']['id']]
    args += [tag, spec['python'], '-m', 'rap.server', '--runtime-id', c['rap']['id'], '--bind', spec['bind']]
    args += spec['args']
    if spec.get('readOnly', True):
        args += ['--read-only']
    run(args)
    print('RAP Runtime installed. Next: doctor --role rap; physical acceptance is separate.')


def start(c, cfg):
    for port in (c['platform']['port'], c['harness']['port'], c['harness']['mailPort']):
        check_port(port)
    root = state_root(c)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / 'supervisor.log').open('ab') as log:
        process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'run', '--config', str(cfg)], cwd=ROOT,
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    write(root / 'supervisor.json', {'pid': process.pid, 'config': str(cfg)})
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise ValueError(f'stack supervisor exited; inspect {root}/supervisor.log')
        try:
            if request(platform_url(c) + '/healthz', timeout=1).get('ok'):
                with socket.create_connection(('127.0.0.1', c['harness']['port']), timeout=1):
                    break
        except (OSError, ValueError):
            pass
        time.sleep(.5)
    else:
        raise ValueError(f'stack readiness timed out; inspect {root}/platform.log and harness.log')
    link(c)


def harness_dependency_ready(c):
    """Start Harness only after the platform can serve its initial tool catalog."""
    try:
        if not request(platform_url(c) + '/healthz', timeout=1).get('ok'):
            return False
        catalog = request(platform_url(c) + '/mcp', {
            'jsonrpc': '2.0', 'id': 'xr-harness-startup', 'method': 'tools/list', 'params': {},
        }, timeout=1)
        return isinstance(catalog.get('result', {}).get('tools'), list)
    except (OSError, ValueError):
        return False


def supervise(c, cfg):
    source_trees = verify()
    built = state_root(c) / 'built-sources.json'
    if not built.exists() or read(built) != source_trees:
        raise ValueError('Installed artifacts differ from this source tree; run install before starting')
    check_harness_runtime(sources()['xr-brain'])
    env, specs = core_spec(c, cfg)
    env['XR_VISION_BRIDGE_TOKEN'] = os.urandom(32).hex()
    root = state_root(c)
    running = {}
    stopping = False
    def stop_signal(_signum, _frame):
        nonlocal stopping
        stopping = True
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stop_signal)
    try:
        while not stopping:
            for name, args, cwd in specs:
                child = running.get(name)
                if child is None or child.poll() is not None:
                    if name == 'harness' and not harness_dependency_ready(c):
                        continue
                    with (root / (name + '.log')).open('ab') as log:
                        running[name] = subprocess.Popen([str(v) for v in args], cwd=cwd, env=env,
                            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
            time.sleep(2)
    finally:
        for child in running.values():
            if child.poll() is None:
                child.terminate()
        for child in running.values():
            try:
                child.wait(timeout=20)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def stop(c, cfg):
    state = state_root(c) / 'supervisor.json'
    if not state.exists():
        raise ValueError('No owned supervisor record; refusing to stop another deployment')
    pid = read(state)['pid']
    command = output(['ps', '-p', str(pid), '-o', 'command='])
    tokens = shlex.split(command)
    scripts = [Path(token).resolve() for token in tokens if token.endswith('stack.py')]
    config_arg = tokens[tokens.index('--config') + 1] if '--config' in tokens else ''
    if Path(__file__).resolve() not in scripts or 'run' not in tokens or Path(config_arg).resolve() != cfg:
        raise ValueError('PID ownership changed; refusing to signal it')
    health = request(platform_url(c) + '/healthz', timeout=5)
    if health.get('busy') or health.get('teleop', {}).get('active') or health.get('zeroing', {}).get('active'):
        raise ValueError('Device is active; finish/reconcile the task before service maintenance')
    for manifest in (state_root(c) / 'platform/task_packages').glob('*/manifest.json'):
        if read(manifest).get('status') in ('recording', 'finalizing'):
            raise ValueError('Recording/finalization is active; finish it before service maintenance')
    os.kill(pid, signal.SIGTERM)
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            state.unlink(missing_ok=True)
            return
        time.sleep(.5)
    raise ValueError('Supervisor has not stopped; inspect logs rather than killing an unknown owner')


def doctor(c, cfg, role):
    report = {'sources': verify()}
    src = sources()
    env = environment(c, cfg)
    if role != 'rap':
        report['harness_runtime'] = check_harness_runtime(src['xr-brain'])
    rap = c['rap']
    if rap.get('address'):
        python = platform_python(state_root(c))
        if not python.exists():
            python = Path(rap['deployment']['python'])
        env['PYTHONPATH'] = str(rap_package_root(src['rap-runtime']).parent)
        probe_args = ['--address', rap['address']]
        if role != 'core':
            probe_args += ['--revision', report['sources']['rap-runtime']['revision']]
        if role == 'rap':
            command = ['docker', 'exec', rap['deployment']['container'], '/usr/local/bin/xr-harness-rap-entrypoint',
                       rap['deployment']['python'], '/usr/local/lib/xr-harness/probe_rap.py']
            report['rap'] = json.loads(output(command + probe_args))
        else:
            report['rap'] = json.loads(output([python, ROOT / 'deploy/probe_rap.py'] + probe_args, env=env))
    if role != 'rap':
        report['platform'] = request(platform_url(c) + '/healthz')
        system = request(platform_url(c) + '/cerebellum/system0')
        if rap.get('address') and rap.get('select', True) and (system.get('execution') != rap['id'] or system.get('selection_error')):
            raise ValueError('platform execution selection differs from site configuration')
        report['platform'] = {k: report['platform'].get(k) for k in ('ok', 'busy')}
        report['execution'] = system.get('execution')
        report['vla_configured'] = bool(c['platform'].get('vlaRegistry'))
        with socket.create_connection(('127.0.0.1', c['harness']['port']), timeout=3):
            report['harness_port'] = c['harness']['port']
        log = (state_root(c) / 'harness.log').read_text(errors='replace')
        tokens = re.findall(r'\?token=([A-Za-z0-9_-]+)', log)
        if not tokens:
            raise ValueError('Harness has no ready URL in its managed log')
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        url = f'http://127.0.0.1:{c["harness"]["port"]}'
        opener.open(url + '/?token=' + tokens[-1], timeout=5).read()
        method = 'session/modelCatalog'
        req = urllib.request.Request(url + '/api/' + method, headers={'Content-Type': 'application/json'},
            data=json.dumps({'type': 'client-request', 'rpcId': 'xr-harness-doctor', 'method': method,
                             'payload': {'args': {}}}).encode())
        catalog = json.load(opener.open(req, timeout=20))['result']['value']
        model = managed_model(c)
        if model:
            provider = model.get('provider', 'xr')
            if not any(group['id'] == provider and any(row['id'] == model['id'] for row in group['models'])
                       for group in catalog.get('groups', [])):
                raise ValueError('Configured model route did not activate')
        report['brain_model_route'] = catalog.get('default')
        report['brain_api_key_in_environment'] = bool(env.get('XR_API_KEY'))
        with socket.create_connection(('127.0.0.1', c['harness']['mailPort']), timeout=3):
            report['mailbox_listener'] = True
        proxy = platform_url(c) + '/xxrh'
        opener.open(proxy + '/?token=' + tokens[-1], timeout=5).read()
        req = urllib.request.Request(proxy + '/api/' + method, headers={
            'Content-Type': 'application/json', 'Origin': platform_url(c)}, data=req.data)
        forwarded = json.load(opener.open(req, timeout=20))['result']['value']
        if forwarded.get('default') != catalog.get('default'):
            raise ValueError('Platform /xxrh proxy does not reach this Harness model route')
        report['harness_proxy'] = True
        report['scope'] = ('source trees, platform health/selection and UI listener'
                           + (', RAP Describe/Read' if rap.get('address') else '')
                           + '; no motion/reset or model-quality acceptance')
    write(state_root(c) / 'last-doctor.json', report)
    print(json.dumps(report, ensure_ascii=False, indent=2))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['configure', 'configure-ex001', 'verify', 'install', 'start', 'stop', 'restart', 'run', 'link', 'doctor'])
    parser.add_argument('--model-url', help='OpenAI-compatible multimodal endpoint for configure-ex001')
    parser.add_argument('--model-id', help='Enabled image-capable model ID for configure-ex001')
    parser.add_argument('--client-url', default='http://127.0.0.1:8765',
                        help='Laptop loopback endpoint of ex001_ssh.py')
    parser.add_argument('--config', type=Path, default=ROOT / 'var/site.json')
    parser.add_argument('--role', choices=['core', 'rap', 'all'])
    parser.add_argument('--reuse-build', action='store_true', help='Use existing build artifacts for the current source trees')
    args = parser.parse_args(argv)
    role = args.role or 'core'
    if role != 'core' and args.command not in ('install', 'doctor', 'configure', 'verify'):
        raise ValueError('start/stop/restart/link/run manage core services only; manage an owned RAP container explicitly with Docker')
    cfg = args.config.expanduser().resolve()
    if args.command == 'configure-ex001':
        configure_ex001(cfg, model_url=args.model_url, model_id=args.model_id, client_url=args.client_url)
        return
    if args.command == 'configure':
        configure(cfg)
        return
    if args.command == 'verify':
        print(json.dumps(verify(), indent=2))
        return
    if not cfg.exists():
        raise ValueError(f'missing {cfg}; run ./xr-harness configure first (or copy deploy/site.example.json)')
    c = validate(read(cfg), role=role)
    if args.command == 'install':
        if role == 'all':
            for port in (c['platform']['port'], c['harness']['port'], c['harness']['mailPort']):
                check_port(port)
            if c['rap']['deployment'].get('readOnly', True) and c['rap'].get('select', True):
                raise ValueError('Read-only RAP cannot be selected as executor; first set rap.select=false for commissioning')
        if role in ('core', 'all'):
            prepare_core(c, cfg, args.reuse_build)
        if role in ('rap', 'all'):
            install_rap(c)
        if role in ('core', 'all'):
            start(c, cfg)
        doctor(c, cfg, role)
        if role != 'rap':
            print(f'Open XR Harness at {platform_url(c)}/')
    elif args.command in ('start', 'restart'):
        verify()
        if args.command == 'restart':
            stop(c, cfg)
        start(c, cfg)
    elif args.command == 'stop':
        stop(c, cfg)
    elif args.command == 'run':
        supervise(c, cfg)
    elif args.command == 'link':
        link(c)
    elif args.command == 'doctor':
        doctor(c, cfg, role)


if __name__ == '__main__':
    try:
        main()
    except subprocess.CalledProcessError as exc:
        print(f'xr-harness: subprocess failed (exit {exc.returncode}); inspect the preceding output and private service logs', file=sys.stderr)
        sys.exit(1)
    except (ValueError, OSError) as exc:
        print(f'xr-harness: {exc}', file=sys.stderr)
        sys.exit(1)
