"""Immutable System 1 MCP tool manifests, owned by the platform data root.

A profile is selected directly by MCP clients through the existing
``X-Tool-Profile`` header on the ordinary ``/mcp`` URL.  There is no Harness
adapter, no derived preset, and no external tool-manifest directory: an
explicit prepare resolves the current runtime/catalog, freezes that exact
manifest into ``<data root>/mcp_tool_profiles``, and returns its immutable
``system1-tools-<hash>`` identifier.  Every later request reads that manifest
by hash only; loading a manifest never writes or resolves a named pointer.

New manifests are version 2: the historical fine-grained ``groups`` remain the
internal authorization grants, while ``wire_names``/``specs`` project the
compact five-name wire surface with op enums derived from those grants.  Valid
version 1 files remain loadable and callable with their exact original names and
specs; no v1 file is rewritten.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import threading
from urllib.parse import urlsplit

import agent_tool_profiles as profiles
import mcp_wire

_LOCK = threading.RLock()
_ID_RE = re.compile(r'^system1-tools-[0-9a-f]{24}$')
_DIR_NAME = 'mcp_tool_profiles'
_MANIFEST_KEYS = frozenset({
    'version', 'selection', 'groups', 'wire_names', 'specs',
    'provider_schema_hashes', 'runtime', 'endpoint', 'omitted', 'sha256',
})
_SPEC_KEYS = frozenset({'name', 'description', 'inputSchema'})
_OMITTED_KEYS = frozenset({'id', 'name', 'reason'})
_HEX64_RE = re.compile(r'^[0-9a-f]{64}$')


def _root() -> Path:
    from data_sources.data_root import data_path
    return Path(data_path(_DIR_NAME))


def _manifest_content(manifest: dict) -> dict:
    return {key: value for key, value in manifest.items() if key != 'sha256'}


def _invalid() -> ValueError:
    return ValueError('Tool manifest is invalid')


def _string_or_none(value) -> bool:
    return value is None or isinstance(value, str)


def _validate(manifest) -> dict:
    """Validate the complete frozen shape without trusting any field.

    A malformed file must fail as one stable error instead of later raising
    ``KeyError``/``TypeError`` inside ``/mcp`` or silently widening a profile.
    Version 1 manifests keep their exact historical names/specs.  Version 2
    manifests keep the same ``groups`` as internal grants but advertise one
    independently projected compact wire tool per granted legacy tool.
    """
    if not isinstance(manifest, dict) or set(manifest) != _MANIFEST_KEYS:
        raise _invalid()
    version = manifest.get('version')
    if type(version) is not int or version not in {1, 2}:
        raise _invalid()

    groups = manifest.get('groups')
    if (not isinstance(groups, dict)
            or set(groups) != {'robot', 'platform'}):
        raise _invalid()
    grouped = set()
    for source in ('robot', 'platform'):
        names = groups[source]
        if (not isinstance(names, list)
                or any(not isinstance(name, str) or not name for name in names)
                or len(names) != len(set(names))):
            raise _invalid()
        if version == 2:
            universe = profiles.ROBOT_TOOLS if source == 'robot' else profiles.PLATFORM_TOOLS
            if any(name not in universe for name in names):
                raise _invalid()
        elif any(f'{source}:{name}' not in profiles.UNIVERSE for name in names):
            raise _invalid()
        grouped.update(names)

    wire = manifest.get('wire_names')
    if (not isinstance(wire, list)
            or any(not isinstance(name, str) or not name for name in wire)
            or len(wire) != len(set(wire))):
        raise _invalid()
    if version == 1:
        if set(wire) != grouped:
            raise _invalid()
    else:
        expected_wire = set(groups['robot']) | set(
            mcp_wire.wire_names_for_groups(groups))
        if set(wire) != expected_wire:
            raise _invalid()

    specs = manifest.get('specs')
    if not isinstance(specs, list):
        raise _invalid()
    spec_names = []
    for spec in specs:
        if not isinstance(spec, dict) or set(spec) != _SPEC_KEYS:
            raise _invalid()
        if (not isinstance(spec.get('name'), str) or not spec['name']
                or not isinstance(spec.get('description'), str)
                or not isinstance(spec.get('inputSchema'), dict)):
            raise _invalid()
        name = spec['name']
        if version == 1:
            if name not in profiles.TOOL_NAMES:
                raise _invalid()
        elif name in set(groups['robot']):
            if name not in profiles.ROBOT_TOOLS:
                raise _invalid()
        else:
            if name not in mcp_wire.WIRE_TOOL_NAMES:
                raise _invalid()
            # Op enums are derived from the original groups.  A schema that
            # widens them (or a pipeline child set) is rejected as tampering.
            if not mcp_wire.validate_spec(name, spec.get('inputSchema'), groups):
                raise _invalid()
        spec_names.append(name)
    if len(spec_names) != len(set(spec_names)) or set(spec_names) != set(wire):
        raise _invalid()

    selection = profiles.normalize(manifest.get('selection'))
    if selection is None:
        raise _invalid()
    expected = set(profiles.selected_ids(selection))
    grouped_ids = {f'{source}:{name}' for source in ('robot', 'platform')
                   for name in groups[source]}
    if not grouped_ids <= expected:
        raise _invalid()

    hashes = manifest.get('provider_schema_hashes')
    if not isinstance(hashes, dict) or set(hashes) != set(groups['robot']):
        raise _invalid()
    if any(not isinstance(value, str) or not _HEX64_RE.fullmatch(value)
           for value in hashes.values()):
        raise _invalid()

    if not _string_or_none(manifest.get('runtime')):
        raise _invalid()
    if not _string_or_none(manifest.get('endpoint')):
        raise _invalid()

    omitted = manifest.get('omitted')
    if not isinstance(omitted, list):
        raise _invalid()
    for item in omitted:
        if (not isinstance(item, dict) or set(item) != _OMITTED_KEYS
                or any(not isinstance(item.get(key), str) or not item[key]
                       for key in ('id', 'name', 'reason'))
                or item['id'] not in profiles.UNIVERSE):
            raise _invalid()

    digest = hashlib.sha256(json.dumps(
        _manifest_content(manifest), sort_keys=True,
        ensure_ascii=False).encode()).hexdigest()
    if manifest.get('sha256') != digest or not _HEX64_RE.fullmatch(digest):
        raise _invalid()
    return manifest


def _manifest_path(identifier: str) -> Path:
    if not _ID_RE.fullmatch(identifier):
        raise ValueError('Invalid tool profile ID')
    path = _root() / f'{identifier}.json'
    if path.is_symlink():
        raise ValueError('Tool profile cannot be read')
    return path


def _write_immutable(path: Path, payload: dict) -> None:
    """Create ``path`` exactly once; concurrent writers never replace it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if path.is_symlink():
        raise ValueError('Tool profile cannot be read')
    fd, temporary = tempfile.mkstemp(prefix='.tool-profile-', dir=str(path.parent))
    created = False
    try:
        with os.fdopen(fd, 'w') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            # Hard-link is an atomic create-if-absent on the same filesystem:
            # two concurrent preparations cannot make one overwrite the other.
            os.link(temporary, path)
            created = True
        except FileExistsError:
            try:
                current = path.read_text()
            except OSError:
                raise ValueError('Tool profile cannot be read') from None
            # The manifest hash already ignores JSON object key order. Runtime
            # protobuf maps may enumerate those keys differently after restart;
            # preserve the frozen bytes while applying the same comparison here.
            try:
                same_content = (
                    json.dumps(json.loads(current), sort_keys=True)
                    == json.dumps(payload, sort_keys=True)
                )
            except (TypeError, ValueError):
                same_content = False
            if not same_content:
                raise RuntimeError('Frozen tool profile changed after preparation')
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    if created:
        try:
            os.chmod(path, 0o444)
        except OSError:  # best effort on filesystems without POSIX modes
            pass


def _save(manifest: dict) -> str:
    manifest = _validate(manifest)
    identifier = 'system1-tools-' + manifest['sha256'][:24]
    _write_immutable(_manifest_path(identifier), manifest)
    return identifier


def _read(identifier: str) -> dict:
    path = _manifest_path(identifier)
    try:
        raw = path.read_text()
    except FileNotFoundError:
        raise ValueError('Tool profile not found') from None
    except OSError:
        raise ValueError('Tool profile cannot be read') from None
    try:
        manifest = json.loads(raw)
    except (TypeError, ValueError):
        raise _invalid() from None
    manifest = _validate(manifest)
    # The file name is a commitment to the content hash; a renamed or edited
    # manifest must fail instead of serving a different frozen allowlist.
    if 'system1-tools-' + manifest['sha256'][:24] != identifier:
        raise _invalid()
    return manifest


def ensure(selection=None) -> tuple[str, dict] | tuple[None, None]:
    """Freeze a selection and return ``(manifest_id, manifest)``.

    No selection is the ordinary unprofiled MCP surface, so it deliberately
    returns ``(None, None)`` instead of creating an empty or implicit profile.
    Named profiles are resolved against the *current* runtime on every explicit
    prepare; they are not pinned to a pointer written by the first use.
    """
    selection = profiles.normalize(selection)
    if selection is None:
        return None, None
    manifest = profiles.resolve(selection)
    with _LOCK:
        identifier = _save(manifest)
        return identifier, _read(identifier)


def load_manifest(identifier) -> dict:
    """Load an immutable manifest by its generated hash identifier.

    Headers and environment bindings carry only ``system1-tools-<hash>``.  A
    named profile must be prepared explicitly, and loading never writes or
    creates a named pointer, so an ``/mcp`` request cannot mutate the data
    root.  Anything path-like or unknown fails closed without touching disk.
    """
    if not isinstance(identifier, str):
        raise ValueError('Invalid tool profile ID')
    value = identifier.strip()
    if not value:
        raise ValueError('Invalid tool profile ID')
    if value in profiles.PROFILES or value in profiles.ALIASES:
        raise ValueError(
            'Named tool profiles cannot be loaded directly; prepare one and '
            'use its immutable system1-tools-<hash> identifier')
    if _ID_RE.fullmatch(value):
        return _read(value)
    if value.startswith('platform-tools-'):
        raise ValueError('Legacy Harness tool profile is not supported; use a System1 profile')
    raise ValueError('Invalid tool profile ID')


def _public_origin(value) -> str:
    """Return one canonical HTTP(S) origin, or ``''`` when absent.

    Only an explicit origin is accepted: no path, query, fragment, credentials
    or bind-address inference.  This is exactly what can be copied into an MCP
    client behind HTTPS/reverse-proxy deployments.
    """
    text = str(value or '').strip()
    if not text:
        return ''
    if any(ord(char) < 0x20 for char in text):
        raise ValueError('Invalid public origin')
    parts = urlsplit(text)
    try:
        port = parts.port
    except ValueError:
        raise ValueError('Invalid public origin') from None
    if (parts.scheme.lower() not in {'http', 'https'}
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query or parts.fragment
            or parts.path not in ('', '/')):
        raise ValueError('Invalid public origin')
    host = parts.hostname.lower()
    if ':' in host:
        host = f'[{host}]'
    netloc = f'{host}:{port}' if port is not None else host
    return f'{parts.scheme.lower()}://{netloc}'


def prepare(selection=None, *, base_url: str = '', public_origin: str = '') -> dict:
    """Return direct MCP connection info and persist the selected manifest.

    ``base_url``/``public_origin`` are the explicitly known UI/client public
    origin (browser origin or deployment URL).  The server bind address is
    never used.  Without one, the copied URL is the relative ``/mcp`` path.
    """
    normalized = profiles.normalize(selection)
    mcp_url = _mcp_url(base_url or public_origin)
    if normalized is None:
        return {
            'ok': True, 'selection': None, 'mcp_path': '/mcp',
            'mcp_url': mcp_url, 'header_name': 'X-Tool-Profile',
            'header_value': '', 'connection': {'url': mcp_url, 'headers': {}},
            'tools': [],
            'unprofiled_tools': list(mcp_wire.WIRE_TOOL_NAMES),
            'unprofiled_tool_ids': list(mcp_wire.UNPROFILED_TOOL_IDS),
            'manifest_sha256': '', 'manifest_id': '',
        }
    identifier, manifest = ensure(normalized)
    headers = {'X-Tool-Profile': identifier}
    # Client transport advice, not part of the immutable tool/permission manifest.
    # A remote MCP service cannot override its caller's request timeout.
    tool_timeout = None
    if manifest['groups']['robot']:
        import robot_tools
        tool_timeout = robot_tools.bridge().catalog().get('tool_call_timeout_ms')
    return {
        'ok': True, 'selection': normalized, 'mcp_path': '/mcp',
        'mcp_url': mcp_url, 'header_name': 'X-Tool-Profile',
        'header_value': identifier,
        'connection': {'url': mcp_url, 'headers': headers},
        'tool_call_timeout_ms': tool_timeout,
        'tools': list(manifest['wire_names']),
        # The no-header default is reported separately from the saved
        # fine-grained permission IDs so UI clients never confuse the two.
        'unprofiled_tools': list(mcp_wire.WIRE_TOOL_NAMES),
        'unprofiled_tool_ids': list(mcp_wire.UNPROFILED_TOOL_IDS),
        'manifest_sha256': manifest['sha256'], 'manifest_id': identifier,
    }


def _mcp_url(base_url: str = '') -> str:
    if base_url:
        # An explicitly supplied UI/client origin must be a valid origin; a
        # malformed one is a client error, not a reason to guess a bind address.
        return _public_origin(base_url).rstrip('/') + '/mcp'
    try:
        configured = _public_origin(os.environ.get('CEREBELLUM_SELF_URL', ''))
    except ValueError:
        # A stale env value must not be reflected into the copied URL; the
        # safe representation is the relative endpoint.
        configured = ''
    if configured:
        return configured.rstrip('/') + '/mcp'
    return '/mcp'
