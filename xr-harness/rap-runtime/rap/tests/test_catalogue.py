"""Governance fixtures describe fictional reviewers; no production entry is promoted."""
from copy import deepcopy
from datetime import datetime, timezone

import pytest
from jsonschema import ValidationError

from rap.catalogue import ContractRegistry, DIMENSIONS, load_registry, plan_migration
from rap.contracts import declare
from rap.declarations import binding_digest
from rap.model import dictionary
from rap.protocol import rap_pb2 as pb
from rap.tests.test_verification import subject, SUITE

NOW = datetime(2026, 11, 11, tzinfo=timezone.utc)


def entry(body, *, status='active', supersedes=()):
    return dict(contract=dictionary(body.identity), status=status,
        supersedes=[dictionary(c.identity) for c in supersedes], proposal='fixture-proposal',
        proposer=dict(id='fictional-proposer', organization='fixture-team-a'),
        review=dict(by='fictional-reviewer', organization='fixture-team-b', at='2026-11-10T00:00:00Z',
                    artifact='fixture-review', dimensions={d:'fixture assessment' for d in DIMENSIONS}),
        implementers=[dict(implementation='fixture.'+name, independence=dict(kind='driver', id=name),
            evidence=dict(artifact=name+'.json', digest='sha256:'+'a'*64, suite=SUITE,
                          suite_digest='sha256:'+'b'*64, tested_at='2026-11-09T00:00:00Z',
                          verdict='passed', positive_cases=2, negative_cases=1)) for name in ('driver-a','driver-b')])


def replacement(cap, uri='rap://example/promoted/axis/v1', *, unit=None):
    changed=deepcopy(cap)
    changed.definition.profile=uri
    if unit is not None:
        changed.definition.semantics['position_unit']=unit
    return declare(changed, suite=SUITE)


@pytest.mark.parametrize('damage', [
    lambda e:e.pop('review'),
    lambda e:e['implementers'].pop(),
    lambda e:e['review'].update(organization=e['proposer']['organization']),
    lambda e:e['review']['dimensions'].pop('failure'),
    lambda e:e['implementers'][1].update(independence=e['implementers'][0]['independence']),
    lambda e:e['implementers'][1]['evidence'].update(suite_digest='sha256:'+'c'*64),
    lambda e:e['implementers'][0]['evidence'].update(negative_cases=0),
    lambda e:e['implementers'][0]['evidence'].update(verdict='skipped'),
])
def test_publication_cannot_skip_independence_review_or_negative_cases(damage):
    _,body=subject()
    record=entry(body)
    damage(record)
    with pytest.raises((ValueError,ValidationError)):
        ContractRegistry([record],now=NOW)


def test_supersedes_cycles_and_wrong_pins_are_rejected():
    cap,a=subject()
    b=replacement(cap)
    ea,eb=entry(a,supersedes=[b]),entry(b,supersedes=[a])
    with pytest.raises(ValueError,match='cycle'):
        ContractRegistry([ea,eb],now=NOW)
    ea['supersedes']=[]
    eb['supersedes'][0]['digest']='sha256:'+'0'*64
    with pytest.raises(ValueError,match='predecessor'):
        ContractRegistry([ea,eb],now=NOW)


def test_registry_updates_preserve_history_and_deprecation_grace():
    _,body=subject()
    active=entry(body)
    previous=ContractRegistry([active],now=NOW)
    with pytest.raises(ValueError,match='remove'):
        ContractRegistry(now=NOW).validate_update(previous)
    deprecated=deepcopy(active)
    deprecated.update(status='deprecated',retirement=dict(reason='fixture replacement',
        deprecated_at='2026-10-01T00:00:00Z',grace_until='2026-12-01T00:00:00Z',
        deprecation_release='0.3',retirement_release='0.4'))
    transition=ContractRegistry([deprecated],now=NOW)
    transition.validate_update(previous)
    too_early=deepcopy(deprecated);too_early['status']='retired'
    with pytest.raises(ValueError,match='grace deadline'):
        ContractRegistry([too_early],now=NOW)
    shortened=deepcopy(deprecated);shortened['retirement']['grace_until']='2026-11-20T00:00:00Z'
    with pytest.raises(ValueError,match='shorten'):
        ContractRegistry([shortened],now=NOW).validate_update(transition)
    retired=ContractRegistry([too_early],now=datetime(2026,12,2,tzinfo=timezone.utc))
    retired.validate_update(transition)
    with pytest.raises(ValueError,match='retired'):
        retired.validate_usage(body)


def test_migration_does_not_infer_equivalence_or_reuse_evidence():
    cap,old=subject()
    target=replacement(cap)
    registry=ContractRegistry([entry(target,supersedes=[old])],now=NOW)
    original=cap.SerializeToString()
    plan=plan_migration(cap,old,{target.identity.uri:target},registry)
    assert plan['status']=='conformance_required'
    assert set(plan['dimensions'])==set(DIMENSIONS)
    candidate=plan['candidate']
    assert candidate['identity']==dictionary(cap.identity)
    assert candidate['binding']==dictionary(cap.binding)
    assert candidate['instance_id']==cap.instance_id
    assert candidate['binding_digest']!=cap.binding_digest
    assert candidate['verification']=='untested' and not candidate.get('evidence')
    assert cap.SerializeToString()==original
    changed=replacement(cap,unit='degrees')
    mismatch=ContractRegistry([entry(changed,supersedes=[old])],now=NOW)
    plan=plan_migration(cap,old,{changed.identity.uri:changed},mismatch)
    assert plan['status']=='review_required' and 'candidate' not in plan
    assert any(c['path']=='/semantics/position_unit' for c in plan['changes'])


def test_ambiguous_and_draft_successors_cannot_trigger_migration():
    cap,old=subject()
    a,b=replacement(cap),replacement(cap,'rap://example/another/axis/v1')
    assert plan_migration(cap,old,{},ContractRegistry([entry(a,status='draft',supersedes=[old])],now=NOW))['status']=='no_candidate'
    registry=ContractRegistry([entry(a,supersedes=[old]),entry(b,supersedes=[old])],now=NOW)
    assert plan_migration(cap,old,{},registry)['status']=='ambiguous'


def test_migration_requires_exact_pins_and_explicit_parameters():
    cap,old=subject()
    target=replacement(cap)
    registry=ContractRegistry([entry(target,supersedes=[old])],now=NOW)
    assert plan_migration(cap,old,{},registry)['status']=='missing_contract_body'
    with pytest.raises(ValueError,match='target body'):
        plan_migration(cap,old,{target.identity.uri:old},registry)
    assert plan_migration(cap,old,{target.identity.uri:target},registry,parameters={'unknown':1})['status']=='parameters_required'
    cap.binding_digest='stale'
    with pytest.raises(ValueError,match='source binding'):
        plan_migration(cap,old,{target.identity.uri:target},registry)


def test_robodojo_describe_excludes_unimplemented_draft_contracts():
    from rap.adapters.robodojo.adapter import RoboDojoAdapter
    from rap.adapters.robodojo.tests.test_robodojo import FakeWorker
    from rap.io import CapabilityIO
    from rap.runtime import Runtime

    registry = load_registry()
    assert registry.entries['rap://draft/camera/rgb-collection/v2']['status'] == 'draft'
    adapter = RoboDojoAdapter(FakeWorker())
    runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices,
                      contract_registry=registry)
    io = CapabilityIO(runtime)
    description = pb.Description(**io.public_model.fields())
    assert not description.catalogue_entries
    assert io.capabilities['cam.rgb'].contract.uri == 'rap://robodojo/rgb-group/v3'
