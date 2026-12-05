"""Keep the vendored client bindings separate from the platform RAP bindings.

Only Python descriptor names change. Field numbers, serialization and gRPC
method paths remain those of RAP v3; Google well-known types remain shared.
The platform can therefore retain its RTC client while this MCP uses PlanAction.
"""
from google.protobuf import descriptor_pb2, descriptor_pool


def add_serialized_file(data: bytes):
    proto = descriptor_pb2.FileDescriptorProto.FromString(data)
    if proto.name != 'rap/protocol/rap.proto' or proto.package != 'rap.v3':
        raise ValueError('Unexpected vendored RAP descriptor')
    proto.name = 'cerebellum_robot/rap_v3_protocol/rap.proto'
    proto.package = 'cerebellum_robot.rap.v3'

    def rename(value):
        prefix = '.rap.v3.'
        return '.cerebellum_robot.rap.v3.' + value[len(prefix):] if value.startswith(prefix) else value

    def message(item):
        for field in list(item.field) + list(item.extension):
            if field.type_name:
                field.type_name = rename(field.type_name)
            if field.extendee:
                field.extendee = rename(field.extendee)
        for nested in item.nested_type:
            message(nested)

    for item in proto.message_type:
        message(item)
    for service in proto.service:
        for method in service.method:
            method.input_type = rename(method.input_type)
            method.output_type = rename(method.output_type)
    return descriptor_pool.Default().AddSerializedFile(proto.SerializeToString())
