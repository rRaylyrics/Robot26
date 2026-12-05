"""Minimal protobuf types for the robot's built-in SDK Server.

The production image exposes gRPC reflection, but several registered services
do not publish their file descriptors through reflection.  The vendor image
also does not contain Python stubs.  These dynamic messages reproduce only the
wire fields used by :class:`VendorSdkBackend`; they are intentionally not a
copy of the complete vendor SDK.
"""

from __future__ import annotations

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory


_TYPE = descriptor_pb2.FieldDescriptorProto


def _build_messages():
    file_descriptor = descriptor_pb2.FileDescriptorProto()
    file_descriptor.name = "native_sdk_backend.proto"
    file_descriptor.package = "robocontrol.native_sdk"
    file_descriptor.syntax = "proto3"

    def add_message(name, fields):
        message = file_descriptor.message_type.add()
        message.name = name
        for field_spec in fields:
            field_name, number, field_type, repeated, type_name = field_spec
            field = message.field.add()
            field.name = field_name
            field.number = number
            field.label = (
                _TYPE.LABEL_REPEATED if repeated else _TYPE.LABEL_OPTIONAL
            )
            field.type = field_type
            if type_name:
                field.type_name = type_name

    def primitive(name, number, field_type, repeated=False):
        return name, number, field_type, repeated, ""

    def nested(name, number, type_name, repeated=False):
        return name, number, _TYPE.TYPE_MESSAGE, repeated, (
            f".robocontrol.native_sdk.{type_name}"
        )

    add_message("Empty", [])
    add_message(
        "Time",
        [
            primitive("sec", 1, _TYPE.TYPE_INT32),
            primitive("nanosec", 2, _TYPE.TYPE_UINT32),
        ],
    )
    add_message(
        "Header",
        [nested("stamp", 1, "Time"), primitive("frame_id", 2, _TYPE.TYPE_STRING)],
    )
    add_message(
        "Point",
        [
            primitive("x", 1, _TYPE.TYPE_DOUBLE),
            primitive("y", 2, _TYPE.TYPE_DOUBLE),
            primitive("z", 3, _TYPE.TYPE_DOUBLE),
        ],
    )
    add_message(
        "Quaternion",
        [
            primitive("x", 1, _TYPE.TYPE_DOUBLE),
            primitive("y", 2, _TYPE.TYPE_DOUBLE),
            primitive("z", 3, _TYPE.TYPE_DOUBLE),
            primitive("w", 4, _TYPE.TYPE_DOUBLE),
        ],
    )
    add_message(
        "Pose",
        [nested("position", 1, "Point"), nested("orientation", 2, "Quaternion")],
    )
    add_message(
        "PoseStamped",
        [nested("header", 1, "Header"), nested("pose", 2, "Pose")],
    )
    add_message(
        "Vector3",
        [
            primitive("x", 1, _TYPE.TYPE_DOUBLE),
            primitive("y", 2, _TYPE.TYPE_DOUBLE),
            primitive("z", 3, _TYPE.TYPE_DOUBLE),
        ],
    )
    add_message(
        "Wrench",
        [nested("force", 1, "Vector3"), nested("torque", 2, "Vector3")],
    )
    add_message(
        "WrenchStamped",
        [nested("header", 1, "Header"), nested("wrench", 2, "Wrench")],
    )
    add_message(
        "JointState",
        [
            nested("header", 1, "Header"),
            primitive("name", 2, _TYPE.TYPE_STRING, repeated=True),
            primitive("position", 3, _TYPE.TYPE_DOUBLE, repeated=True),
            primitive("velocity", 4, _TYPE.TYPE_DOUBLE, repeated=True),
            primitive("effort", 5, _TYPE.TYPE_DOUBLE, repeated=True),
        ],
    )
    add_message(
        "CompressedImage",
        [
            nested("header", 1, "Header"),
            primitive("format", 2, _TYPE.TYPE_STRING),
            primitive("data", 3, _TYPE.TYPE_BYTES),
        ],
    )
    add_message(
        "GripperPosition",
        [nested("header", 1, "Header"), primitive("position", 2, _TYPE.TYPE_FLOAT)],
    )
    add_message(
        "ExecutionResult",
        [
            primitive("is_success", 1, _TYPE.TYPE_BOOL),
            primitive("error_message", 2, _TYPE.TYPE_STRING),
            # The vendor field is an enum. int32 has the same protobuf wire type.
            primitive("error_code", 3, _TYPE.TYPE_INT32),
        ],
    )
    add_message(
        "HeartbeatRequest",
        [primitive("client_id", 1, _TYPE.TYPE_STRING)],
    )
    add_message(
        "HeartbeatResponse",
        [primitive("success", 1, _TYPE.TYPE_BOOL)],
    )
    add_message("RobotModeParam", [primitive("mode", 1, _TYPE.TYPE_INT32)])
    add_message(
        "ManipulatorControlModeParam",
        [primitive("mode", 1, _TYPE.TYPE_INT32)],
    )

    pool = descriptor_pool.DescriptorPool()
    pool.Add(file_descriptor)

    def message_class(name):
        descriptor = pool.FindMessageTypeByName(
            f"robocontrol.native_sdk.{name}"
        )
        get_message_class = getattr(message_factory, "GetMessageClass", None)
        if get_message_class is not None:
            return get_message_class(descriptor)
        # The robot image also exists with protobuf 3.20, whose equivalent
        # dynamic-message API lives on MessageFactory.
        return message_factory.MessageFactory(pool).GetPrototype(descriptor)

    names = (
        "Empty",
        "Time",
        "Header",
        "Point",
        "Quaternion",
        "Pose",
        "PoseStamped",
        "Vector3",
        "Wrench",
        "WrenchStamped",
        "JointState",
        "CompressedImage",
        "GripperPosition",
        "ExecutionResult",
        "HeartbeatRequest",
        "HeartbeatResponse",
        "RobotModeParam",
        "ManipulatorControlModeParam",
    )
    return {name: message_class(name) for name in names}


MESSAGES = _build_messages()
globals().update(MESSAGES)


SDK_WORK_MODE = 3
MANIPULATOR_END_POSE = 0


def rpc(channel, path: str, response_type):
    """Create a unary SDK call without relying on server reflection."""

    return channel.unary_unary(
        path,
        request_serializer=lambda message: message.SerializeToString(),
        response_deserializer=response_type.FromString,
    )
