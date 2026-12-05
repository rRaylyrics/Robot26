"""Method schemas come only from this package's current RAP protocol."""
from google.protobuf import descriptor_pb2, message_factory
from google.protobuf.descriptor import FieldDescriptor as F
from ..protocol import rap_pb2 as pb

NOTES = {
    'RAP.Describe': '设备树、读写能力、schema、契约、依赖与资源。',
    'RAP.Write': '一条或多条输入共用一个双向流；返回实时反馈；取消原流结束操作。',
    'RAP.Read': '统一读取状态、图像、音频和运行状态；ONCE / CONTINUOUS。',
}
EXAMPLES = {
    'RAP.Write': [{'request_id': '', 'sequence': '1', 'targets': []}],
    'RAP.Read': {'targets': [], 'mode': 'ONCE'},
}

def schema(desc,depth=0):
    fields=[]
    for f in desc.fields:
        kind='string' if f.type in (F.TYPE_STRING,F.TYPE_BYTES) else 'boolean' if f.type==F.TYPE_BOOL else 'number' if f.type in (F.TYPE_DOUBLE,F.TYPE_FLOAT) else 'integer'
        if f.type==F.TYPE_ENUM:kind='enum'
        if f.type in (F.TYPE_INT64,F.TYPE_UINT64,F.TYPE_SINT64,F.TYPE_FIXED64,F.TYPE_SFIXED64):kind='string'
        if f.type==F.TYPE_MESSAGE or f.is_repeated:kind='json'
        item={'name':f.name,'json_name':f.json_name,'number':f.number,'kind':kind,'repeated':f.is_repeated,'presence':f.has_presence,
              'type':f.message_type.full_name if f.message_type else f.enum_type.full_name if f.enum_type else descriptor_pb2.FieldDescriptorProto.Type.Name(f.type).removeprefix('TYPE_').lower()}
        if f.type==F.TYPE_BYTES:item['encoding']='base64'
        if f.enum_type:item['values']=[x.name for x in f.enum_type.values]
        if f.containing_oneof:item['oneof']=f.containing_oneof.name
        if f.message_type and depth<3 and f.message_type.full_name not in ('google.protobuf.Struct','google.protobuf.Value'):
            item['fields']=schema(f.message_type,depth+1)
        fields.append(item)
    return fields


def methods():
    result = {}
    for service in pb.DESCRIPTOR.services_by_name.values():
        for method in service.methods:
            name = service.name + '.' + method.name
            key = service.full_name + '/' + method.name
            info = dict(key=key, name=method.name, group=service.name,
                        service=service.full_name, description=NOTES[name],
                        read_only=method.name != 'Write',
                        client_stream=method.client_streaming, server_stream=method.server_streaming,
                        request_type=method.input_type.full_name, response_type=method.output_type.full_name,
                        fields=schema(method.input_type), response_fields=schema(method.output_type),
                        example=EXAMPLES.get(name, {}), source='rap/protocol/rap.proto')
            result[key] = (message_factory.GetMessageClass(method.input_type),
                           message_factory.GetMessageClass(method.output_type), info)
    return result

METHODS = methods()
