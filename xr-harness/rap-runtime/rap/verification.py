"""Evaluate evidence applicability without treating self-reports as certification.

No report is downloaded or executed. Actual report integrity/issuer trust belongs
to the evidence producer and catalogue review. Runtime checks the exact subject,
declared suite, reported conditions and time window. Unknown conditions fail shut.
"""
from datetime import datetime, timezone
import re

from .model import dictionary
from .protocol import rap_pb2 as pb


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('timestamp requires a timezone')
    return parsed.astimezone(timezone.utc)


def current_conditions(cap):
    """Facts pinned by this binding; unknown physical conditions are not inferred."""
    return dict(identity=dictionary(cap.identity), implementation=cap.binding.implementation,
                revision=cap.binding.revision, parameters=dictionary(cap.parameters))


def assess(cap, contract, *, now=None):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError('evaluation time requires a timezone')
    result = pb.VerificationStatus(status='unverified', evaluated_at=now.isoformat(),
                                   reason='No evidence for the declared contract suite')
    suite = contract.conformance_suite
    facts = current_conditions(cap)
    applicable = []
    for index, evidence in enumerate(cap.evidence):
        item = result.assessments.add(index=index)
        reasons = []
        tested = None
        status = 'current'
        try:
            tested, expires = timestamp(evidence.tested_at), timestamp(evidence.valid_until)
            if tested > now or expires <= tested:
                raise ValueError('invalid evidence time interval')
            if not evidence.artifact or not re.fullmatch(r'sha256:[0-9a-f]{64}', evidence.artifact_digest):
                raise ValueError('artifact location and sha256 digest are required')
            if not set(facts).issubset(evidence.conditions):
                raise ValueError('conditions must pin identity, implementation, revision and parameters')
            if set(evidence.invalidated_by) - (set(facts) | {'binding'}):
                raise ValueError('unobservable invalidation trigger; declare it in binding parameters')
            if evidence.verdict not in ('passed', 'failed'):
                raise ValueError('verdict must be passed or failed')
            if evidence.subject_digest != cap.binding_digest:
                status = 'invalidated'
                reasons.append('binding changed')
            for key, expected in dictionary(evidence.conditions).items():
                if key not in facts or facts[key] != expected:
                    status = 'invalidated'
                    reasons.append('condition changed or unavailable: ' + key)
            if not suite or evidence.suite != suite:
                status = 'invalidated'
                reasons.append('report does not cover the declared contract suite')
            if status == 'current' and evidence.verdict == 'failed':
                status = 'failed'
                reasons.append('the reported test failed')
            if status == 'current' and now >= expires:
                status = 'expired'
                reasons.append('evidence validity window ended')
        except (ValueError, TypeError) as exc:
            status = 'invalid'
            reasons.append(str(exc))
        item.status = status
        item.reasons.extend(reasons)
        if evidence.subject_digest == cap.binding_digest and suite and evidence.suite == suite:
            # A newer failed/expired report must not be hidden by an older pass.
            applicable.append((tested or datetime.max.replace(tzinfo=timezone.utc), index))
    if applicable:
        latest_time = max(t for t, _ in applicable)
        latest = [result.assessments[i] for t, i in applicable if t == latest_time]
        # Equal-time contradictory results are fail-closed, independent of order.
        priority = {'current': 0, 'expired': 1, 'invalidated': 2, 'failed': 3, 'invalid': 4}
        chosen = max(latest, key=lambda item: priority[item.status])
        result.status = chosen.status
        result.reason = '; '.join(chosen.reasons) or 'Latest declared-suite report is current under its stated conditions'
    elif cap.evidence and suite:
        result.status = 'invalidated'
        result.reason = 'No report covers this binding and its declared suite'
    return result
