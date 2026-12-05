"""Versioned contract bodies, explicit instance parameters and immutable pins.

Only declared JSON pointers may vary between implementations of a contract URI.
Effective schemas remain available to existing form generators and validators.
No fields are removed heuristically and no driver is declared conformant merely
because it implements a Python method.
"""
from copy import deepcopy
import hashlib
import json

from google.protobuf.json_format import ParseDict
from jsonschema import Draft202012Validator

from .model import dictionary, struct
from .protocol import rap_pb2 as pb


def digest(value):
    return 'sha256:' + hashlib.sha256(json.dumps(value, sort_keys=True,
        separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _location(document, pointer):
    if not pointer.startswith('/'):
        raise ValueError('parameter path must be a JSON pointer')
    parts = [p.replace('~1', '/').replace('~0', '~') for p in pointer[1:].split('/')]
    current = document
    for part in parts[:-1]:
        current = current[int(part)] if isinstance(current, list) else current[part]
    return current, int(parts[-1]) if isinstance(current, list) else parts[-1]


def expand(value, parameters):
    if isinstance(value, dict):
        if set(value) == {'$parameter'}:
            return deepcopy(parameters[value['$parameter']])
        return {k: expand(v, parameters) for k, v in value.items()}
    if isinstance(value, list):
        return [expand(v, parameters) for v in value]
    return value


def declare(capability, parameters=None, *, interaction=None, suite=''):
    """Return a body and bind its ref/parameters to a capability declaration.

    parameters: name -> (JSON schema, list of paths in CapabilityDefinition).
    All paths for one parameter must carry the same value. This makes both the
    public template and its specialization reconstructible by another client.
    """
    template = dictionary(capability.definition)
    values, schemas = {}, {}
    for name, (schema, pointers) in (parameters or {}).items():
        if not pointers:
            raise ValueError(f'{name}: parameter requires a path')
        for pointer in pointers:
            parent, key = _location(template, pointer)
            value = parent[key]
            if name in values and values[name] != value:
                raise ValueError(f'{name}: inconsistent parameter values')
            values[name] = deepcopy(value)
            parent[key] = {'$parameter': name}
        schemas[name] = schema
    parameter_schema = dict(type='object', properties=schemas, required=list(schemas), additionalProperties=False)
    Draft202012Validator.check_schema(parameter_schema)
    Draft202012Validator(parameter_schema).validate(values)
    body = pb.PublicContract(template=struct(template), parameters_schema=struct(parameter_schema),
        interaction=interaction or ('operation' if capability.definition.access == 'write' else
                                    'stream' if capability.definition.kind == 'stream' else 'state'),
        conformance_suite=suite, maturity='draft')
    body.identity.uri = capability.definition.profile
    body.identity.digest = contract_digest(body)
    capability.contract.CopyFrom(body.identity)
    capability.parameters.CopyFrom(struct(values))
    return body


def contract_digest(body):
    value = dictionary(body)
    value.pop('identity', None)
    return digest(value)


class Catalogue:
    def __init__(self):
        self.contracts = {}

    def add(self, body):
        uri = body.identity.uri
        if not uri or contract_digest(body) != body.identity.digest:
            raise ValueError('invalid contract identity or digest')
        if uri in self.contracts and self.contracts[uri] != body:
            raise ValueError(f'contract URI has different bodies: {uri}; version or parameterize explicitly')
        self.contracts[uri] = deepcopy(body)

    def validate(self, cap):
        body = self.contracts[cap.contract.uri]
        if body.identity != cap.contract or cap.definition.profile != body.identity.uri:
            raise ValueError('capability does not match pinned contract')
        params = dictionary(cap.parameters)
        Draft202012Validator(dictionary(body.parameters_schema)).validate(params)
        effective = ParseDict(expand(dictionary(body.template), params), pb.CapabilityDefinition())
        if effective != cap.definition:
            raise ValueError('effective definition differs from contract specialization')
