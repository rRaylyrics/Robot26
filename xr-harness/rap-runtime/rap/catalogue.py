"""Reviewed contract registrations and conservative, non-mutating migration plans.

The registry is operator-supplied provenance, not an authentication service. It
never invents reviewers or independent implementations. Unregistered/vendor
contracts stay usable. Publishing requires explicit review and evidence metadata;
cryptographic issuer trust and actual report execution are separate concerns.
"""
from copy import deepcopy
from datetime import datetime, timezone
from importlib.resources import files
import json
from pathlib import Path

from google.protobuf.json_format import ParseDict
from jsonschema import Draft202012Validator, ValidationError

from .contracts import Catalogue, expand
from .declarations import binding_digest
from .model import dictionary, struct
from .protocol import rap_pb2 as pb
from .verification import timestamp

DIMENSIONS = ('units_frames', 'timing', 'failure', 'validation_scope')
TEXT = {'type': 'string', 'minLength': 1}
HASH = {'type': 'string', 'pattern': '^sha256:[0-9a-f]{64}$'}


def obj(fields, required=None):
    return {'type': 'object', 'properties': fields,
            'required': list(fields) if required is None else required, 'additionalProperties': False}


REF = obj({'uri': {'type': 'string', 'pattern': '^rap://[a-z0-9][a-z0-9._/-]*/v[1-9][0-9]*$'}, 'digest': HASH})
REVIEW = obj({'by': TEXT, 'organization': TEXT, 'at': TEXT, 'artifact': TEXT,
              'dimensions': obj({dimension: TEXT for dimension in DIMENSIONS})})
IMPLEMENTER = obj({'implementation': TEXT, 'independence': obj({
    'kind': {'enum': ['driver', 'repository', 'team']}, 'id': TEXT}),
    'evidence': obj({'artifact': TEXT, 'digest': HASH, 'suite': TEXT, 'suite_digest': HASH,
                     'tested_at': TEXT, 'verdict': {'const': 'passed'},
                     'positive_cases': {'type': 'integer', 'minimum': 1},
                     'negative_cases': {'type': 'integer', 'minimum': 1}})})
ENTRY_SCHEMA = obj({
    'contract': REF, 'status': {'enum': ['draft', 'active', 'deprecated', 'retired']},
    'supersedes': {'type': 'array', 'items': REF, 'uniqueItems': True},
    'proposal': TEXT, 'proposer': obj({'id': TEXT, 'organization': TEXT}),
    'review': REVIEW,
    'implementers': {'type': 'array', 'items': IMPLEMENTER},
    'retirement': obj({'reason': TEXT, 'deprecated_at': TEXT, 'grace_until': TEXT,
                       'deprecation_release': TEXT, 'retirement_release': TEXT}),
}, ['contract', 'status', 'supersedes', 'proposal', 'proposer'])


def minor_release(value):
    parts = value.split('.')
    if len(parts) != 2 or any(not p.isdigit() for p in parts):
        raise ValueError('release must be major.minor')
    return tuple(map(int, parts))


class ContractRegistry:
    def __init__(self, entries=(), *, now=None):
        self.entries = {}
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            raise ValueError('catalogue evaluation time requires a timezone')
        for supplied in entries:
            entry = deepcopy(supplied)
            Draft202012Validator(ENTRY_SCHEMA).validate(entry)
            uri = entry['contract']['uri']
            if uri in self.entries:
                raise ValueError('duplicate catalogue URI: ' + uri)
            if any(ref['uri'] == uri for ref in entry['supersedes']):
                raise ValueError('contract cannot supersede itself')
            if len({r['uri'] for r in entry['supersedes']}) != len(entry['supersedes']):
                raise ValueError('duplicate superseded URI')
            if entry['status'] != 'draft':
                review, implementations = entry.get('review'), entry.get('implementers', [])
                if not review or len(implementations) < 2:
                    raise ValueError('published entry requires review and two independent implementers')
                if (review['by'] == entry['proposer']['id'] or
                        review['organization'] == entry['proposer']['organization']):
                    raise ValueError('reviewer must be independent of the proposing organization')
                if timestamp(review['at']) > now:
                    raise ValueError('review cannot be in the future')
                identities = {(i['independence']['kind'], i['independence']['id']) for i in implementations}
                # All independence claims use the same explicit criterion; two
                # labels describing one driver/team do not count as two proofs.
                if len({kind for kind, _ in identities}) != 1 or len(identities) != len(implementations):
                    raise ValueError('implementers need distinct identities under one independence criterion')
                if len({i['implementation'] for i in implementations}) != len(implementations):
                    raise ValueError('duplicate implementation')
                suites = {(i['evidence']['suite'], i['evidence']['suite_digest']) for i in implementations}
                if len(suites) != 1:
                    raise ValueError('independent implementations must pass the same pinned suite')
                if any(timestamp(i['evidence']['tested_at']) > timestamp(review['at']) for i in implementations):
                    raise ValueError('review must follow the referenced conformance runs')
            if entry['status'] in ('deprecated', 'retired'):
                retirement = entry.get('retirement')
                if not retirement:
                    raise ValueError('retirement requires a reason and grace period')
                start, end = timestamp(retirement['deprecated_at']), timestamp(retirement['grace_until'])
                if start > now or end <= start:
                    raise ValueError('invalid deprecation interval')
                previous = minor_release(retirement['deprecation_release'])
                following = minor_release(retirement['retirement_release'])
                if following <= previous:
                    raise ValueError('grace must span at least one minor release')
                if entry['status'] == 'retired' and now < end:
                    raise ValueError('cannot retire before the grace deadline')
            self.entries[uri] = entry
        self._check_lineage()

    def _check_lineage(self):
        done, visiting = set(), set()
        def visit(uri):
            if uri in visiting:
                raise ValueError('supersedes cycle')
            if uri in done:
                return
            visiting.add(uri)
            for ref in self.entries[uri]['supersedes']:
                if ref['uri'] in self.entries:
                    old = self.entries[ref['uri']]
                    if old['contract'] != ref:
                        raise ValueError('supersedes pin differs from registered predecessor')
                    visit(ref['uri'])
            visiting.remove(uri)
            done.add(uri)
        for uri in self.entries:
            visit(uri)

    def validate_update(self, previous):
        """Use the committed previous registry in CI; never silently delete history."""
        allowed = {'draft': {'draft', 'active'}, 'active': {'active', 'deprecated'},
                   'deprecated': {'deprecated', 'retired'}, 'retired': {'retired'}}
        for uri, old in previous.entries.items():
            new = self.entries.get(uri)
            if new is None or new['contract'] != old['contract']:
                raise ValueError('cannot remove or rewrite a pinned catalogue entry: ' + uri)
            if new['status'] not in allowed[old['status']]:
                raise ValueError('invalid catalogue status transition: ' + uri)
            if any(ref not in new['supersedes'] for ref in old['supersedes']):
                raise ValueError('cannot erase a recorded supersedes relationship')
            if old['status'] == 'retired' and new != old:
                raise ValueError('retired records are immutable')
            if old['status'] == 'deprecated':
                a, b = old['retirement'], new['retirement']
                if (a['deprecated_at'] != b['deprecated_at'] or
                        timestamp(b['grace_until']) < timestamp(a['grace_until']) or
                        minor_release(b['retirement_release']) < minor_release(a['retirement_release'])):
                    raise ValueError('cannot shorten the announced grace period')

    def validate_usage(self, contract):
        entry = self.entries.get(contract.identity.uri)
        if entry is None:
            return  # Vendor extensions do not need admission to a public commons.
        if entry['contract'] != dictionary(contract.identity):
            raise ValueError('catalogue contract pin mismatch: ' + contract.identity.uri)
        if entry['status'] == 'retired':
            raise ValueError('contract retired after its announced grace period: ' + contract.identity.uri)
        if entry['status'] != 'draft':
            if entry['implementers'][0]['evidence']['suite'] != contract.conformance_suite:
                raise ValueError('catalogue suite differs from contract suite')

    def candidates(self, ref):
        return [deepcopy(e) for e in self.entries.values() if e['status'] == 'active'
                and dictionary(ref) in e['supersedes']]


def load_registry(path=None):
    resource = Path(path) if path is not None else files('rap').joinpath('data/contracts/catalogue.json')
    data = json.loads(resource.read_text())
    if (not isinstance(data, dict) or set(data) != {'format', 'entries'} or
            data['format'] != 'rap-contract-catalogue/v1' or not isinstance(data['entries'], list)):
        raise ValueError('unsupported contract catalogue format')
    return ContractRegistry(data['entries'])


def differences(old, new, path=''):
    """Complete structural differences, without guessing units from field names."""
    if isinstance(old, dict) and isinstance(new, dict):
        result = []
        for key in sorted(old.keys() | new.keys()):
            pointer = path + '/' + key.replace('~', '~0').replace('/', '~1')
            if key not in old or key not in new:
                result.append(dict(path=pointer, old=old.get(key), new=new.get(key),
                                   old_present=key in old, new_present=key in new))
            else:
                result.extend(differences(old[key], new[key], pointer))
        return result
    return [] if old == new else [dict(path=path, old=old, new=new, old_present=True, new_present=True)]


def plan_migration(cap, old_body, bodies, registry, *, parameters=None):
    """Produce a candidate declaration, never overwrite a live binding or history.

The human equivalence decision is the active supersedes record. Automatic
verification only accepts exact effective behavior, schemas and suite equality;
all other changes require four-dimension review. Even an exact match requires
conformance against the new binding before adoption.
"""
    catalogue = Catalogue()
    catalogue.add(old_body)
    catalogue.validate(cap)
    if cap.binding_digest != binding_digest(cap):
        raise ValueError('source binding pin does not match its declaration')
    candidates = registry.candidates(cap.contract)
    report = dict(source=dictionary(cap.contract), candidates=[e['contract'] for e in candidates],
                  status='no_candidate', dimensions={d:'not_evaluated' for d in DIMENSIONS})
    if len(candidates) != 1:
        report['status'] = 'ambiguous' if candidates else 'no_candidate'
        return report
    entry = candidates[0]
    body = bodies.get(entry['contract']['uri'])
    if body is None:
        report['status'] = 'missing_contract_body'
        return report
    if dictionary(body.identity) != entry['contract']:
        raise ValueError('migration target body differs from catalogue pin')
    catalogue.add(body)
    registry.validate_usage(body)
    params = dictionary(cap.parameters) if parameters is None else deepcopy(parameters)
    try:
        Draft202012Validator(dictionary(body.parameters_schema)).validate(params)
    except ValidationError as exc:
        report.update(status='parameters_required', reason=str(exc))
        return report
    candidate = deepcopy(cap)
    candidate.contract.CopyFrom(body.identity)
    candidate.parameters.CopyFrom(struct(params))
    candidate.definition.CopyFrom(ParseDict(expand(dictionary(body.template), params), pb.CapabilityDefinition()))
    catalogue.validate(candidate)
    before, after = dictionary(cap.definition), dictionary(candidate.definition)
    report['editorial_changes'] = differences({'profile':before.pop('profile', ''), 'summary':before.pop('summary', '')},
                                              {'profile':after.pop('profile', ''), 'summary':after.pop('summary', '')})
    changes = differences(before, after)
    changes += differences({'interaction':old_body.interaction, 'suite':old_body.conformance_suite},
                           {'interaction':body.interaction, 'suite':body.conformance_suite}, '/contract')
    report.update(changes=changes, review=deepcopy(entry['review']))
    if changes:
        report.update(status='review_required', dimensions={d:'review_required' for d in DIMENSIONS})
        return report
    # Evidence for the previous contract cannot travel with its replacement.
    del candidate.evidence[:]
    candidate.ClearField('verification_status')
    candidate.verification = 'untested'
    candidate.binding_digest = binding_digest(candidate)
    report.update(status='conformance_required', dimensions={d:'identical_declared_behavior' for d in DIMENSIONS},
                  candidate=dictionary(candidate), required_suite=body.conformance_suite)
    return report
