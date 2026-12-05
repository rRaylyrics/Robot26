"""Read-only service discovery for the compact RAP tool surface."""
from concurrent.futures import ThreadPoolExecutor
import socket
from urllib.parse import urlsplit

from .policy import PolicyRegistry

EXTENSIONS = {
    'sam3': ('object_segment',),
    'pose': ('object_pose',),
    'grasp': ('grasp_estimate',),
    'collision': ('collision_check',),
    'plan': ('plan',),
    'vlm': ('vlm_query',),
    'vla': ('vla_infer',),
    'policy': ('policy_list', 'policy_get', 'policy_run'),
}
ALIASES = {'rap': 'robot', 'robocontrol': 'robot', 'object_pose': 'pose',
           'segmentation': 'sam3', 'policies': 'policy'}


def _model_endpoint(url, configured, timeout):
    if not configured:
        return {'configured': False, 'reachable': None, 'healthy': None,
                'available': False, 'status': 'not_configured', 'check': 'configuration'}
    parsed = urlsplit(url)
    if parsed.scheme not in {'http', 'https', 'ws', 'wss'} or not parsed.hostname:
        raise ValueError('model service requires an HTTP(S) or WS(S) endpoint')
    port = parsed.port or (443 if parsed.scheme in {'https', 'wss'} else 80)
    with socket.create_connection((parsed.hostname, port), timeout=timeout):
        pass
    # These clients have no defined readiness RPC. Do not invent a /health URL
    # or run billable inference just to probe availability.
    return {'configured': True, 'reachable': True, 'healthy': None, 'available': None,
            'status': 'unverified', 'check': 'tcp',
            'reason': 'TCP reachable; authentication and model readiness are not verified'}


def check_health(client, bridge, config, services, policy_names):
    requested = ['robot', *EXTENSIONS] if services is None else services
    names = list(dict.fromkeys(ALIASES.get(name, name) for name in requested))
    unknown = set(names) - {'robot', *EXTENSIONS}
    if unknown:
        raise ValueError(f'unknown health services: {sorted(unknown)}')

    def check(name):
        try:
            if name == 'robot':
                detail = client.health()
                return {'reachable': True, **detail, 'available': bool(detail['healthy']), 'check': 'rap_status'}
            if name in {'sam3', 'pose', 'grasp', 'collision'}:
                detail = bridge.health([name])[name]
                available = bool(detail.get('reachable') and detail.get('healthy'))
                for flag in ('model_loaded', 'move_group_ready'):
                    if flag in detail:
                        available = available and bool(detail[flag])
                return {**detail, 'available': available, 'check': 'grpc_health'}
            if name == 'policy':
                registry = PolicyRegistry(config.policy_dir)
                policies = [p['name'] for p in registry.list() if p['name'] in policy_names]
                return {'healthy': True, 'available': bool(policies), 'check': 'local_registry',
                        'policies': policies, 'reason': 'Registry validated; workflow input files are checked at execution'}
            url, configured = {
                'plan': (config.plan_base_url, bool(config.plan_base_url and config.plan_api_key)),
                'vlm': (config.vlm_base_url, bool(config.vlm_base_url and config.vlm_api_key and config.vlm_model)),
                'vla': (config.vla_uri, bool(config.vla_uri)),
            }[name]
            return _model_endpoint(url, configured, config.timeout_s)
        except Exception as exc:
            # Model URLs may contain credentials; avoid reflecting them or arbitrary
            # remote exception bodies in the health response.
            return {'available': False, 'healthy': False, 'status': 'check_failed',
                    'error_type': type(exc).__name__,
                    'reason': 'Health check failed; verify service configuration and connectivity'}

    with ThreadPoolExecutor(max_workers=max(1, len(names))) as pool:
        result = dict(zip(names, pool.map(check, names)))
    enabled = set(config.rap_extra_tools) | {'vla_infer'}
    if not config.rap_vla_enabled:
        enabled -= {'vla_infer', 'run_vla', 'robot_get_proposal'}
    result['extensions'] = {
        tool: {'service': service, 'enabled': tool in enabled,
               'available': result.get(service, {}).get('available'),
               'checked': service in result,
               'enable_in': 'mcp.rap_extra_tools' if tool not in enabled else None}
        for service, tools in EXTENSIONS.items() for tool in tools
    }
    return result
