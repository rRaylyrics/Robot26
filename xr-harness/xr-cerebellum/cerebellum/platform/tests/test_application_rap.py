"""Actual v3 wire tests for the application/model layer, without any hardware."""
from copy import deepcopy
import threading
import time

import grpc
import pytest
from google.protobuf.json_format import ParseDict
from google.protobuf.struct_pb2 import Struct
from jsonschema import Draft202012Validator

from action_models.rap import ApplicationRAP,Server,dictionary,digest,INFER_URI
from cerebellum_robot.rap_v3_protocol import rap_pb2 as pb,rap_pb2_grpc as rpc


def option(ident="wall"):
    return dict(id=ident,label=ident,uri="ws://example.test/model",transport="harrix-msgpack",action_horizon=32)


def result(request_id):
    return dict(ok=True,request_id=request_id,actions=[[.1]*14 for _ in range(32)],action_count=32,
        metadata={"model":"wall-x","row_dt_s":.0337},roundtrip_ms=10,rtc_validation={"source_phase_ns":0,"effective_delay":4,"prefix_rows":5},rtc_inference_delay=4)


@pytest.fixture
def service():
    rows=[option(),{**option("other"),"transport":"openpi-msgpack"}];calls=[]
    def infer(model,payload,request_id,cancelled):
        calls.append((model,payload,request_id))
        return result(request_id)
    service=ApplicationRAP(lambda:{"options":rows},lambda ident:"secret",infer=infer,handshake=lambda option,key:{"model":"wall-x"},
        observe=lambda model:dict(state={"left":{},"right":{}},images={"camera_front":"image"}),
        system0=lambda:{"runtime_id":"robot-rap","protocol_version":"3"})
    server=Server(service).start();channel=grpc.insecure_channel(server.address)
    yield service,rpc.RAPStub(channel),rows,calls,server.address
    channel.close();server.close()


def write(stub,ident="wall",request_id="req-1",values=None,cap=None):
    cap=cap or stub.Describe(pb.DescribeRequest(targets=[pb.TargetRef(instance_id="model."+("openpi" if ident=="other" else "wall-x"),capability="infer")])).capabilities[0]
    return pb.WriteInput(request_id=request_id,sequence=1,targets=[pb.WriteTarget(instance_id="model."+("openpi" if ident=="other" else "wall-x"),
        capability="infer",values=ParseDict(values or {"instruction":"hold"},Struct()),
        expected_binding_digest=cap.binding_digest,expected_contract=cap.contract)])


def test_describe_has_real_contracts_stable_identity_and_private_bindings(service):
    _,stub,_,_,_=service;desc=stub.Describe(pb.DescribeRequest())
    assert desc.protocol_version=="3" and len(desc.devices)==3 and len(desc.capabilities)==7
    assert "secret" not in str(desc) and "example.test" not in str(desc)
    contracts={body.identity.uri:body for body in desc.contracts}
    assert len(contracts)==4 and len(desc.resources)==2
    for cap in desc.capabilities:
        body=contracts[cap.contract.uri];value=dictionary(body);value.pop("identity")
        assert cap.contract.digest==digest(value)
        params=dictionary(cap.parameters)
        Draft202012Validator(dictionary(body.parameters_schema)).validate(params)
        def expand(value):
            if isinstance(value,dict):
                if set(value)=={"$parameter"}:return params[value["$parameter"]]
                return {k:expand(v) for k,v in value.items()}
            if isinstance(value,list):return [expand(v) for v in value]
            return value
        assert expand(dictionary(body.template))==dictionary(cap.definition)
    public=[c for c in desc.capabilities if c.capability=="infer"]
    assert public[0].contract==public[1].contract and public[0].binding_digest!=public[1].binding_digest
    assert all(c.identity.scope==desc.runtime_id for c in desc.capabilities)


def test_write_then_read_returns_prediction_and_preserves_source_timestamp(service):
    _,stub,_,calls,_=service
    events=list(stub.Write(iter([write(stub)])))
    assert [e.type for e in events]==["accepted","completed"]
    assert events[-1].operation.status=="succeeded" and dictionary(events[-1].operation.result)["executed"] is False
    request=pb.ReadRequest(targets=[pb.TargetRef(instance_id="model.wall-x",capability="prediction")],
        options=ParseDict({"request_id":"req-1"},Struct()))
    first=list(stub.Read(request))[0];second=list(stub.Read(request))[0]
    assert first.samples[0].timestamp_unix_ns==second.samples[0].timestamp_unix_ns
    output=dictionary(first.samples[0].values)
    assert len(output["prediction"]["steps"])==32 and output["prediction"]["robot_executed"] is False
    assert len(calls)==1
    operation=list(stub.Read(pb.ReadRequest(operation=pb.OperationQuery(request_id="req-1"))))[0].operation
    assert operation.status=="succeeded"


def test_wall_warmup_and_first_prediction_share_the_resolved_device_socket(monkeypatch):
    import io
    from types import SimpleNamespace
    import msgpack
    from PIL import Image
    from websockets.sync.server import serve
    from cerebellum_robot.robot_rpc import RobotRpc
    from cerebellum_robot.vla import _close_persistent_websockets

    monkeypatch.setenv("VLA_PERSISTENT_WS", "1")
    connections = []
    observed = []
    arm = dict(position=[[0.2, 0, 0.3]] * 32, rotation_rpy=[[0, 0, 0]] * 32, gripper=[0.5] * 32)
    reply = msgpack.packb(dict(embodiment="quanta_x1_pro/gripper-g",
        actions={"left_ee": arm, "right_ee": arm}, server_timing={"infer_ms": 5}))

    def handle(ws):
        connections.append(ws.request.headers["Authorization"])
        ws.send(msgpack.packb(dict(model="wall-x", action_horizon=32, row_dt_s=.0337)))
        for message in ws:
            observed.append(msgpack.unpackb(message, raw=False))
            ws.send(reply)

    image = io.BytesIO()
    Image.new("RGB", (32, 24)).save(image, "JPEG")
    views = {key: image.getvalue() for key in ("camera_front", "camera_left", "camera_right")}
    binding = {side: dict(reference_frame="adapter_robot_base", feedback_range=[0, 4])
               for side in ("left", "right")}
    with serve(handle, "127.0.0.1", 0) as wire:
        thread = threading.Thread(target=wire.serve_forever, daemon=True)
        thread.start()
        uri = f"ws://127.0.0.1:{wire.socket.getsockname()[1]}"
        registered = dict(option(), transport="wallx-public-v2")

        def resolve(group, selected, registry):
            return {**selected, "uri": uri, "api_key": "resolved-test-key"}, "test-resolution"

        app = Server(ApplicationRAP(lambda: {"options": [registered]}, lambda ident: "old-key",
            resolve=resolve, credential_for_option=lambda model: model.get("api_key", "old-key"))).start()
        robot = RobotRpc(address="127.0.0.1:1", action_model_rap_address=app.address, action_model_id="wall")
        monkeypatch.setattr(robot._stub, "describe", lambda timeout: SimpleNamespace(runtime_id="robot-a"))
        try:
            assert robot.warmup_action_model(2)["model"] == "wall-x"
            client = robot._get_action_model_client()
            for sequence, (runtime_id, history_scope, reused) in enumerate((
                ("robot-a", "run-a", True), ("robot-a", "run-a", True),
                ("robot-a", "run-b", True), ("robot-b", "run-a", False),
            )):
                state = {side: dict(end_pose=[.2, 0, .3, 0, 0, 0, 1], gripper=.5)
                         for side in binding}
                state["_action_rap_binding"] = dict(runtime_id=runtime_id, arms=binding)
                prediction = client.infer(request_id=f"{runtime_id}-{sequence}", instruction="hold", state=state,
                                          views=views, timeout_s=2, connection_scope=robot.address,
                                          public_history_scope=history_scope)
                attempt, = prediction["transport_timing"]["attempts"]
                assert attempt["connection_reused"] is reused
                assert ("connect_ms" in attempt) == (not reused)
                assert attempt["request_bytes"] > 1000
                assert attempt["response_bytes"] == len(reply)
                assert attempt["reply_wait_ms"] > 0
                assert prediction["server_timing"] == {"infer_ms": 5}
                assert prediction["action_count"] == 32
            assert connections == ["Bearer resolved-test-key"] * 2
            assert len(observed) == 4
            assert [item.get("reset_history") for item in observed] == [True, None, True, True]
            assert all(item["use_history"] is True for item in observed)
        finally:
            _close_persistent_websockets()
            robot.close()
            app.close()
            wire.shutdown()
            thread.join(timeout=2)


def test_exact_replay_reuses_result_and_conflicting_replay_never_infers_again(service):
    _,stub,_,calls,_=service;request=write(stub)
    first=list(stub.Write(iter([request])))[-1]
    second=list(stub.Write(iter([request])))[-1]
    assert second.operation.operation_id==first.operation.operation_id and len(calls)==1
    request.targets[0].values.fields["instruction"].string_value="different"
    with pytest.raises(grpc.RpcError) as error:list(stub.Write(iter([request])))
    assert error.value.code()==grpc.StatusCode.ALREADY_EXISTS and len(calls)==1


def test_changed_provider_binding_fails_before_model_io(service):
    _,stub,rows,calls,_=service;request=write(stub);rows[0]["uri"]="ws://changed.test"
    with pytest.raises(grpc.RpcError) as error:list(stub.Write(iter([request])))
    assert error.value.code()==grpc.StatusCode.FAILED_PRECONDITION and not calls


@pytest.mark.parametrize("mutation",["two_batches","bad_schema","unknown_model"])
def test_invalid_input_rejected_before_upstream_inference(service,mutation):
    _,stub,_,calls,_=service;request=write(stub)
    if mutation=="bad_schema":request.targets[0].values.CopyFrom(ParseDict({"instruction":""},Struct()))
    if mutation=="unknown_model":request.targets[0].instance_id="model.unknown"
    with pytest.raises(grpc.RpcError):list(stub.Write(iter([request,request] if mutation=="two_batches" else [request])))
    assert not calls


def test_input_timeout_does_not_start_model(service):
    _,stub,_,calls,_=service;request=write(stub);request.input_timeout_ms=100
    def inputs():yield request;time.sleep(.25)
    with pytest.raises(grpc.RpcError) as error:list(stub.Write(inputs(),timeout=2))
    assert error.value.code()==grpc.StatusCode.DEADLINE_EXCEEDED and not calls


def test_cancel_operation_and_query_do_not_execute_another_prediction(service):
    adapter,stub,_,_,_=service;started=threading.Event()
    def infer(model,payload,request_id,cancelled):
        started.set()
        while not cancelled():time.sleep(.01)
        raise InterruptedError("cancelled")
    adapter.infer=infer
    call=stub.Write(iter([write(stub)]),timeout=3);assert next(call).type=="accepted"
    consumer=threading.Thread(target=lambda:list(call));consumer.start();assert started.wait(1)
    control=pb.WriteInput(request_id="cancel-1",sequence=1,control=pb.OperationControl(cancel=pb.OperationQuery(request_id="req-1")))
    terminal=list(stub.Write(iter([control]),timeout=2))[-1]
    consumer.join(2)
    assert terminal.operation.control.operation.status=="cancelled"
    queried=list(stub.Read(pb.ReadRequest(operation=pb.OperationQuery(request_id="req-1"))))[0]
    assert queried.operation.status=="cancelled"


@pytest.mark.parametrize("inline", [False, True])
def test_model_client_prediction_delivery_and_request_binding(service, inline):
    from cerebellum_robot.action_rap import Client
    from PIL import Image
    _,_,_,calls,address=service
    client=Client(address,"wall")
    write_call = client.stub.Write
    if not inline:
        # A server predating inline delivery ignores the metadata.
        client.stub.Write = lambda items, timeout, metadata: write_call(items, timeout=timeout)
    try:
        response=client.infer(request_id="client-1",instruction="hold",views={"camera_front":Image.new("RGB",(4,4))},
            state={"left":{},"right":{}},timeout_s=2,api_key="must-never-go-on-rap-wire",
            connection_scope='robot-a',isolated_connection=True)
    finally:client.close()
    assert response["model_rap"]["prediction_delivery"] == ("inline" if inline else "read")
    assert response["model_rap"]["prediction_timestamp_unix_ns"] > 0
    assert response["model_rap"]["service"]=="rap.v3.RAP"
    assert type(response["rtc_validation"]["source_phase_ns"]) is int
    assert type(response["rtc_inference_delay"]) is int
    assert "must-never-go-on-rap-wire" not in str(calls[0][1])
    assert "uri" not in calls[0][1] and "api_key" not in calls[0][1]
    assert calls[0][1]['options']['connection_scope']=='robot-a'
    assert calls[0][1]['options']['isolated_connection'] is True
    assert response['application_timing']['prediction_read_ms']>=0


def test_one_model_device_for_multiple_connections_and_binding_variants(service):
    _,stub,rows,_,_=service
    rows[:]=[option(),{**option('converted'),'profile':{'pose_reference':'init_ee_pose','gripper_convention':'normalized_01'}},
             {**option('cloud'),'uri':'wss://example.test/vla','transport':'wallx-public-v2'}]
    desc=stub.Describe(pb.DescribeRequest())
    assert [d.instance_id for d in desc.devices]==['application','model.wall-x']
    infer=next(c for c in desc.capabilities if c.capability=='infer')
    connections=dictionary(infer.parameters)['model']['connection_choices']
    assert len(connections)==2 and len(connections[0]['variants'])==2


def test_struct_handshake_roundtrip_keeps_strict_rtc_capability_types():
    from cerebellum_robot.action_rap import model_metadata
    from rtc_stream import supports_continuous_rtc
    metadata={'cb_rtc':{'version':1.0,'enabled':True,'r_repr':'master','pin':'row','execution_requires':'dense_rtc_v1','training_d_includes_row_zero':True,'mode':'training_time','future_delay_max':8.0}}
    assert not supports_continuous_rtc(metadata)
    restored=model_metadata(metadata)
    assert supports_continuous_rtc(restored)
    assert type(restored['cb_rtc']['version']) is int and type(restored['cb_rtc']['enabled']) is bool
    assert restored['cb_rtc']['future_delay_max']==8


def test_cached_model_contract_remains_detached_and_rotated_credentials_reject_old_write(service):
    adapter, stub, rows, calls, _ = service
    request = write(stub)
    first = adapter._description()
    first.capabilities[0].binding_digest = 'caller mutation'
    assert adapter._description().capabilities[0].binding_digest != 'caller mutation'
    adapter.credential = lambda ident: 'rotated secret'
    with pytest.raises(grpc.RpcError) as error:
        list(stub.Write(iter([request])))
    assert error.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert not calls
    fresh = write(stub)
    assert list(stub.Write(iter([fresh])))[-1].operation.status == 'succeeded'
    assert len(calls) == 1


def test_admission_reports_wall_and_current_thread_cpu_time(service):
    _, stub, _, _, _ = service
    list(stub.Write(iter([write(stub)])))
    frame = list(stub.Read(pb.ReadRequest(targets=[pb.TargetRef(instance_id='model.wall-x',capability='prediction')],
        options=ParseDict({'request_id':'req-1'},Struct()))))[0]
    timing = dictionary(frame.samples[0].values)['inference']['adapter_timing']
    fields = ['input_wait_ms','registry_catalog_ms','binding_check_ms','payload_validate_ms',
              'connection_resolve_ms','fingerprint_ms','operation_admit_ms','accepted_resume_ms']
    assert all(timing[name] >= 0 for name in fields)
    assert timing['admission_cpu_ms'] >= 0
    assert abs(sum(timing[name] for name in fields)-timing['admission_ms']) < 1


def test_connection_resolution_reuses_only_current_run_and_registry(service):
    from action_models.connection import ConnectionResolver
    from data_sources.run_source import RunSource

    adapter, stub, options, calls, _ = service
    options[:] = [option(), option('matched'), {**option('different'), 'uri': 'ws://other.test'}]

    def source(machine, choice):
        return RunSource.capture(task_id=machine, machine_id=machine, motion_addr='robot:123',
                                 media_stream_base='', profile={'choice': choice})

    active = source('first', 'matched')
    selections = []

    def select(machine, requested, *, registry, profile=None):
        assert requested == 'wall'
        selections.append(machine)
        return (profile['choice'] if profile is not None else registry['options'][0]['id'])

    adapter.resolve = ConnectionResolver(lambda: active, select)

    def infer(index):
        request_id = f'resolution-{index}'
        assert list(stub.Write(iter([write(stub, request_id=request_id)])))[-1].type == 'completed'
        request = pb.ReadRequest(targets=[pb.TargetRef(instance_id='model.wall-x', capability='prediction')],
                                 options=ParseDict({'request_id': request_id}, Struct()))
        frame = next(stub.Read(request))
        return dictionary(frame.samples[0].values)['inference']['adapter_timing']['connection_resolution']

    assert infer(1)['cache'] == 'miss'
    assert infer(2)['cache'] == 'hit'
    assert selections == ['first']
    assert [row[0]['id'] for row in calls] == ['matched', 'matched']
    options[1]['label'] = 'edited'
    assert infer(3)['cache'] == 'miss'
    active = source('second', 'different')
    assert infer(4)['cache'] == 'miss'
    # A compatible choice from a different endpoint cannot silently route there.
    assert calls[-1][0]['id'] == 'wall'
    active = None
    assert infer(5)['cache'] == infer(6)['cache'] == 'live'
    assert selections == ['first', 'first', 'second', None, None]


def test_model_image_requirements_are_source_owned_and_struct_numbers_are_restored(monkeypatch):
    from action_models.rap import model_contract
    from cerebellum_robot.action_rap import model_image_policy
    monkeypatch.delenv('CEREBELLUM_VLA_PRE_RESIZE_QUALITY', raising=False)
    monkeypatch.delenv('CEREBELLUM_VLA_PRE_RESIZE', raising=False)
    wall=model_contract(option())
    wall['image_policy']['quality']=75.0
    wall['image_policy']['view_sizes']['camera_front']=[256.0,128.0]
    assert model_image_policy(wall)['view_sizes']['camera_front']==[256,128]
    assert model_image_policy(wall)['quality']==75
    future=model_contract({**option(),'model_family':'WAM'})
    assert model_image_policy(future)=={'view_sizes':{},'quality':90}
    monkeypatch.setenv('CEREBELLUM_VLA_PRE_RESIZE','0')
    assert model_image_policy(wall)=={'view_sizes':{},'quality':90}
