"""Offline catalogue checks and migration reports; never invokes a device.

Descriptions use protobuf JSON (snake_case or lowerCamelCase). Extra contract
files each contain one PublicContract. A migration report is not an executable
authorization, even when the effective declarations are identical.
"""
import argparse
import json
from pathlib import Path
import sys

from google.protobuf.json_format import ParseDict, ParseError
from jsonschema import ValidationError

from .catalogue import load_registry, plan_migration
from .contracts import Catalogue
from .declarations import binding_digest, register_capabilities
from .model import dictionary, validate_devices
from .protocol import rap_pb2 as pb
from .verification import assess


def read_message(path, message):
    return ParseDict(json.loads(path.read_text()), message)


def inspect_description(description, registry):
    catalogue = Catalogue()
    for body in description.contracts:
        catalogue.add(body)
        registry.validate_usage(body)
    seen, capabilities = set(), []
    for cap in description.capabilities:
        key = (cap.instance_id, cap.capability)
        if not all(key) or key in seen:
            raise ValueError('empty or duplicate capability route: ' + repr(key))
        seen.add(key)
        if cap.contract.uri not in catalogue.contracts:
            raise ValueError('missing contract body: ' + cap.contract.uri)
        catalogue.validate(cap)
        if cap.binding_digest != binding_digest(cap):
            raise ValueError('binding pin mismatch: ' + repr(key))
        capabilities.append(dict(instance_id=cap.instance_id, capability=cap.capability,
            contract=dictionary(cap.contract), binding_digest=cap.binding_digest,
            verification=dictionary(assess(cap, catalogue.contracts[cap.contract.uri]))))
    devices = validate_devices(description.devices, description.capabilities)
    resources = {r.key: r for r in description.resources}
    identities = {(r.identity.scope, r.identity.local_id) for r in description.resources}
    if (len(resources) != len(description.resources) or len(identities) != len(resources)
            or any(not r.key or not r.identity.scope or not r.identity.local_id
                   or not r.authority or r.sharing != 'exclusive' for r in resources.values())):
        raise ValueError('invalid or duplicate control resource declaration')
    resolved = register_capabilities(devices, description.capabilities, resources=resources, resolve_bindings=True)
    for cap in description.capabilities:
        current = resolved[cap.instance_id + '.' + cap.capability]
        if current.binding_digest != cap.binding_digest:
            raise ValueError('resolved dependency/resource graph mismatch: ' + cap.instance_id + '.' + cap.capability)
    return catalogue, capabilities


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest='command', required=True)
    check = subparsers.add_parser('check', help='Check catalogue history and optional Describe pins')
    check.add_argument('--previous', type=Path, help='Previously committed catalogue, for history checks')
    check.add_argument('--description', type=Path, help='Saved RAP Describe protobuf JSON')
    plan = subparsers.add_parser('plan', help='Produce a non-mutating migration assessment')
    plan.add_argument('--description', type=Path, required=True)
    plan.add_argument('--instance-id', required=True)
    plan.add_argument('--capability', required=True)
    plan.add_argument('--contract', type=Path, action='append', default=[],
                      help='Additional target PublicContract JSON; repeat for multiple contracts')
    plan.add_argument('--parameters', type=Path, help='Explicit replacement parameters JSON')
    for command in (check, plan):
        command.add_argument('--catalogue', type=Path, help='Defaults to bundled draft catalogue')
    args = parser.parse_args(argv)
    try:
        registry = load_registry(args.catalogue)
        if args.command == 'check' and args.previous:
            registry.validate_update(load_registry(args.previous))
        report = dict(status='valid_declarations', entries=len(registry.entries),
                      history_checked=bool(getattr(args, 'previous', None)),
                      scope='Structural checks only; no report authentication or physical conformance')
        if args.description:
            description = read_message(args.description, pb.Description())
            catalogue, capabilities = inspect_description(description, registry)
            report.update(runtime_id=description.runtime_id, contracts=len(catalogue.contracts),
                          capabilities=capabilities)
        if args.command == 'plan':
            selected = [c for c in description.capabilities
                        if c.instance_id == args.instance_id and c.capability == args.capability]
            if len(selected) != 1:
                raise ValueError('migration requires exactly one existing capability')
            for path in args.contract:
                catalogue.add(read_message(path, pb.PublicContract()))
            cap = selected[0]
            parameters = json.loads(args.parameters.read_text()) if args.parameters else None
            report = plan_migration(cap, catalogue.contracts[cap.contract.uri],
                                    catalogue.contracts, registry, parameters=parameters)
            report['applied'] = False
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
        # Every plan still needs review or fresh conformance; none authorizes use.
        return 3 if args.command == 'plan' else 0
    except (ValueError, TypeError, KeyError, OSError, ValidationError, ParseError) as exc:
        print(json.dumps(dict(status='invalid', error=str(exc)), ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
