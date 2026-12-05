"""The one place that constructs canonical device-group forms.

Deliberately dependency-free: description builders run in the minimal parent
runtime, while the calibrated-policy wrapper (`arm_group.py`) additionally needs
jsonschema.  Keeping the form here means every adapter can declare it without
pulling policy dependencies into the hot describe path.
"""
from ...model import dictionary, struct
from ...protocol import rap_pb2 as pb

#: Reserved group ID for the arm group and its immutable semantics.
ARM_GROUP_SEMANTICS = {'group_type': 'arm', 'physical_frame': False}


def group_devices(devices):
    """Make every arm a child of the single reserved 'arm' group node.

    This is the single source of the arm-group form: exactly one 'arm' node of
    type 'group', with every arm device as its child.  Adapters call it from the
    description path, and the optional ArmGroup policy wrapper calls it again, so
    re-asserting the existing canonical node is idempotent; a non-canonical device
    already squatting on the reserved 'arm' ID still fails closed.
    """
    arms = [d for d in devices if d.type == 'arm']
    if not arms:
        return
    reserved = [d for d in devices if d.instance_id == 'arm']
    if reserved:
        group = reserved[0]
        canonical = (len(reserved) == 1 and group.type == 'group'
                     and dictionary(group.semantics) == ARM_GROUP_SEMANTICS)
        if not canonical:
            raise ValueError('arm group ID is reserved')
        for arm in arms:
            arm.parent_id = 'arm'
        return
    devices.append(pb.Device(instance_id='arm', type='group', parent_id='robot',
        semantics=struct(ARM_GROUP_SEMANTICS)))
    for arm in arms:
        arm.parent_id = 'arm'
