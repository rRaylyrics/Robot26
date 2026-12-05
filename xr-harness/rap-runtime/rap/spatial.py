"""Resolve declared rigid transforms; no frame inference, ROS subscriptions or cache."""
from collections import deque
from copy import deepcopy
import time

from .adapters.common.pose import compose, inverse, from_matrix, matrix
from .model import dictionary, capability_key
from .protocol import rap_pb2 as pb

IDENTITY = [0,0,0,0,0,0,1]


def name(identity):
    if not identity.local_id.startswith('frame/'):
        raise ValueError('coordinate identity must use frame/<name>')
    return identity.local_id.removeprefix('frame/')


class TransformGraph:
    def __init__(self, model):
        self.frames = {name(f.identity) for f in model.frames}
        if len(self.frames) != len(model.frames):
            raise ValueError('frame names must be unique within this runtime')
        self.edges = deepcopy(model.transforms)
        self.targets = {(c.identity.scope,c.identity.local_id):pb.TargetRef(
            instance_id=c.instance_id,capability=c.capability) for c in model.capabilities.values()
            if c.definition.access == 'read'}
        self.adjacency = {f:[] for f in self.frames}
        # A declared edge is authoritative; contradictory/ambiguous cycles must
        # be corrected at registration, not chosen by arbitrary traversal order.
        for edge in self.edges:
            parent,child = name(edge.parent_frame),name(edge.child_frame)
            if parent not in self.frames or child not in self.frames:
                raise ValueError('transform references unknown coordinate frame')
            if self.path(parent,child,required=False) is not None:
                raise ValueError('coordinate transform graph must not contain cycles or duplicate edges')
            if edge.HasField('fixed'):
                from_matrix(dictionary(edge.fixed).get('matrix'))
            elif edge.HasField('dynamic'):
                ref = edge.dynamic.capability
                if (ref.scope,ref.local_id) not in self.targets or not edge.dynamic.field:
                    raise ValueError('dynamic transform requires a readable source and field')
            else:
                raise ValueError('transform requires a fixed matrix or dynamic source')
            self.adjacency[parent].append((child,edge,False))
            self.adjacency[child].append((parent,edge,True))

    def path(self, parent, child, *, required=True):
        if parent not in self.frames or child not in self.frames:
            if not required:return None
            raise ValueError('unknown coordinate frame: '+(parent if parent not in self.frames else child))
        queue = deque([(parent,[])])
        visited = {parent}
        while queue:
            node,path = queue.popleft()
            if node == child:return path
            for neighbor,edge,reverse in self.adjacency[node]:
                if neighbor not in visited:
                    visited.add(neighbor);queue.append((neighbor,[*path,(edge,reverse)]))
        if required:raise ValueError(f'no calibrated transform path from {child} to {parent}')
        return None

    def connected(self, frame):
        return sorted(f for f in self.frames if self.path(frame,f,required=False) is not None)

    def resolve(self, parent, child, read, validate):
        path = self.path(parent,child)
        targets = {}
        for edge,_ in path:
            if edge.HasField('dynamic'):
                ref = edge.dynamic.capability
                target = self.targets[ref.scope,ref.local_id]
                targets[capability_key(target)] = target
        rows = read(list(targets.values())) if targets else []
        samples = {capability_key(s.target):s for s in rows}
        if len(samples) != len(rows):raise ValueError('duplicate transform source samples')
        if set(samples) != set(targets):raise ValueError('transform snapshot missing source capabilities')
        freshness = validate(list(samples.values())) if samples else {'basis':'fixed'}
        result = IDENTITY
        evidence = []
        for edge,reverse in path:
            if edge.HasField('fixed'):
                value = dictionary(edge.fixed)['matrix']
            else:
                ref = edge.dynamic.capability
                sample = samples[capability_key(self.targets[ref.scope,ref.local_id])]
                value = dictionary(sample.values)
                try:
                    for part in edge.dynamic.field.split('.'):value = value[part]
                except (KeyError,TypeError) as exc:
                    raise ValueError('dynamic transform unavailable: '+edge.dynamic.field) from exc
                evidence.append(dict(target=dictionary(sample.target),field=edge.dynamic.field,
                    timestamp_unix_ns=str(sample.timestamp_unix_ns),clock_id=sample.clock_id,
                    timestamp_source=sample.timestamp_source))
            transform = from_matrix(value)
            result = compose(result,inverse(transform) if reverse else transform)
        return result,dict(parent_frame=parent,child_frame=child,matrix=matrix(result),
                           resolved_at_unix_ns=str(time.time_ns()),freshness=freshness,sources=evidence)
