"""Install a declarative RAP device provider for the existing boot registry.

This command writes configuration only. It neither starts a runtime nor selects
or moves a robot. Activate the installed provider through the normal System0 UI.
"""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'cerebellum'), str(ROOT / 'cerebellum/platform'),
               str(ROOT / 'cerebellum/robot/src')]


BACKEND_LABELS = {
    'desktop': 'Desktop · RAP V3',
    'robodojo': 'RoboDojo · RAP V3',
    'x2real': 'X2Real · RAP V3',
}


def _label(backend, label):
    if backend not in BACKEND_LABELS and backend != 'rap':
        raise ValueError(f'unsupported RAP backend: {backend}')
    if label is not None:
        if not label.strip():
            raise ValueError('--label must not be empty')
        return label
    if backend in BACKEND_LABELS:
        return BACKEND_LABELS[backend]
    raise ValueError('--label is required with --backend rap')


def manifest(backend, extension_id, address, label=None):
    from data_sources.system0_registry import Registry
    from plugins.device_providers import trusted_candidate, rap_connection
    target = dict(id=extension_id, motion_addr=address,
                  label=_label(backend, label))
    if backend == 'desktop':
        target.update(role='executor', input_rate_hz=20,
                      input_targets=[dict(instance_id=arm, capability='state')
                                     for arm in ('master_left', 'master_right')])
    spec = trusted_candidate('rap', extension_id=extension_id, version='1', target=target)
    Registry.validate_connection(rap_connection(spec))
    return dict(schema=1, kind='rap', id=extension_id, version='1',
                protocol='rap-connection-v1', detail=f'{backend}: RAP v3 endpoint', target=target)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backend', choices=('desktop', 'robodojo', 'x2real', 'rap'),
                        required=True,
                        help='Legacy preset, or rap for an arbitrary native RAP V3 endpoint')
    parser.add_argument('--id', required=True)
    parser.add_argument('--address', required=True, help='Existing RAP V3 host:port')
    parser.add_argument('--label', help='Truthful target label; required for --backend rap')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.backend == 'rap' and not args.label:
        parser.error('--label is required with --backend rap')
    data = manifest(args.backend, args.id, args.address, args.label)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x') as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
        file.write('\n')
    summary = dict(kind='rap', id=args.id, backend=args.backend, activated=False)
    if args.backend == 'rap':
        summary['label'] = data['target']['label']
    print(json.dumps(summary))
