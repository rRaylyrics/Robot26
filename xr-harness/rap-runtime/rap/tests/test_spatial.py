"""Transform direction, invalid calibration and timestamped dynamic sources."""
from copy import deepcopy
import math
from types import SimpleNamespace

import pytest

from rap.adapters.common.pose import compose, inverse, matrix, from_matrix, errors
from rap.model import struct
from rap.protocol import rap_pb2 as pb
from rap.spatial import TransformGraph


def ref(name):
    return pb.Identity(scope='test',local_id='frame/'+name)


def fixed(parent,child,pose):
    return pb.TransformSource(parent_frame=ref(parent),child_frame=ref(child),fixed=struct({'matrix':matrix(pose)}))


def model(edges,capabilities=None):
    return SimpleNamespace(frames=[pb.CoordinateFrame(identity=ref(n)) for n in ('world','cam','tcp','isolated')],
                           transforms=edges,capabilities=capabilities or {})


@pytest.mark.parametrize('q', [[0,0,0,1],[1,0,0,0],[0,1,0,0],[0,0,1,0],[.2,.3,.4,.5]])
def test_matrix_pose_roundtrip_including_half_turns(q):
    value = [.5,-.3,.8,*q]
    assert errors(value,from_matrix(matrix(value))) == pytest.approx((0,0),abs=1e-7)
    assert errors(value,from_matrix([v for row in matrix(value) for v in row])) == pytest.approx((0,0),abs=1e-7)


@pytest.mark.parametrize('index,value', [((0,0),2),((0,0),-1),((3,3),0),((0,3),float('nan')),((0,3),True)])
def test_reject_nonrigid_matrices(index,value):
    m = matrix([0,0,0,0,0,0,1]);m[index[0]][index[1]]=value
    with pytest.raises(ValueError):from_matrix(m)


def test_multihop_and_reverse_transform_with_noncommuting_rotations():
    a=[.3,0,.5,0,0,math.sin(.4),math.cos(.4)]
    b=[0,.1,0,math.sin(.2),0,0,math.cos(.2)]
    graph=TransformGraph(model([fixed('world','cam',a),fixed('cam','tcp',b)]))
    def no_read(_):raise AssertionError('fixed transforms must not read devices')
    result,_=graph.resolve('world','tcp',no_read,no_read)
    assert errors(result,compose(a,b)) == pytest.approx((0,0),abs=1e-7)
    result,_=graph.resolve('tcp','world',no_read,no_read)
    assert errors(result,inverse(compose(a,b))) == pytest.approx((0,0),abs=1e-7)
    with pytest.raises(ValueError,match='unknown'):graph.resolve('world','unknown',no_read,no_read)
    with pytest.raises(ValueError,match='no calibrated'):graph.resolve('world','isolated',no_read,no_read)
    with pytest.raises(ValueError,match='cycles'):
        TransformGraph(model([*graph.edges,fixed('world','tcp',compose(a,b))]))


def test_dynamic_edges_read_once_and_require_declared_read_source():
    source=pb.Identity(scope='test',local_id='arm/state')
    cap=pb.CapabilityInstance(identity=source,instance_id='arm',capability='state',
                              definition=pb.CapabilityDefinition(access='read'))
    edges=[pb.TransformSource(parent_frame=ref(a),child_frame=ref(b),
        dynamic=pb.DynamicTransform(capability=source,field='poses.'+b)) for a,b in [('world','cam'),('cam','tcp')]]
    graph=TransformGraph(model(edges,{'arm.state':cap}))
    m=matrix([.1,0,0,0,0,0,1])
    sample=pb.Sample(target=pb.TargetRef(instance_id='arm',capability='state'),
        values=struct({'poses':{'cam':m,'tcp':m}}),timestamp_unix_ns=123,clock_id='test',timestamp_source='capture')
    calls=[]
    def read(targets):calls.append(targets);return [sample]
    checked=[]
    result,evidence=graph.resolve('world','tcp',read,lambda samples:checked.extend(samples) or {'basis':'checked'})
    assert result[:3] == pytest.approx([.2,0,0])
    assert len(calls)==1 and len(calls[0])==1 and checked==[sample]
    assert evidence['sources'][0]['timestamp_unix_ns']=='123'
    with pytest.raises(ValueError,match='missing'):graph.resolve('world','tcp',lambda _ : [],lambda _: {})
    with pytest.raises(ValueError,match='duplicate'):graph.resolve('world','tcp',lambda _ : [sample,sample],lambda _: {})
    broken=deepcopy(sample);broken.values.CopyFrom(struct({'poses':{}}))
    with pytest.raises(ValueError,match='unavailable'):graph.resolve('world','tcp',lambda _ : [broken],lambda _: {})
    cap.definition.access='write'
    with pytest.raises(ValueError,match='readable'):TransformGraph(model(edges,{'arm.state':cap}))
