"""Export the RoboDojo MAP from a saved RAP v3 Describe response."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path


def build(args):
    payload = args.description.read_bytes()
    captured = json.loads(payload)
    if captured['protocol_version'] != '3':
        raise ValueError('a v3 Describe is required')
    if len(args.revision) != 40 or any(c not in '0123456789abcdef' for c in args.revision):
        raise ValueError('a full source commit SHA is required')
    joint_names = [
        [d['instance_id'].removeprefix(arm + '.') for d in captured['devices']
         if d['parent_id'] == arm and d['type'] == 'joint']
        for arm in ('arm1', 'arm2')
    ]
    dt = next(c['definition']['semantics']['control_dt_s'] for c in captured['capabilities']
              if c['instance_id'] == 'arm1' and c['capability'] == 'move_joints')
    variant = dict(
        id='robodojo-v3', machine='robodojo', label='RoboDojo · v3 双 X5',
        protocol_version='3', devices=captured['devices'], capabilities=captured['capabilities'],
        source=dict(branch=args.source_branch, revision=args.revision,
                    files=['rap-runtime/rap/adapters/robodojo/profiles.py',
                           'rap-runtime/rap/management.py'],
                    snapshot_sha256=hashlib.sha256(payload).hexdigest()),
        configuration=dict(joint_names=joint_names,
                           joint_counts=dict(zip(('arm1', 'arm2'), map(len, joint_names))),
                           control_dt_s=dt),
        implementation='implemented', verification='已保存的只读 Describe 快照',
    )
    output = dict(schema_version=1, generated_at=datetime.now(timezone.utc).isoformat(),
                  scope='RoboDojo 的 RAP v3 能力声明快照。',
                  machines=['robodojo'], variants=[variant])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2) + '\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--description', type=Path, required=True)
    parser.add_argument('--revision', required=True)
    parser.add_argument('--source-branch', required=True)
    parser.add_argument('--output', type=Path, default=Path('rap/debug/data/map-catalog.json'))
    build(parser.parse_args())
