"""Report accounting and explicit, local report import; no remote code loading."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
from importlib.resources import files
import json
from pathlib import Path

from ..contracts import digest
from ..model import dictionary, struct
from ..protocol import rap_pb2 as pb
from ..verification import current_conditions, timestamp


def sha256(data):
    return 'sha256:' + hashlib.sha256(data).hexdigest()


def load_suite():
    root = files('rap')
    manifest = json.loads(root.joinpath('data/suites/camera-rgb-read-v1.json').read_text())
    # Only these bundled modules may execute. A report cannot supply code paths.
    required = {'conformance/core.py', 'conformance/camera.py'}
    if set(manifest['code']) != required:
        raise ValueError('suite must pin its complete runner implementation')
    for name, expected in manifest['code'].items():
        if sha256(root.joinpath(name).read_bytes()) != expected:
            raise ValueError('suite runner changed without updating its pin: ' + name)
    return manifest


def suite_pin():
    manifest = load_suite()
    return manifest['uri'] + '@' + digest(manifest)


def suite_for_contract(uri):
    manifest = load_suite()
    return suite_pin() if uri in manifest['contracts'] else ''


class Run:
    def __init__(self, cap, *, valid_for_s=3600):
        self.manifest = load_suite()
        if cap.contract.uri not in self.manifest['contracts']:
            raise ValueError('contract has no bundled conformance suite')
        if not 0 < valid_for_s <= self.manifest['max_valid_for_s']:
            raise ValueError('validity exceeds this suite policy')
        self.cap = deepcopy(cap)
        self.started = datetime.now(timezone.utc)
        self.valid_for_s = valid_for_s
        self.cases = []

    async def case(self, case_id, check):
        definition = next(c for c in self.manifest['cases'] if c['id'] == case_id)
        if any(c['id'] == case_id for c in self.cases):
            raise ValueError('duplicate executed case: ' + case_id)
        row = dict(id=case_id, kind=definition['kind'])
        try:
            detail = await check()
            row.update(result='passed', detail=detail or {})
        except Exception as exc:
            row.update(result='failed', detail={'error': type(exc).__name__ + ': ' + str(exc)})
        self.cases.append(row)

    def report(self):
        finished = datetime.now(timezone.utc)
        expected = {c['id'] for c in self.manifest['cases']}
        complete = {c['id'] for c in self.cases} == expected
        passed = complete and all(c['result'] == 'passed' for c in self.cases)
        return dict(format='rap-conformance/v1', suite=suite_pin(),
            scope=self.manifest['scope'], excluded=self.manifest['excluded'],
            subject=dict(identity=dictionary(self.cap.identity), contract=dictionary(self.cap.contract),
                         binding_digest=self.cap.binding_digest),
            conditions=current_conditions(self.cap), started_at=self.started.isoformat(),
            tested_at=finished.isoformat(), valid_until=(finished+timedelta(seconds=self.valid_for_s)).isoformat(),
            cases=deepcopy(self.cases), verdict='passed' if passed else 'failed')


def validate_report(report):
    manifest = load_suite()
    fields = {'format', 'suite', 'scope', 'excluded', 'subject', 'conditions', 'started_at',
              'tested_at', 'valid_until', 'cases', 'verdict'}
    if not isinstance(report, dict) or set(report) != fields or report['format'] != 'rap-conformance/v1':
        raise ValueError('invalid conformance report format')
    if (report['suite'] != suite_pin() or report['scope'] != manifest['scope'] or
            report['excluded'] != manifest['excluded']):
        raise ValueError('report does not match the pinned suite and scope')
    if not isinstance(report['subject'], dict) or set(report['subject']) != {'identity','contract','binding_digest'}:
        raise ValueError('invalid report subject')
    if report['subject']['contract']['uri'] not in manifest['contracts']:
        raise ValueError('unsupported report contract')
    start, end, expires = map(timestamp, (report['started_at'], report['tested_at'], report['valid_until']))
    if not start <= end < expires or (expires-end).total_seconds() > manifest['max_valid_for_s']:
        raise ValueError('invalid conformance report time window')
    expected = {c['id']: c['kind'] for c in manifest['cases']}
    if not expected or set(expected.values()) != {'positive', 'negative'}:
        raise ValueError('suite requires nonempty positive and negative cases')
    actual = {}
    if not isinstance(report['cases'], list):
        raise ValueError('report cases must be a list')
    for row in report['cases']:
        if not isinstance(row, dict) or set(row) != {'id','kind','result','detail'}:
            raise ValueError('invalid case record')
        if row['id'] in actual or row['id'] not in expected or row['kind'] != expected[row['id']]:
            raise ValueError('duplicate, unknown or relabelled case')
        if row['result'] not in ('passed','failed') or not isinstance(row['detail'],dict):
            raise ValueError('skipped/empty cases cannot establish conformance')
        actual[row['id']] = row['result']
    passed = set(actual) == set(expected) and all(v == 'passed' for v in actual.values())
    if report['verdict'] != ('passed' if passed else 'failed'):
        raise ValueError('report verdict disagrees with mandatory case results')
    return report


def import_report(path, capabilities, contracts):
    """Import an operator-selected local artifact into its exact current binding.

    Hashes real bytes and checks complete case accounting. It does not authenticate
    an issuer or prove that a forged report actually executed its claimed cases.
    """
    path = Path(path)
    raw = path.read_bytes()
    report = validate_report(json.loads(raw))
    subject = report['subject']
    matches = [cap for cap in capabilities.values() if dictionary(cap.identity) == subject['identity']]
    if len(matches) != 1:
        raise ValueError('report must identify exactly one current capability')
    cap = matches[0]
    if (dictionary(cap.contract) != subject['contract'] or cap.binding_digest != subject['binding_digest'] or
            current_conditions(cap) != report['conditions']):
        raise ValueError('report binding, contract or conditions changed')
    if contracts[cap.contract.uri].conformance_suite != report['suite']:
        raise ValueError('contract does not declare this pinned suite')
    evidence = pb.VerificationEvidence(subject_digest=cap.binding_digest, suite=report['suite'],
        verdict=report['verdict'], tested_at=report['tested_at'], valid_until=report['valid_until'],
        conditions=struct(report['conditions']), invalidated_by=['binding','identity','implementation','revision','parameters'],
        artifact=path.resolve().as_uri(), artifact_digest=sha256(raw))
    if evidence not in cap.evidence:
        cap.evidence.append(evidence)
    return evidence
