"""Resolve captured model inputs using only a downloaded task ZIP, never a device.

Missing identities remain missing: timestamps are used only after an exact frame
ID match to locate that recorded sample in the encoded video index.
"""
import argparse
import base64
import hashlib
import io
import json
import zipfile
import sys
from pathlib import Path

# The standalone acceptance command uses the same in-repository protocol as
# the deployed platform, without requiring an editable SDK installation.
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'cerebellum/robot/src'))


def verify(path, source='model'):
    import av
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        rows = json.loads(archive.read('state.json'))['samples']
        manifest = json.loads(archive.read('manifest.json'))
        cameras = {}
        states = {}
        for row in rows:
            for camera in ('front', 'left', 'right'):
                identity = row.get(camera + '_frame_id')
                if identity:
                    cameras.setdefault((camera, identity), []).append(row)
            for state in row.get('state_samples', []):
                states.setdefault(state['frame_id'], []).append(state)
        diagnostics = {}
        # New packages carry the exact consumed state protobuf bytes in a
        # sidecar. Index it by platform identity (epoch:sequence). A reference
        # without a verified payload is not provenance, so metadata alone can
        # never make a state recorded.
        consumed = {}
        if 'consumed_states.jsonl' in names:
            for number, line in enumerate(
                    archive.read('consumed_states.jsonl').splitlines(), 1):
                if not line.strip():
                    continue
                entry = json.loads(line)
                if not isinstance(entry, dict) or entry.get(
                        'schema') != 'cerebellum-consumed-state-v1':
                    raise ValueError(
                        f'consumed_states.jsonl:{number}: invalid entry')
                identity = entry.get('frame_id')
                payload = b''
                verified = False
                try:
                    payload = base64.b64decode(entry.get('payload_b64', ''),
                                               validate=True)
                    verified = (len(payload) == entry.get('payload_bytes')
                                and hashlib.sha256(payload).hexdigest()
                                == entry.get('payload_sha256'))
                except (ValueError, TypeError):
                    pass
                consumed[identity] = (entry, payload, verified)
        def events(filename):
            for number, line in enumerate(archive.read(filename).splitlines(), 1):
                if not line.strip():
                    continue
                # Child stderr includes native-library diagnostics in the same
                # log. Preserve their positions; malformed JSON events still fail.
                if not line.lstrip().startswith(b'{'):
                    diagnostics.setdefault(filename, []).append(number)
                    continue
                event = json.loads(line)
                if not isinstance(event, dict):
                    raise ValueError(f'{filename}:{number}: expected event object')
                yield event

        captures = []
        if source in ('model', 'all') and 'vla.log' in names:
            captures.extend(dict(event, kind='model')
                            for event in events('vla.log')
                            if event.get('phase') == 'model_observation')
        if source in ('judge', 'all') and 'watcher.log' in names:
            for event in events('watcher.log'):
                phase = event.get('phase')
                if phase not in ('watcher_judge', 'watcher_input', 'watcher_verdict_progress'):
                    continue
                references = event.get('snapshot_refs') if phase != 'watcher_judge' else [event]
                # A legacy event with no identities must not silently disappear
                # from a report that claims complete provenance.
                for index, refs in enumerate(references or [{}]):
                    captures.append(dict(refs, kind='judge', cycle=event.get('seq'),
                        request_id=event.get('request_id'),
                        capture_source=f"{phase}:{event.get('source', 'link')}:{index}"))
                if phase == 'watcher_input' and event.get('source') == 'agent_monitor':
                    initial = (event.get('inputs') or {}).get('initial')
                    if isinstance(initial, dict):
                        captures.append({'kind': 'judge', 'cycle': event.get('seq'),
                            'request_id': event.get('request_id'),
                            'capture_source': 'watcher_input:agent_monitor:initial',
                            'reference_role': 'initial',
                            'camera_samples': {'camera_front': initial.get('camera_sample') or {}},
                            'state_samples': []})
                if phase == 'watcher_judge':
                    # Historical inputs are retained shared-source frames, not
                    # current observations. Verify only the front image actually
                    # sent; do not invent a state observation for that image.
                    for role in ('initial', 'prev'):
                        sample = event.get(role + '_camera_sample')
                        if sample or event.get(role + '_md5') or event.get(role + '_frame_id'):
                            captures.append({'kind': 'judge', 'cycle': event.get('seq'),
                                'capture_source': 'watcher_judge:link:' + role,
                                'reference_role': role,
                                'camera_samples': {'camera_front': sample or {}},
                                'state_samples': []})
        results = []
        needed = {}
        for event in captures:
            result = {'cycle': event['cycle'], 'capture_source': event['capture_source'],
                      'kind': event['kind'], 'request_id': event.get('request_id'),
                      'reference_role': event.get('reference_role'),
                      'observation_mode': event.get('observation_mode'),
                      'state_error': event.get('state_error'),
                      'cameras': {}, 'states': []}
            for name, ref in event.get('camera_samples', {}).items():
                camera = name.removeprefix('camera_')
                matches = [row for row in cameras.get((camera, ref.get('frame_id')), [])
                           if row.get(camera + '_clock_id') == ref.get('clock_id')
                           and row.get(camera + '_ts_unix_ms') == ref.get('timestamp_unix_ms')]
                binding = {'frame_id': ref.get('frame_id'), 'status': 'missing'}
                for row in matches:
                    original = row['path'] + '/' + name + '.jpg'
                    if original in names:
                        binding.update(status='original', file=original)
                        break
                    video = (manifest.get('videos') or {}).get(camera) or {}
                    timeline = video.get('frame_sample_ms') or []
                    proof = video.get('source_frames') or {}
                    index = proof.get('id:' + str(ref.get('frame_id')))
                    if index is None and not any(str(key).startswith('id:') for key in proof):
                        # Legacy packages have no identity index. A duplicated
                        # sample timestamp cannot unambiguously select pixels.
                        if timeline.count(row['timestamp_unix_ms']) == 1:
                            index = timeline.index(row['timestamp_unix_ms'])
                    if (type(index) is int and 0 <= index < len(timeline)
                            and video.get('url_name') in names):
                        binding.update(status='video', file=video['url_name'], frame_index=index)
                        needed.setdefault(video['url_name'], set()).add(index)
                        break
                result['cameras'][name] = binding
            for ref in event.get('state_samples', []):
                identity = ref.get('frame_id')
                status = 'missing'
                record = consumed.get(identity)
                if record is not None:
                    entry, payload, verified = record
                    if not verified:
                        status = 'hash_mismatch'
                    else:
                        try:
                            from cerebellum_robot.rap_protocol import rap_pb2 as pb
                            sample = pb.Sample.FromString(payload)
                            fields = ('instance', 'capability', 'clock_id',
                                      'timestamp_unix_ns', 'timestamp_source')
                            status = 'metadata_mismatch'
                            if (all(entry.get(key) == ref.get(key)
                                    for key in fields if key in ref)
                                    and sample.clock_id == entry.get('clock_id')
                                    and sample.timestamp_unix_ns
                                    == entry.get('timestamp_unix_ns')
                                    and sample.timestamp_source
                                    == entry.get('timestamp_source')
                                    and sample.target.instance_id
                                    == entry.get('instance')
                                    and sample.target.capability
                                    == entry.get('capability')
                                    and (sample.values.fields or sample.data)):
                                status = 'recorded'
                        except Exception:  # noqa: BLE001 - corrupt payload
                            status = 'invalid_payload'
                result['states'].append({'frame_id': identity,
                                         'status': status})
            results.append(result)
        for filename, indices in needed.items():
            with av.open(io.BytesIO(archive.read(filename))) as video:
                decoded = {index for index, frame in enumerate(video.decode(video=0))
                           if index in indices and frame.width > 0 and frame.height > 0}
            for result in results:
                for binding in result['cameras'].values():
                    if binding.get('file') == filename and binding['frame_index'] not in decoded:
                        binding['status'] = 'undecodable'
        required = {'model', 'judge'} if source == 'all' else {source}
        complete = required.issubset({result['kind'] for result in results}) and all(
            (len(result['cameras']) == 3 if result['kind'] == 'model' else bool(result['cameras']))
            and (bool(result['states']) or result['observation_mode'] == 'image_only'
                 or result['reference_role'] in ('initial', 'prev'))
            and all(binding['status'] in ('original', 'video') for binding in result['cameras'].values())
            and all(binding['status'] == 'recorded' for binding in result['states'])
            for result in results)
        return {'complete': complete, 'captures': results, 'diagnostic_lines': diagnostics}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive')
    parser.add_argument('--source', choices=('model', 'judge', 'all'), default='model')
    args = parser.parse_args()
    result = verify(args.archive, args.source)
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result['complete'] else 1)
