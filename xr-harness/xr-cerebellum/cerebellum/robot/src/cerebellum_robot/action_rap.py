"""Client for platform-owned RAP action models; no model URL/key on this wire."""
import base64
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import os
import time

import grpc
from google.protobuf.json_format import MessageToDict, ParseDict
from google.protobuf.struct_pb2 import Struct
from .rap_v3_protocol import rap_pb2 as pb, rap_pb2_grpc as rpc

_workers=ThreadPoolExecutor(max_workers=8,thread_name_prefix="model-rap-client")


def model_image_policy(contract, *, rtc=False):
    """Model-owned image requirements; absence means preserve source dimensions."""
    policy = dict(contract.get('image_policy') or {})
    legacy = policy.get('compatibility') == 'wall-x-harrix-v1'
    sizes = policy.get('view_sizes') or {}
    quality = policy.get('quality', 90)
    if legacy:
        if os.environ.get('CEREBELLUM_VLA_PRE_RESIZE', '1').lower() in ('0','false','no','off'):
            sizes, quality = {}, 90
        else:
            override = os.environ.get('CEREBELLUM_VLA_PRE_RESIZE_QUALITY')
            if override is not None:
                quality = int(override)
    if isinstance(quality, bool) or not isinstance(quality, (int,float)) or int(quality) != quality or not 1 <= quality <= 100:
        raise ValueError('invalid model JPEG quality')
    normalized = {}
    for name, size in sizes.items():
        if (not isinstance(size,(list,tuple)) or len(size)!=2
                or any(isinstance(n,bool) or not isinstance(n,(int,float)) or int(n)!=n or not 1<=n<=4096 for n in size)):
            raise ValueError('invalid model image dimensions')
        normalized[name] = [int(n) for n in size]
    width = policy.get('width')
    if width is not None and (isinstance(width, bool) or not isinstance(width, (int, float))
                              or not 1 <= width <= 4096 or int(width) != width or normalized):
        raise ValueError('invalid model JPEG width')
    if policy.get('sync_native_jpeg') and not rtc:
        # Zero requests native JPEG bytes from the paired capture service.
        width = 0
    return {'view_sizes': normalized, 'quality': int(quality),
            **({'image_width': int(width)} if width is not None else {})}


def model_uses_device_binding(contract):
    from .action_public import ROBODOJO_ARX5
    return (contract.get('pose_reference') == 'embodiment_body'
            or (contract.get('source_embodiment') == ROBODOJO_ARX5
                and contract.get('pose_reference') == 'environment_world'))


def model_metadata(value):
    """Restore schema integer fields lost by protobuf Struct's double encoding."""
    groups={None:("action_horizon","action_dim","valid_rows","trained_max_inference_delay"),
        "rtc":("version","max_inference_delay","trained_max_inference_delay","num_flow_steps","valid_last_index"),
        "cb_rtc":("version","valid_rows","future_delay_max","extended_future_delay_max","trained_future_delay_max","max_concurrent_robots"),
        "application_rtc":("max_inference_delay", "trigger_steps")}
    for group,keys in groups.items():
        target=value if group is None else value.get(group)
        if not isinstance(target,dict):continue
        for key in keys:
            number=target.get(key)
            if isinstance(number,float) and number.is_integer():target[key]=int(number)
    app = value.get('application_rtc')
    if (isinstance(app, dict) and app.get('protocol') == 'wallx_public_v2'
            and 'execution_requires' not in app):
        # Rolling upgrade from applications that only returned the dialect tag.
        from .action_public import rtc_contract
        contract = rtc_contract()
        if all(app.get(key) == contract[key] for key in ('action_dt_s', 'max_inference_delay')):
            value['application_rtc'] = {**contract, **app}
    return value


class Client:
    def __init__(self,address,model_id):
        self.model_id=model_id
        self.channel=grpc.insecure_channel(address,options=[("grpc.max_receive_message_length",64*1024*1024),
            ("grpc.max_send_message_length",64*1024*1024)])
        self.stub=rpc.RAPStub(self.channel)
        self.capability=None

    def close(self):
        self.channel.close()

    def describe(self, timeout_s=5):
        from .vla import VLAProtocolError
        description=self.stub.Describe(pb.DescribeRequest(profile="rap://cerebellum/action-model/infer/v1"),timeout=timeout_s)
        candidates=[]
        for capability in description.capabilities:
            model=MessageToDict(capability.parameters,preserving_proto_field_name=True).get("model",{})
            ids=[variant["backend_id"] for connection in model.get("connection_choices",[]) for variant in connection.get("variants",[])]
            if self.model_id in ids or self.model_id==model.get("id"):candidates.append(capability)
        if description.protocol_version!="3" or len(candidates)!=1:
            raise VLAProtocolError("application RAP did not declare the selected model")
        capability=candidates[0]
        model=MessageToDict(capability.parameters,preserving_proto_field_name=True).get('model',{})
        variants=[v for connection in model.get('connection_choices',[]) for v in connection.get('variants',[])]
        variant=next((v for v in variants if v['backend_id']==self.model_id),variants[0] if variants else {})
        self.transport=variant.get('transport')
        self.action_contract=variant.get('action_contract') or {}
        self.capability=capability
        return variant

    def warmup(self,timeout_s=5, *, connection_scope="", device_runtime_id=None):
        variant = self.describe(timeout_s)
        contract = variant.get('action_contract') or {}
        if device_runtime_id is not None and model_uses_device_binding(contract):
            connection_scope = device_runtime_id()
        options = {"connection_id": self.model_id}
        if connection_scope:
            options["connection_scope"] = connection_scope
        frames=list(self.stub.Read(pb.ReadRequest(targets=[pb.TargetRef(instance_id=self.capability.instance_id,capability="connection")],
            options=ParseDict(options,Struct())),timeout=timeout_s+1))
        metadata=MessageToDict(frames[0].samples[0].values,preserving_proto_field_name=True) if frames and frames[0].samples else {}
        metadata=model_metadata(metadata)
        return {**metadata, **({'action_dt':contract['row_dt_s']} if contract.get('row_dt_s') else {}),
                **({'action_horizon':variant['action_horizon']} if variant.get('action_horizon') else {})}

    def infer(self,**kwargs):
        from .vla import VLAProtocolError,VLARequestPreempted,_jsonable,_view_bytes,_transcode_view_bytes,_resize_jpeg_for_vla
        timeout=float(kwargs.get("timeout_s",60));cancel=kwargs.get("cancel_check")
        started=time.monotonic()
        request_id=kwargs["request_id"]
        target=None
        try:
            if self.capability is None:self.describe(min(timeout,5))
            cap=self.capability
            target=pb.TargetRef(instance_id=cap.instance_id,capability="infer")
            images={}
            image_preparation={}
            policy=model_image_policy(self.action_contract)
            for name,value in kwargs['views'].items():
                quality = int(kwargs.get("image_quality") or policy["quality"])
                data=_transcode_view_bytes(_view_bytes(name,value,quality),'base64_jpeg',quality)
                from PIL import Image
                import io, hashlib
                with Image.open(io.BytesIO(data)) as image:
                    source_size=image.size
                    view_target=policy['view_sizes'].get(name)
                    resized=bool(view_target and (image.width>view_target[0] or image.height>view_target[1]))
                    if resized:
                        output=io.BytesIO()
                        image.convert('RGB').resize(view_target,Image.Resampling.BICUBIC).save(
                            output,format='JPEG',quality=policy['quality'])
                        data=output.getvalue()
                    image_preparation[name]={'source_size':list(source_size),
                        'input_size':list(view_target) if resized else list(source_size),
                        'resized':resized,'input_sha256':hashlib.sha256(data).hexdigest()}
                images[name]=base64.b64encode(data).decode()
            knobs={key:kwargs[key] for key in ("timeout_s","image_quality","skip_first_step","max_action_steps","use_rtc","connection_scope",
                                    "isolated_connection","public_history_scope")
                   if kwargs.get(key) is not None}
            profile = kwargs.get("profile") or {}
            if profile.get("action_contract_digest"):
                from .vla_profile import resolve_profile
                knobs.update(action_contract_digest=profile["action_contract_digest"],
                             pose_reference=resolve_profile(profile)["pose_reference"])
            rtc={key:kwargs[key] for key in ("prev_action_chunk","inference_delay","s_model","execute_horizon","num_flow_steps",
                "predict_action_offset","max_inference_delay") if kwargs.get(key) is not None}
            if kwargs.get("rtc_mode"):rtc["mode"]=kwargs["rtc_mode"]
            if rtc:knobs["rtc"]=_jsonable(rtc)
            state=dict(kwargs["state"])
            binding=state.pop("_action_rap_binding",None)
            payload=dict(connection_id=self.model_id,instruction=kwargs["instruction"],observation=dict(state=_jsonable(state),images=images,
                provenance={'image_preparation':image_preparation}),options=knobs)
            if binding is not None:payload["observation"]["rap_binding"]=_jsonable(binding)
            for key in ("task","prompt_variant"):
                if kwargs.get(key) is not None:payload[key]=kwargs[key]
            request=pb.WriteInput(request_id=request_id,sequence=1,targets=[pb.WriteTarget(
                instance_id=target.instance_id,capability=target.capability,values=ParseDict(payload,Struct()),
                expected_binding_digest=cap.binding_digest,expected_contract=cap.contract)])
            encoded_at=time.monotonic()
            call=self.stub.Write(iter([request]), timeout=timeout+5,
                                 metadata=(("x-cerebellum-prediction", "inline-v1"),))
            def consume():
                terminal=None
                for event in call:
                    if event.type in ("completed","failed","cancelled"):terminal=event
                return terminal
            pending=_workers.submit(consume)
            deadline=time.monotonic()+timeout+5
            while True:
                reason=cancel() if cancel else None
                if reason:
                    call.cancel();raise VLARequestPreempted(reason)
                if time.monotonic()>deadline:
                    call.cancel();raise VLAProtocolError("application RAP inference deadline exceeded")
                try:terminal=pending.result(timeout=.05);break
                except TimeoutError:continue
            if terminal is None or terminal.type!="completed" or terminal.operation.status!="succeeded":
                raise VLAProtocolError(terminal.operation.error if terminal else "model operation ended without terminal result")
            predicted_at=time.monotonic()
            receipt = terminal.operation.result
            inline = "prediction_sample" in receipt
            if inline:
                sample_values = receipt.fields["prediction_sample"].struct_value
                timestamp_ns = int(receipt["prediction_timestamp_unix_ns"])
            else:
                frames = list(self.stub.Read(pb.ReadRequest(
                    targets=[pb.TargetRef(instance_id=target.instance_id, capability="prediction")],
                    options=ParseDict({"request_id":request_id}, Struct())), timeout=5))
                if len(frames) != 1 or len(frames[0].samples) != 1:
                    raise VLAProtocolError("model prediction Read must return one sample")
                sample = frames[0].samples[0]
                sample_values, timestamp_ns = sample.values, sample.timestamp_unix_ns
            decoding_at = time.monotonic()
            output = MessageToDict(sample_values, preserving_proto_field_name=True)
            if output.get("request_id")!=request_id:
                raise VLAProtocolError("model prediction request identity mismatch")
            if knobs.get("action_contract_digest") and (
                    output["prediction"].get("pose_reference") != knobs["pose_reference"]):
                raise VLAProtocolError("prediction frame differs from the admitted RAP observation frame")
            result=output["inference"]
            result["metadata"]=model_metadata(result.get("metadata") or {})
            # Struct numbers are doubles; restore the integer fields required
            # by the RTC command contract without coercing arbitrary values.
            for key in ("action_count", "rtc_s_model", "rtc_inference_delay"):
                value=result.get(key)
                if isinstance(value,float) and value.is_integer():result[key]=int(value)
            validation=result.get("rtc_validation") or {}
            for key in ("source_phase_ns", "effective_delay", "prefix_rows"):
                value=validation.get(key)
                if isinstance(value,float) and value.is_integer():validation[key]=int(value)
            result["model_rap"]={"service":"rap.v3.RAP","instance_id":target.instance_id,
                "contract":MessageToDict(cap.contract,preserving_proto_field_name=True),"binding_digest":cap.binding_digest,
                "operation_id":terminal.operation.operation_id,"prediction_timestamp_unix_ns":timestamp_ns,
                "prediction_delivery":"inline" if inline else "read"}
            result["prediction"]=output["prediction"]
            result["application_roundtrip_ms"]=(time.monotonic()-started)*1000
            result["application_timing"]={"request_prepare_ms":(encoded_at-started)*1000,
                "infer_operation_ms":(predicted_at-encoded_at)*1000,
                "prediction_read_ms":0.0 if inline else (decoding_at-predicted_at)*1000,
                "prediction_decode_ms":(time.monotonic()-decoding_at)*1000}
            from .rtc_budget import application_contract, evaluate
            rtc_contract = application_contract(result['metadata'])
            if rtc_contract is not None:
                result['rtc_adaptation'] = evaluate(result['application_roundtrip_ms'], rtc_contract)
            return result
        except grpc.RpcError as exc:
            raise VLAProtocolError(f"application RAP {exc.code().name}: {exc.details()}") from exc
