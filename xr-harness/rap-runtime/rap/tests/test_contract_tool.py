"""Exercise the public offline CLI with saved protobuf descriptions and pins."""
import json
from copy import deepcopy

from rap.contract_tool import main
from rap.declarations import register_capabilities
from rap.model import dictionary
from rap.protocol import rap_pb2 as pb
from rap.tests.test_catalogue import entry, replacement
from rap.tests.test_verification import subject


def write_json(path, value):
    path.write_text(json.dumps(value))
    return str(path)


def fixture_files(tmp_path):
    cap, body = subject()
    device = pb.Device(instance_id=cap.instance_id, type='axis',
        identity=pb.Identity(scope=cap.identity.scope, local_id='axis'))
    resource = pb.ControlResource(key='axis1', identity=pb.Identity(scope=cap.identity.scope,
        local_id='axis-motor'), authority='fixture-only', sharing='exclusive')
    cap = register_capabilities({device.instance_id: device}, [cap], resources={resource.key: resource},
                                resolve_bindings=True)[cap.instance_id + '.' + cap.capability]
    description = pb.Description(runtime_id='fixture-only', devices=[device], resources=[resource],
                                 contracts=[body], capabilities=[cap])
    source = write_json(tmp_path / 'describe.json', dictionary(description))
    registry = write_json(tmp_path / 'catalogue.json', {'format': 'rap-contract-catalogue/v1', 'entries': []})
    return cap, body, source, registry


def test_check_recomputes_unverified_status_and_rejects_modified_pin(tmp_path, capsys):
    _, _, source, registry = fixture_files(tmp_path)
    assert main(['check', '--description', source, '--catalogue', registry]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['status'] == 'valid_declarations'
    assert report['capabilities'][0]['verification']['status'] == 'unverified'
    value = json.loads((tmp_path / 'describe.json').read_text())
    value['capabilities'][0]['definition']['summary'] = 'tampered without a new pin'
    write_json(tmp_path / 'describe.json', value)
    assert main(['check', '--description', source, '--catalogue', registry]) == 2
    assert json.loads(capsys.readouterr().err)['status'] == 'invalid'


def test_check_cross_checks_resource_catalogue_against_self_consistent_capability(tmp_path, capsys):
    _, _, source, registry = fixture_files(tmp_path)
    value = json.loads((tmp_path / 'describe.json').read_text())
    # The capability's own pin is unchanged and internally valid, but the
    # advertised resource now refers to a different authority.
    value['resources'][0]['authority'] = 'another-authority'
    write_json(tmp_path / 'describe.json', value)
    assert main(['check', '--description', source, '--catalogue', registry]) == 2
    assert 'resolved dependency/resource graph mismatch' in json.loads(capsys.readouterr().err)['error']


def test_plan_never_modifies_inputs_or_authorizes_execution(tmp_path, capsys):
    cap, body, source, registry = fixture_files(tmp_path)
    target = replacement(cap)
    write_json(tmp_path / 'catalogue.json', {'format': 'rap-contract-catalogue/v1',
                                           'entries': [entry(target, supersedes=[body])]})
    contract = write_json(tmp_path / 'target.json', dictionary(target))
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    assert main(['plan', '--description', source, '--catalogue', registry,
                 '--instance-id', cap.instance_id, '--capability', cap.capability,
                 '--contract', contract]) == 3
    report = json.loads(capsys.readouterr().out)
    assert report['status'] == 'conformance_required' and not report['applied']
    assert report['candidate']['verification'] == 'untested'
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_cli_history_removal_and_malformed_registry_fail_closed(tmp_path, capsys):
    _, body, _, registry = fixture_files(tmp_path)
    previous = write_json(tmp_path / 'previous.json', {'format': 'rap-contract-catalogue/v1',
                                                     'entries': [entry(body, status='draft')]})
    assert main(['check', '--catalogue', registry, '--previous', previous]) == 2
    assert 'cannot remove' in json.loads(capsys.readouterr().err)['error']
    for value in ([], None, {'format': 'rap-contract-catalogue/v1', 'entries': {}}):
        write_json(tmp_path / 'catalogue.json', value)
        assert main(['check', '--catalogue', registry]) == 2
        assert 'catalogue format' in json.loads(capsys.readouterr().err)['error']


def test_missing_or_conflicting_contract_bodies_cannot_produce_plan(tmp_path, capsys):
    cap, body, source, registry = fixture_files(tmp_path)
    target = replacement(cap)
    write_json(tmp_path / 'catalogue.json', {'format': 'rap-contract-catalogue/v1',
                                           'entries': [entry(target, supersedes=[body])]})
    args = ['plan', '--description', source, '--catalogue', registry,
            '--instance-id', cap.instance_id, '--capability', cap.capability]
    assert main(args) == 3
    assert json.loads(capsys.readouterr().out)['status'] == 'missing_contract_body'
    broken = deepcopy(target)
    broken.template['summary'] = 'unreviewed body'
    path = write_json(tmp_path / 'broken.json', dictionary(broken))
    assert main(args + ['--contract', path]) == 2
    assert 'digest' in json.loads(capsys.readouterr().err)['error']
