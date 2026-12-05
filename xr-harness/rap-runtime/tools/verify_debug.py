#!/usr/bin/env python3
"""Read-only HTTP → RAP v3 verification; no actions, reset or device registration."""
import argparse
import json
import uuid
from urllib.request import Request, urlopen


def verify(url, address=None):
    url = url.rstrip('/')
    with urlopen(url + '/api/config', timeout=10) as response:
        config = json.load(response)
    for path in ('/', '/app.js', '/schema-form.js', '/style.css'):
        with urlopen(url + path, timeout=10) as response:
            assert response.read(), path
    devices = [d for d in config['devices'] if address is None or d['address'] == address]
    if len(devices) != 1:
        raise ValueError('Select exactly one saved RAP v3 device with --device-address')
    device = devices[0]

    def post(path, data, stream=False):
        request = Request(url + '/api/' + path, json.dumps(data).encode(),
                          {'Content-Type': 'application/json', 'X-Debug-Token': config['csrf']})
        with urlopen(request, timeout=15) as response:
            return [json.loads(line) for line in response] if stream else json.load(response)

    discovered = post('discover', {'device': device['id']})
    assert discovered['connected'], discovered['errors']
    description = discovered['describe']
    assert description['protocol_version'] == '3'
    assert {m['name'] for m in discovered['methods']} == {'Describe', 'Write', 'Read'}
    caps = description['capabilities']
    target = next(c for c in caps if c['definition']['access'] == 'read' and c['definition']['kind'] == 'state')

    def read(target):
        events = post('call', {'device': device['id'], 'method': 'rap.v3.RAP/Read',
                              'call_id': uuid.uuid4().hex, 'timeout': 10,
                              'args': {'targets': [target], 'mode': 'ONCE'}}, stream=True)
        receipt = events[-1]['receipt']
        assert receipt['grpc_status'] == 'OK', receipt
        return receipt['response']['messages'][0]['samples'][0]

    sample = read({k: target[k] for k in ('instance_id', 'capability')})
    assert int(sample['timestamp_unix_ns']) > 0 and sample['clock_id']
    status = description['status']
    assert status['healthy']
    return {'url': url, 'address': device['address'], 'runtime_id': description['runtime_id'],
            'protocol_version': description['protocol_version'], 'capabilities': len(caps),
            'read_target': sample['target'], 'timestamp_source': sample['timestamp_source'],
            'runtime_status': status, 'verification': 'read_only'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', required=True)
    parser.add_argument('--device-address')
    parser.add_argument('--output')
    args = parser.parse_args()
    output = json.dumps(verify(args.url, args.device_address), ensure_ascii=False, indent=2)
    if args.output:
        from pathlib import Path
        Path(args.output).write_text(output + '\n')
    print(output)
