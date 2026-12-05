"""Device-owned capability declarations; no new nodes, RPCs or scheduler.

Dependencies describe implementation requirements, not instructions to invoke RPCs.
Resources are explicit arbiter keys, not inferred from the device hierarchy.
"""
from copy import deepcopy
import hashlib
import json

import grpc

from .model import RapError, capability_key, dictionary


def binding_digest(capability):
    """Instance binding pin, separate from the shared contract content digest."""
    dependencies = sorted(
        (dictionary(d) for d in capability.dependencies),
        key=lambda d: (d['target']['instance_id'], d['target']['capability']),
    )
    document = {
        "identity": dictionary(capability.identity),
        "definition": dictionary(capability.definition),
        "dependencies": dependencies,
        "dependencies_complete": capability.dependencies_complete,
        "resources": sorted(capability.resources),
        "contract": dictionary(capability.contract),
        "parameters": dictionary(capability.parameters),
        "binding": dictionary(capability.binding),
    }
    encoded = json.dumps(document, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, allow_nan=False).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def register_capabilities(devices, capabilities, *, resources=None, resolve_bindings=False):
    """Freeze declarations, validate local edges/resources and compute contract pins."""
    registered = {capability_key(c): deepcopy(c) for c in capabilities}
    if len(registered) != len(capabilities):
        raise ValueError("duplicate instance/capability pair")
    edges = {}
    for key, cap in registered.items():
        refs = []
        for dependency in cap.dependencies:
            target = dependency.target
            ref = capability_key(target)
            if not target.instance_id or not target.capability or ref not in registered:
                raise ValueError(f"{key}: unknown dependency {ref}")
            if not dependency.reason.strip():
                raise ValueError(f"{key}: dependency reason is required")
            refs.append(ref)
        if len(refs) != len(set(refs)):
            raise ValueError(f"{key}: duplicate dependency")
        edges[key] = refs
        if len(cap.resources) != len(set(cap.resources)):
            raise ValueError(f"{key}: duplicate resource")
        for resource in cap.resources:
            if not resource.strip() or resource not in (devices if resources is None else resources):
                raise ValueError(f"{key}: unknown resource {resource}")
        if cap.resources and cap.definition.access != "write":
            raise ValueError(f"{key}: read capabilities cannot claim control resources")

    visited, visiting = set(), set()

    def visit(key):
        if key in visiting:
            raise ValueError(f"capability dependency cycle: {key}")
        if key in visited:
            return
        visiting.add(key)
        for ref in edges[key]:
            visit(ref)
        cap = registered[key]
        if resolve_bindings:
            # Only the resolved catalogue may populate these fields. Adapter
            # supplied snapshots are never trusted as proof of a current edge.
            del cap.binding.dependencies[:]
            del cap.binding.resources[:]
            for dependency in sorted(cap.dependencies, key=lambda d: capability_key(d.target)):
                required = registered[capability_key(dependency.target)]
                if (dependency.HasField('expected_identity')
                        and dependency.expected_identity != required.identity):
                    raise ValueError(f'{key}: dependency identity mismatch: {capability_key(dependency.target)}')
                if (dependency.HasField('expected_contract')
                        and dependency.expected_contract != required.contract):
                    raise ValueError(f'{key}: dependency contract pin mismatch: {capability_key(dependency.target)}')
                cap.binding.dependencies.add(target=dependency.target, identity=required.identity,
                    contract=required.contract, binding_digest=required.binding_digest)
            for resource in sorted(cap.resources):
                cap.binding.resources.append(resources[resource])
        cap.binding_digest = binding_digest(cap)
        visiting.remove(key)
        visited.add(key)

    for key, cap in registered.items():
        visit(key)
    return registered


def validate_action_declarations(capabilities, targets):
    """Reject stale pins and overlapping writers within one synchronized batch.

    The existing Runtime-wide action/reset/stop guard remains authoritative across
    requests. Disjoint declarations do NOT opt the backend into parallel execution.
    """
    owners = {}
    for target in targets:
        key = capability_key(target)
        cap = capabilities[key]
        if target.HasField("expected_contract") and target.expected_contract != cap.contract:
            raise RapError(grpc.StatusCode.FAILED_PRECONDITION,
                           f"{key}: public contract pin mismatch")
        if target.expected_binding_digest and target.expected_binding_digest != cap.binding_digest:
            raise RapError(grpc.StatusCode.FAILED_PRECONDITION,
                           f"{key}: binding changed; refresh Describe before retrying")
        for resource in cap.resources:
            if resource in owners:
                raise RapError(grpc.StatusCode.INVALID_ARGUMENT,
                               f"resource {resource} has two batch writers: {owners[resource]} and {key}")
            owners[resource] = key


def device_view(description):
    """Group Describe capabilities as device attributes for clients and inspection."""
    devices = {d.instance_id: {**dictionary(d), "capabilities": {}} for d in description.devices}
    for cap in description.capabilities:
        value = dictionary(cap)
        value.pop("instance_id", None)
        value.pop("capability", None)
        devices[cap.instance_id]["capabilities"][cap.capability] = value
    return {"runtime_id": description.runtime_id, "devices": list(devices.values())}
