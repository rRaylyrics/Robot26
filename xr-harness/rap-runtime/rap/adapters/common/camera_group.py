"""Camera grouping without claiming hardware synchronization or extra sensors."""
import base64

from ...model import dictionary, struct, capability_key
from ...protocol import rap_pb2 as pb


def rgb_collection_schema():
    def obj(properties):
        return dict(type='object',properties=properties,required=list(properties),additionalProperties=False)
    text = {'type':'string'}
    image = obj(dict(target=obj(dict(instance_id={'type':'string','minLength':1},capability={'const':'rgb'})),
        data={'type':'string','minLength':1,'contentEncoding':'base64'},
        encoding={'enum':['png','image/png','jpeg','jpg','image/jpeg']},frame_id=text,
        timestamp_unix_ns={'type':'string','pattern':'^[1-9][0-9]*$'},
        clock_id={'type':'string','minLength':1},timestamp_source={'type':'string','minLength':1}))
    return obj(dict(images={'type':'array','minItems':1,'items':image},
                    synchronization={'const':'bounded_skew'},skew_ms={'type':'number','minimum':0,'maximum':100}))


class CameraGroup:
    """Mixin: the platform implements read_native; one group read calls it once."""
    def install_camera_group(self):
        cameras = [d for d in self.devices if d.type == 'camera']
        if not cameras:
            return
        self.camera_mounts = {d.instance_id: d.parent_id for d in cameras}
        self.devices.append(pb.Device(instance_id='cam', type='camera_group', parent_id='robot'))
        for camera in cameras:
            camera.parent_id = 'cam'
        self.camera_members = {}
        for capability in ('rgb', 'rgb_stream'):
            members = [pb.TargetRef(instance_id=c.instance_id, capability=c.capability)
                       for c in self.capabilities if c.capability == capability]
            if not members:
                continue
            self.camera_members[capability] = members
            images = capability == 'rgb'
            field = 'images' if images else 'streams'
            self.capabilities.append(pb.CapabilityInstance(instance_id='cam', capability=capability,
                verification='untested', dependencies=[pb.CapabilityDependency(target=t,
                    reason='Native camera group member; missing a member fails the read') for t in members],
                dependencies_complete=True,
                definition=pb.CapabilityDefinition(profile=f'rap://draft/camera/{capability}-collection/v{2 if images else 1}',
                    summary='Camera collection from available native sources', access='read',
                    kind='observation' if images else 'state', input=struct({'type':'object','additionalProperties':False}),
                    output=struct(rgb_collection_schema() if images else {'type':'object','required':[field], 'properties':{
                        field:{'type':'array','items':{'type':'object'}}}}),
                    semantics=struct({'members':[dictionary(t) for t in members],
                        'max_rate_hz': min(dictionary(c.definition.semantics).get('max_rate_hz',20)
                            for c in self.capabilities if c.capability == capability),
                        'payload':'image_collection' if images else 'stream_collection',
                        'synchronization':'bounded source timestamp skew, not hardware synchronization' if images else 'independent previews',
                        'max_skew_ms':100 if images else 0,
                        'encoding':'application/json'}))))

    def read(self, targets):
        if not any(t.instance_id == 'cam' for t in targets):
            return self.read_native(targets)
        expanded = {}
        for target in targets:
            for leaf in (self.camera_members[target.capability] if target.instance_id == 'cam' else [target]):
                expanded[capability_key(leaf)] = leaf
        samples = {capability_key(s.target): s for s in self.read_native(list(expanded.values()))}
        result = []
        for target in targets:
            if target.instance_id != 'cam':
                result.append(samples[capability_key(target)])
                continue
            members = [samples[capability_key(t)] for t in self.camera_members[target.capability]]
            stamps = [s.timestamp_unix_ns for s in members]
            if min(stamps) <= 0 or len({s.clock_id for s in members}) != 1:
                raise RuntimeError('camera group requires comparable source timestamps')
            skew = (max(stamps)-min(stamps))/1e6
            if target.capability == 'rgb':
                if skew > 100 or any(not s.data for s in members):
                    raise RuntimeError('camera group missing image or source skew exceeds 100 ms')
                value = {'images':[dict(target=dictionary(s.target),data=base64.b64encode(s.data).decode(),
                    encoding=s.encoding, frame_id=s.frame_id, timestamp_unix_ns=str(s.timestamp_unix_ns),
                    clock_id=s.clock_id,timestamp_source=s.timestamp_source) for s in members],
                    'synchronization':'bounded_skew','skew_ms':skew}
            else:
                value = {'streams':[{'instance_id':s.target.instance_id, **dictionary(s.values)} for s in members]}
            result.append(pb.Sample(target=target,values=struct(value),encoding='application/json',
                timestamp_unix_ns=min(stamps),clock_id=members[0].clock_id,timestamp_source='computed'))
        return result

    def describe_structure(self, model):
        for camera, mount in getattr(self, 'camera_mounts', {}).items():
            if mount:
                model.relations.append(pb.Relation(kind='mounted_on', child=model.devices[camera].identity,
                    parent=model.devices[mount].identity))

    def group_status(self, status):
        for capability, members in self.camera_members.items():
            unavailable = [(capability_key(t),status.get(capability_key(t),('unavailable','no status')))
                           for t in members if status.get(capability_key(t),('unavailable',''))[0] != 'available']
            status['cam.'+capability] = ('unavailable','; '.join(k+': '+s[1] for k,s in unavailable)) if unavailable else ('available','')
        return status


GROUP_PARAMETERS = [('members',{'type':'array'}),('max_rate_hz',{'type':'number','exclusiveMinimum':0})]
