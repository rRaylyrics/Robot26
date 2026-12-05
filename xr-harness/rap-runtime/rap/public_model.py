"""Public hardware identities, contract catalogue and typed structural relations."""
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
import os

from .contracts import Catalogue, declare, digest
from .catalogue import load_registry
from .model import capability_key, dictionary
from .protocol import rap_pb2 as pb


def identity(scope, local_id):
    return pb.Identity(scope=scope, local_id=local_id)


def identity_key(ref):
    if not ref.scope or not ref.local_id:
        raise ValueError('identity requires persistent scope and local_id')
    return ref.scope, ref.local_id


@lru_cache(maxsize=1)
def source_revision():
    if os.environ.get('RAP_REVISION'):
        return os.environ['RAP_REVISION']
    root = Path(__file__).parent
    return digest({str(p.relative_to(root)): p.read_text() for p in sorted(root.rglob('*.py'))})


class PublicModel:
    def __init__(self, scope, devices, bindings, *, sources=(), registry=None):
        if not scope:
            raise ValueError('identity scope is required')
        self.scope, self.catalogue = scope, Catalogue()
        self.registry = registry if registry is not None else load_registry()
        self.relations, self.frames, self.transforms = [], [], []
        self.resources = {}
        device_map = {d.instance_id: d for d in devices}
        self.devices = device_map
        for device in devices:
            if not device.HasField('identity'):
                device.identity.CopyFrom(identity(scope, device.instance_id))
        refs = [identity_key(d.identity) for d in devices]
        if len(refs) != len(set(refs)):
            raise ValueError('duplicate device origin identity')
        for device in devices:
            if device.parent_id:
                parent = device_map[device.parent_id]
                self.relations.append(pb.Relation(
                    kind='member_of' if parent.type in ('group', 'camera_group') else 'part_of',
                    child=device.identity, parent=parent.identity))
        # Default per-device arbiter resources preserve native executor semantics.
        # Additional named resources need not be hardware nodes.
        for device in devices:
            self.resources[device.instance_id] = pb.ControlResource(
                identity=identity(device.identity.scope, 'resource/' + device.identity.local_id),
                key=device.instance_id, authority=scope, sharing='exclusive')
        for source in sources:
            for body in getattr(source, 'contracts', ()):
                self.catalogue.add(body)
            for resource in getattr(source, 'resources', ()):
                if resource.key in self.resources:
                    raise ValueError('duplicate resource key')
                self.resources[resource.key] = deepcopy(resource)
        for binding in bindings.values():
            cap = binding.capability
            if not cap.binding.implementation:
                handler = binding.read or binding.write
                provider = (binding.provider if binding.provider is not None else
                            sources[0] if binding.motion else getattr(handler, '__self__', handler))
                cap.binding.implementation = type(provider).__module__ + '.' + type(provider).__qualname__
                cap.binding.revision = source_revision()
            owner = device_map[cap.instance_id].identity
            if not cap.HasField('identity'):
                cap.identity.CopyFrom(identity(owner.scope, owner.local_id + '/capability/' + cap.capability))
            if not cap.HasField('contract'):
                # Display labels are explicitly instance-specific, not semantic identity.
                params = {'label': ({'type': 'string'}, ['/summary'])} if cap.definition.summary else {}
                self.catalogue.add(declare(cap, params))
            self.catalogue.validate(cap)
        cap_refs = [identity_key(b.capability.identity) for b in bindings.values()]
        if len(cap_refs) != len(set(cap_refs)):
            raise ValueError('duplicate capability origin identity')
        self.capabilities = {capability_key(b.capability): b.capability for b in bindings.values()}
        for source in sources:
            describe = getattr(source, 'describe_structure', None)
            if describe:
                describe(self)
        for body in self.catalogue.contracts.values():
            self.registry.validate_usage(body)
        self.validate()

    def frame(self, name, owner, convention):
        ref = identity(self.scope, 'frame/' + name)
        if any(f.identity == ref for f in self.frames):
            raise ValueError('duplicate coordinate frame')
        self.frames.append(pb.CoordinateFrame(identity=ref, owner=self.devices[owner].identity,
                                             convention=convention, length_unit='m'))
        return ref

    def validate(self):
        entities = {identity_key(d.identity) for d in self.devices.values()}
        caps = {identity_key(c.identity) for c in self.capabilities.values()}
        frames = {identity_key(f.identity) for f in self.frames}
        for edge in self.relations:
            if edge.kind not in ('part_of', 'member_of', 'mounted_on'):
                raise ValueError('unknown structural relation')
            if identity_key(edge.parent) not in entities or identity_key(edge.child) not in entities:
                raise ValueError('relation references unknown entity')
        for frame in self.frames:
            if identity_key(frame.owner) not in entities:
                raise ValueError('coordinate frame has unknown owner')
        for transform in self.transforms:
            if identity_key(transform.parent_frame) not in frames or identity_key(transform.child_frame) not in frames:
                raise ValueError('transform references unknown frame')
            if transform.WhichOneof('source') is None:
                raise ValueError('transform requires a source')
            if transform.HasField('dynamic') and identity_key(transform.dynamic.capability) not in caps:
                raise ValueError('transform references unknown capability')
        resource_ids = [identity_key(r.identity) for r in self.resources.values()]
        if len(resource_ids) != len(set(resource_ids)):
            raise ValueError('duplicate resource identity')
        if any(not r.authority or r.sharing != 'exclusive' for r in self.resources.values()):
            raise ValueError('local control arbiter requires an authority and exclusive resources')

    def fields(self):
        return dict(contracts=list(self.catalogue.contracts.values()), relations=self.relations,
                    frames=self.frames, transforms=self.transforms, resources=list(self.resources.values()),
                    catalogue_entries=[e for uri, e in self.registry.entries.items()
                                       if uri in self.catalogue.contracts])
