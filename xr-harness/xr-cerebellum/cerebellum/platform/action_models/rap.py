"""The Cerebellum application RAP: model discovery, inference and predictions.

This is a real rap.v3.RAP service using the shared wire bindings. Model protocol
drivers remain inside the platform; robot reads/writes remain owned by System0.
No RAP runtime/hardware implementation is imported or copied here.
"""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import json
import queue
from pathlib import Path
import threading
import time
import uuid

import grpc
from google.protobuf.json_format import MessageToDict, ParseDict
from google.protobuf.struct_pb2 import Struct
from jsonschema import Draft202012Validator

from cerebellum_robot.action_catalog import catalog
from cerebellum_robot.rap_v3_protocol import rap_pb2 as pb, rap_pb2_grpc as rpc

INFER_URI = "rap://cerebellum/action-model/infer/v1"
PREDICTION_URI = "rap://cerebellum/action-model/prediction/v1"
CONNECTION_URI = "rap://cerebellum/action-model/connection/v1"
SYSTEM0_URI = "rap://cerebellum/application/system0/v1"
IMPLEMENTATION = "cerebellum.action_models.rap.v1"
IMPLEMENTATION_REVISION = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
SUPPORTED_TRANSPORTS = {"harrix-msgpack","wallx-unified","wallx-public-v2","openpi-msgpack","openpi-joint14"}
MAX_MESSAGE = 64 * 1024 * 1024
SCHEMA = {"type": "object", "additionalProperties": False,
    "required": ["instruction"], "properties": {
        "connection_id": {"type":"string"},
        "instruction": {"type": "string", "minLength": 1, "maxLength": 1000},
        "task": {"type": "string", "maxLength": 1000},
        "prompt_variant": {"type": "string"},
        "observation": {"type": "object", "additionalProperties": False,
            "required": ["state", "images"], "properties": {
                "state": {"type": "object"},
                "images": {"type": "object", "minProperties": 1,
                    "additionalProperties": {"type": "string", "minLength": 1}},
                "provenance": {"type": "object"}, "rap_binding": {"type":"object"}}},
        "options": {"type": "object", "additionalProperties": False, "properties": {
            "timeout_s": {"type": "number", "minimum": .1, "maximum": 1800},
            "image_quality": {"type": "integer", "minimum": 1, "maximum": 100},
            "skip_first_step": {"type": "boolean"},
            "action_contract_digest": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
            "pose_reference": {"enum": ["native", "init_ee_pose"]},
            "connection_scope": {"type":"string","maxLength":256},
            "public_history_scope": {"type": "string", "maxLength": 256},
            "isolated_connection": {"type":"boolean"},
            "max_action_steps": {"type": "integer", "minimum": 1, "maximum": 256},
            "use_rtc": {"type": "boolean"}, "rtc": {"type": "object"}}}}}


def dictionary(value):
    return MessageToDict(value, preserving_proto_field_name=True)


def struct(value):
    # Refuse NaN rather than serializing a prediction that looks executable.
    json.dumps(value, allow_nan=False)
    return ParseDict(value, Struct())


def digest(value):
    return "sha256:" + hashlib.sha256(json.dumps(value, sort_keys=True,
        ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def model_instance(backend_id):
    return "model." + backend_id


def model_contract(option):
    """Model-space facts, independent of any selected robot or joint limits."""
    from cerebellum_robot.vla_profile import observation_references, resolve_profile
    spec=resolve_profile({k:option[k] for k in ("preset","profile") if k in option})
    value=dict(space="end_effector_pose",layout="dual_arm_xyz_rpy_gripper",position_unit="m",angle_unit="rad",
        pose_reference=spec["pose_reference"],gripper_convention=spec["gripper_convention"],
        gripper_calibration=spec["gripper_calibration"],views=spec["views"])
    references = observation_references(option)
    if references and not option.get("action_contract_digest"):
        value.update(pose_reference="observation", observation_references=references)
    from cerebellum_robot.action_catalog import source_id
    if (option.get("transport", "harrix-msgpack") == "harrix-msgpack"
            and source_id(option) == 'wall-x'):
        from cerebellum_robot.vla import _PREENCODE_TARGETS
        value['image_policy'] = {'format': 'JPEG', 'quality': 75,
            'view_sizes': {key: list(size) for key, size in _PREENCODE_TARGETS.items()},
            'compatibility': 'wall-x-harrix-v1'}
    if option.get("transport")=="wallx-public-v2":
        from cerebellum_robot.action_public import CAMERA_WIDTH, GRIPPER_MAX, JPEG_QUALITY, ROBODOJO_ARX5, ROW_DT_S
        embodiment=option.get("embodiment","quanta_x1_pro/gripper-g")
        value.update(pose_reference="embodiment_body",source_embodiment=embodiment,row_dt_s=ROW_DT_S,
            gripper_convention="source_native_radians",image_policy={
                'format': 'JPEG', 'width': CAMERA_WIDTH, 'resize': 'preserve_aspect', 'sync_native_jpeg': True,
                'quality': JPEG_QUALITY, 'view_sizes': {}})
        if embodiment == ROBODOJO_ARX5:
            value.update(pose_reference="environment_world", gripper_convention="normalized_0_1")
        if embodiment=='auto':value['embodiment_profiles']={key:[0,maximum] for key,maximum in GRIPPER_MAX.items()}
        else:value['gripper_range']=[0,GRIPPER_MAX[embodiment]]
    elif option.get("transport")=="openpi-joint14":
        value.update(space="joint_position",layout="dual_arm_joint6_gripper",position_unit="rad")
    return value


class ApplicationRAP(rpc.RAPServicer):
    """Single-batch, cancellable model operations with bounded result retention."""
    def __init__(self, registry, credential, *, infer=None, observe=None, system0=None, resolve=None, handshake=None, retention=32, runtime_id=None, credential_for_option=None):
        self.registry, self.credential = registry, credential
        self.credential_for_option = credential_for_option or (lambda option: self.credential(option["id"]))
        self.capabilities = OrderedDict()
        self.infer = infer or self._infer
        from cerebellum_robot import vla
        driver_root = Path(vla.__file__).parent
        self.driver_revision = digest({name: hashlib.sha256((driver_root / name).read_bytes()).hexdigest()
            for name in ("vla.py", "vla_profile.py", "action_public.py", "action_binding.py", "action_catalog.py")})
        self.observe, self.system0, self.resolve = observe, system0, resolve
        self.handshake = handshake
        self.runtime_id = runtime_id or "cerebellum.application." + uuid.uuid4().hex
        self.retention = retention
        self.records = OrderedDict()
        self.controls = OrderedDict()
        self.condition = threading.Condition(threading.RLock())
        self.closed = threading.Event()

    def _capability(self, option, name):
        # Revalidate credentials and the full live option on every call. Only
        # immutable schema/contract construction is cached, never admission.
        credentials = [digest(self.credential_for_option(v)) for v in option["variants"]] if option else []
        key = digest({"name": name, "option": option, "credentials": credentials,
                      "driver": self.driver_revision, "runtime": self.runtime_id,
                      "implementation": IMPLEMENTATION_REVISION})
        with self.condition:
            cached = self.capabilities.get(key)
            if cached is not None:
                self.capabilities.move_to_end(key)
        if cached is not None:
            return pb.CapabilityInstance.FromString(cached[0]), pb.PublicContract.FromString(cached[1])
        cap, contract = self._build_capability(option, name, credentials)
        with self.condition:
            self.capabilities[key] = (cap.SerializeToString(), contract.SerializeToString())
            while len(self.capabilities) > 64:
                self.capabilities.popitem(last=False)
        return cap, contract

    def _build_capability(self, option, name, credentials):
        ident = model_instance(option["id"]) if option else "application"
        if name == "infer":
            definition = pb.CapabilityDefinition(profile=INFER_URI, access="write", kind="service",
                summary="Generate an action prediction; never execute robot motion",
                input=struct(SCHEMA), output=struct({"type":"object", "required":["request_id", "action_count", "executed"],
                    "properties":{"request_id":{"type":"string"},"action_count":{"type":"integer"},"executed":{"const":False}}}),
                semantics=struct({"single_batch":True,"completion":"prediction_available", "robot_execution":False,
                    "input_encoding":"JPEG base64; state from RAP", "cancellation":"cancel inference and discard its late result",
                    "model":{"$parameter":"model"}}))
        elif name == "connection":
            definition = pb.CapabilityDefinition(profile=CONNECTION_URI, access="read", kind="state",
                summary="Read the model service handshake through its private adapter",
                output=struct({"type":"object"}), read_options=struct({"type":"object", "properties":{
                    "connection_id":{"type":"string"}, "connection_scope":{"type":"string","maxLength":512}}}),
                semantics=struct({"model":{"$parameter":"model"},"timestamp_source":"observed"}))
        elif name == "prediction":
            definition = pb.CapabilityDefinition(profile=PREDICTION_URI, access="read", kind="state",
                summary="Read a retained prediction by request_id", output=struct({"type":"object",
                    "required":["request_id","prediction","inference"], "properties":{"request_id":{"type":"string"},
                    "prediction":{"type":"object"},"inference":{"type":"object"}}}),
                read_options=struct({"type":"object", "additionalProperties":False,
                    "properties":{"request_id":{"type":"string"}}}),
                semantics=struct({"max_rate_hz":5,"timestamps":"prediction completion; never relabeled at Read", "model":{"$parameter":"model"}}))
        else:
            definition = pb.CapabilityDefinition(profile=SYSTEM0_URI, access="read", kind="state",
                summary="Selected System0 RAP handshake and application bindings",
                output=struct({"type":"object"}), semantics=struct({"max_rate_hz":5}))
        template = dictionary(definition)
        parameter = {k:deepcopy(option[k]) for k in ("id","transport","preset","profile","embodiment","action_horizon","rtc") if k in (option or {})}
        if option:
            parameter={"id":option["id"],"label":option["label"],"connection_choices":[
                {"id":c["id"],"label":c["label"],"variants":[{"backend_id":v["id"],"transport":v.get("transport","harrix-msgpack"),"action_horizon":v.get("action_horizon"),
                    "action_contract":model_contract(v)} for v in c["variants"]]} for c in option["connections"]]}
        if option:
            params = {"model":parameter}
            parameter_schema = {"type":"object","additionalProperties":False,"required":["model"],"properties":{"model":{"type":"object"}}}
        else:
            params, parameter_schema = {}, {"type":"object","additionalProperties":False}
        contract = pb.PublicContract(template=struct(template),parameters_schema=struct(parameter_schema),
            interaction="operation" if name=="infer" else "state",maturity="draft")
        contract.identity.uri = definition.profile
        body=dictionary(contract);body.pop("identity",None)
        contract.identity.digest = digest(body)
        if option:
            definition.semantics.CopyFrom(struct({**dictionary(definition.semantics),"model":parameter}))
        cap = pb.CapabilityInstance(instance_id=ident,capability=name,definition=definition,
            verification="untested",contract=contract.identity,parameters=struct(params),dependencies_complete=False,
            identity=pb.Identity(scope=self.runtime_id,local_id=ident+"/"+name),
            binding=pb.BindingIdentity(implementation=IMPLEMENTATION,revision=IMPLEMENTATION_REVISION))
        if name=="infer":
            resource=pb.ControlResource(key=ident+".inference",authority=self.runtime_id,sharing="exclusive",
                identity=pb.Identity(scope=self.runtime_id,local_id=ident+"/resource/inference"))
            cap.resources.append(resource.key)
            cap.binding.resources.append(resource)
        elif name=="prediction":
            source,_=self._capability(option,"infer")
            ref=pb.TargetRef(instance_id=ident,capability="infer")
            cap.dependencies.add(target=ref,reason="Retained prediction produced by this model inference binding")
            cap.binding.dependencies.add(target=ref,identity=source.identity,contract=source.contract,binding_digest=source.binding_digest)
        # URI, model parameters and credential changes invalidate an admitted binding.
        # Secrets never appear in Describe; their fingerprint is only hash input.
        binding = {"capability":dictionary(cap), "endpoints":[{k:v.get(k) for k in ("id","uri","transport","profile","preset","skip_first_step","rtc",
                               "embodiment","normalization","use_history","control_context","return_body")} for v in option["variants"]] if option else [],
                   "driver_revision":self.driver_revision,
                   "credentials":credentials}
        cap.binding_digest = digest(binding)
        cap.verification_status.status="unverified"
        cap.verification_status.reason="Declared adapter; inspect per-operation prediction evidence"
        return cap,contract

    def _options(self, registry=None):
        options=[]
        registry = self.registry() if registry is None else registry
        for option in registry.get("options",[]):
            if option.get("transport","harrix-msgpack") not in SUPPORTED_TRANSPORTS:continue
            try:model_contract(option)
            except (ValueError,KeyError,TypeError):continue
            options.append(option)
        return options

    def _description(self):
        options = catalog(self._options())
        description = pb.Description(protocol_version="3",runtime_id=self.runtime_id,
            execution=pb.ExecutionManagement(query=True,control=True))
        description.devices.add(instance_id="application",type="application",
            identity=pb.Identity(scope=self.runtime_id,local_id="application"))
        definitions = {}
        for option in options:
            description.devices.add(instance_id=model_instance(option["id"]),type="action_model",parent_id="application",
                identity=pb.Identity(scope=self.runtime_id,local_id=model_instance(option["id"])))
            for variant in option["variants"]:
                contract=model_contract(variant)
                references=("body",) if contract["pose_reference"]=="embodiment_body" else ("left.reference","right.reference")
                if contract["space"]=="end_effector_pose":
                    for reference in references:
                        description.frames.add(identity=pb.Identity(scope=self.runtime_id,local_id=model_instance(option["id"])+"/"+variant["id"]+"/"+reference),
                            owner=pb.Identity(scope=self.runtime_id,local_id=model_instance(option["id"])),length_unit="m",
                            convention="Model source "+reference+"; metres, XYZ RPY radians. No implicit transform to a robot frame.")
            for name in ("infer","prediction","connection"):
                cap,contract=self._capability(option,name)
                description.capabilities.append(cap);definitions[contract.identity.uri]=contract
                if name=="infer":description.resources.extend(cap.binding.resources)
        if self.system0 is not None:
            cap,contract=self._capability(None,"system0")
            description.capabilities.append(cap);definitions[contract.identity.uri]=contract
        description.contracts.extend(definitions.values())
        description.status.healthy=not self.closed.is_set()
        with self.condition:
            description.status.busy=any(r["status"].status=="running" for r in self.records.values())
        for cap in description.capabilities:
            description.status.capabilities.add(instance_id=cap.instance_id,capability=cap.capability,availability="available")
        return description

    def Describe(self, request, context):
        description=self._description()
        pairs=[(t.instance_id,t.capability) for t in request.targets]
        if len(pairs)!=len(set(pairs)) or any(not a[1] and a[0]==b[0] for a in pairs for b in pairs if a!=b):
            context.abort(grpc.StatusCode.INVALID_ARGUMENT,"duplicate or overlapping Describe targets")
        for target in request.targets:
            if not any(c.instance_id==target.instance_id and (not target.capability or c.capability==target.capability)
                       for c in description.capabilities):context.abort(grpc.StatusCode.NOT_FOUND,"unknown model capability")
        selected=[c for c in description.capabilities if (not request.profile or request.profile==c.contract.uri)
                  and (not request.targets or any(t.instance_id==c.instance_id and (not t.capability or t.capability==c.capability) for t in request.targets))]
        del description.capabilities[:];description.capabilities.extend(selected)
        return description

    def _find_record(self, query):
        if query.WhichOneof("identifier")=="request_id":return self.records.get(query.request_id)
        return next((r for r in self.records.values() if r["status"].operation_id==query.operation_id),None)

    def Write(self, requests, context):
        import os
        directory=os.environ.get('CEREBELLUM_MODEL_ADMISSION_PROFILE','')
        if not directory:
            yield from self._write(requests,context)
            return
        import cProfile
        profile=cProfile.Profile()
        iterator=self._write(requests,context)
        try:
            first=profile.runcall(next,iterator)
            yield first
            yield from iterator
        finally:
            destination=Path(directory)
            destination.mkdir(parents=True,exist_ok=True)
            profile.dump_stats(str(destination/(uuid.uuid4().hex+'.prof')))

    @staticmethod
    def _inference_receipt(record, inline):
        event = pb.WriteEvent(type=record["event"], operation=record["status"])
        if inline and event.type == "completed":
            fields = event.operation.result.fields
            fields["prediction_sample"].struct_value.CopyFrom(record["prediction"])
            # Struct numbers cannot exactly represent Unix nanoseconds.
            fields["prediction_timestamp_unix_ns"].string_value = str(record["timestamp_ns"])
        return event

    def _write(self, requests, context):
        admitted_started=time.monotonic()
        admitted_cpu=time.thread_time()
        # Bound first-input and half-close waits before any model side effect.
        incoming=queue.Queue(maxsize=2)
        def receive():
            try:
                first=next(requests,None);incoming.put((first,None))
                incoming.put((next(requests,None),None) if first is not None else (None,None))
            except Exception as exc:incoming.put((None,exc))
        threading.Thread(target=receive,daemon=True,name="model-rap-input").start()
        def take(timeout):
            try:value,error=incoming.get(timeout=timeout)
            except queue.Empty:context.abort(grpc.StatusCode.DEADLINE_EXCEEDED,"model Write input timeout")
            if error:context.abort(grpc.StatusCode.CANCELLED,"model Write input interrupted")
            return value
        admission={}
        first=take(5)

        if first is None or not first.request_id or len(first.request_id)>128 or first.sequence!=1:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT,"request_id and sequence=1 required")
        if first.input_timeout_ms and not 100 <= first.input_timeout_ms <= 60000:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT,"input_timeout_ms outside [100,60000]")
        if take((first.input_timeout_ms or 2000)/1000) is not None:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT,"model inference is a single-batch operation; half-close required")
        if self.closed.is_set():context.abort(grpc.StatusCode.UNAVAILABLE,"application RAP shutting down")
        if first.HasField("control"):
            if first.targets or first.HasField("chunk") or first.control.WhichOneof("command")!="cancel":
                context.abort(grpc.StatusCode.UNIMPLEMENTED,"only independent operation cancel is supported")
            with self.condition:
                control_fingerprint=digest(dictionary(first))
                previous=self.controls.get(first.request_id)
                if previous:
                    if previous[0]!=control_fingerprint or previous[1] is None:
                        context.abort(grpc.StatusCode.ALREADY_EXISTS,"control request conflicts or is active")
                    yield previous[1]
                    return
                if first.request_id in self.records:context.abort(grpc.StatusCode.ALREADY_EXISTS,"request_id already used for inference")
                record=self._find_record(first.control.cancel)
                if record is None:context.abort(grpc.StatusCode.NOT_FOUND,"operation not retained")
                self.controls[first.request_id]=(control_fingerprint,None)
                record["cancel"].set()
                while record["status"].status=="running" and context.is_active():self.condition.wait(.05)
                if record["status"].status=="running":
                    del self.controls[first.request_id]
                    context.abort(grpc.StatusCode.CANCELLED,"cancellation not yet confirmed; query the inference request")
                target=pb.OperationStatus.FromString(record["status"].SerializeToString())
            event=pb.WriteEvent(type="completed",operation=pb.OperationStatus(operation_id=uuid.uuid4().hex,
                request_id=first.request_id,status="succeeded",accepted_sequence=1,executed_sequence=1,
                control=pb.ControlResponse(operation=target)))
            with self.condition:
                self.controls[first.request_id]=(control_fingerprint,event)
                while len(self.controls)>self.retention:self.controls.popitem(last=False)
            yield event
            return
        if len(first.targets)!=1 or first.HasField("chunk"):
            context.abort(grpc.StatusCode.INVALID_ARGUMENT,"one model target required; RTC is an inference parameter")
        target=first.targets[0]
        split=time.monotonic();admission['input_wait_ms']=(split-admitted_started)*1000
        registry = self.registry()
        group=next((g for g in catalog(self._options(registry)) if model_instance(g["id"])==target.instance_id),None)
        if group is None or target.capability!="infer":context.abort(grpc.StatusCode.NOT_FOUND,"unknown model inference target")
        if target.require_current_evidence:context.abort(grpc.StatusCode.FAILED_PRECONDITION,"model adapter has no current conformance evidence")
        now=time.monotonic();admission['registry_catalog_ms']=(now-split)*1000;split=now
        cap,_=self._capability(group,"infer")
        if (target.expected_binding_digest and target.expected_binding_digest!=cap.binding_digest
            or target.HasField("expected_contract") and target.expected_contract!=cap.contract):
            context.abort(grpc.StatusCode.FAILED_PRECONDITION,"model binding or contract changed; Describe again")
        if target.WhichOneof("payload")!="values":context.abort(grpc.StatusCode.INVALID_ARGUMENT,"structured observation required")
        now=time.monotonic();admission['binding_check_ms']=(now-split)*1000;split=now
        payload=dictionary(target.values)
        errors=list(Draft202012Validator(SCHEMA).iter_errors(payload))
        if errors:context.abort(grpc.StatusCode.INVALID_ARGUMENT,"invalid inference input: "+errors[0].message[:300])
        connection_id=payload.get("connection_id") or group["connections"][0]["id"]
        if connection_id==group["id"]:connection_id=group["connections"][0]["id"]
        option=next((v for v in group["variants"] if v["id"]==connection_id),None)
        if option is None:context.abort(grpc.StatusCode.INVALID_ARGUMENT,"connection is not part of this model source")
        now=time.monotonic();admission['payload_validate_ms']=(now-split)*1000;split=now
        if self.resolve is not None:
            option, resolution = self.resolve(group, option, registry)
            admission["connection_resolution"] = resolution
        now=time.monotonic();admission['connection_resolve_ms']=(now-split)*1000;split=now
        # Replay identity is private to this service process. Hash the normalized
        # protobuf directly so JPEG data does not traverse another JSON conversion.
        fingerprint = (hashlib.sha256(first.SerializeToString(deterministic=True)).digest(), cap.binding_digest)
        inline = ("x-cerebellum-prediction", "inline-v1") in context.invocation_metadata()
        now=time.monotonic();admission['fingerprint_ms']=(now-split)*1000;split=now
        with self.condition:
            if first.request_id in self.controls:context.abort(grpc.StatusCode.ALREADY_EXISTS,"request_id already used for control")
            previous=self.records.get(first.request_id)
            if previous:
                if previous["fingerprint"]!=fingerprint or previous["status"].status=="running":
                    context.abort(grpc.StatusCode.ALREADY_EXISTS,"request active or conflicts with retained input")
                yield self._inference_receipt(previous, inline)
                return
            # One in-flight operation per model; bounded backpressure, no hidden queue.
            if any(r["model_id"]==group["id"] and r["status"].status=="running" for r in self.records.values()):
                context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED,"model inference already active")
            while len(self.records)>=self.retention:
                old=next((k for k,r in self.records.items() if r["status"].status!="running"),None)
                if old is None:context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED,"operation capacity reached")
                del self.records[old]
            status=pb.OperationStatus(operation_id=uuid.uuid4().hex,request_id=first.request_id,status="running",
                accepted_sequence=1,targets=[pb.TargetRef(instance_id=target.instance_id,capability="infer")])
            record=dict(status=status,fingerprint=fingerprint,cancel=threading.Event(),model_id=group["id"],connection_id=option["id"],
                        prediction=None,timestamp_ns=0,event="accepted")
            self.records[first.request_id]=record
        now=time.monotonic();admission['operation_admit_ms']=(now-split)*1000;split=now
        yield pb.WriteEvent(type="accepted",operation=status)
        def cancelled():
            return "model_inference_cancelled" if record["cancel"].is_set() or self.closed.is_set() or not context.is_active() else None
        try:
            if cancelled():raise InterruptedError(cancelled())
            observation_started=time.monotonic()
            admitted_cpu_finished=time.thread_time()
            if "observation" not in payload:
                if self.observe is None:raise ValueError("observation required; no System0 observation source")
                payload["observation"]=self.observe(option)
            inference_started=time.monotonic()
            result=self.infer(option,payload,first.request_id,cancelled)
            admission['accepted_resume_ms']=(observation_started-split)*1000
            result['adapter_timing']={**admission,'admission_cpu_ms':(admitted_cpu_finished-admitted_cpu)*1000,'admission_ms':(observation_started-admitted_started)*1000,
                'observation_ms':(inference_started-observation_started)*1000,
                'upstream_total_ms':(time.monotonic()-inference_started)*1000}
            provenance=payload['observation'].get('provenance') or {}
            if provenance.get('image_preparation') and not result.get('image_preparation'):
                result['image_preparation'] = provenance['image_preparation']
            if provenance.get('_capture_timing'):
                result['capture_timing']=provenance['_capture_timing']
                result['capture_source']=provenance.get('_capture_source')
            if cancelled():raise InterruptedError(cancelled())
            effective_option = option
            if result.get('source_embodiment') and option.get('transport') == 'wallx-public-v2':
                effective_option = {**option, 'embodiment': result['source_embodiment']}
            prediction={**model_contract(effective_option), "steps":result["actions"],
                "row_dt_s":(0.0337 if option.get("transport")=="wallx-public-v2" else
                    result.get("metadata",{}).get("row_dt_s",result.get("metadata",{}).get("action_dt"))),
                "robot_executed":False}
            prediction["source_embodiment"]=result.get('source_embodiment') or option.get("embodiment",prediction.get("source_embodiment"))
            if option.get("transport") == "wallx-public-v2":
                from cerebellum_robot.action_public import GRIPPER_MAX
                maximum = GRIPPER_MAX.get(prediction.get('source_embodiment'))
                if maximum is not None:
                    prediction['gripper_range'] = [0, maximum]
            if result.get("embodiment_mapping"):
                prediction["embodiment_mapping"] = result["embodiment_mapping"]
            prediction["model_binding_digest"]=cap.binding_digest
            prediction["model_source_id"]=group["id"]
            prediction["connection_id"]=option["id"]
            prediction["model_contract"]=dictionary(cap.contract)
            prediction["execution_binding"]=payload["observation"].get("rap_binding")
            prediction["observation_provenance"]=payload["observation"].get("provenance",{})
            if option.get("transport")=="openpi-joint14":prediction.update(layout="dual_arm_joint6_gripper",position_unit="rad")
            output=dict(request_id=first.request_id,prediction=prediction,inference=result)
            secret=self.credential(option["id"])
            def redact(value):
                if isinstance(value,str):return value.replace(secret,"[redacted]") if secret else value
                if isinstance(value,dict):return {k:redact(v) for k,v in value.items()}
                if isinstance(value,list):return [redact(v) for v in value]
                return value
            output=redact(output)
            encoded_prediction = struct(output)
            with self.condition:
                record.update(prediction=encoded_prediction,timestamp_ns=time.time_ns(),event="completed")
                status.status="succeeded";status.executed_sequence=1
                status.result.CopyFrom(struct(dict(request_id=first.request_id,action_count=len(result["actions"]),executed=False)))
        except Exception as exc:
            cancelled_now=bool(cancelled()) or isinstance(exc,InterruptedError)
            with self.condition:
                record["event"]="cancelled" if cancelled_now else "failed"
                status.status=record["event"]
                secret=self.credential(option["id"])
                status.error=(str(exc).replace(secret,"[redacted]") if secret else str(exc))[:500]
        finally:
            with self.condition:self.condition.notify_all()
        yield self._inference_receipt(record, inline)

    def Read(self, request, context):
        if request.HasField("operation"):
            if request.targets or request.options.fields or request.max_age_ms or request.max_skew_ms:
                context.abort(grpc.StatusCode.INVALID_ARGUMENT,"operation query is exclusive")
            previous=None;sequence=0
            while context.is_active():
                with self.condition:
                    record=self._find_record(request.operation)
                    if record is None:context.abort(grpc.StatusCode.NOT_FOUND,"operation not retained")
                    status=pb.OperationStatus.FromString(record["status"].SerializeToString())
                snapshot=status.SerializeToString()
                if snapshot!=previous:
                    sequence+=1;previous=snapshot
                    yield pb.DataFrame(sequence=sequence,emitted_at_unix_ns=time.time_ns(),operation=status)
                if request.mode==pb.ONCE or status.status!="running":return
                with self.condition:self.condition.wait(.05)
            return
        if request.mode not in (pb.ONCE,pb.CONTINUOUS):context.abort(grpc.StatusCode.INVALID_ARGUMENT,"unknown Read mode")
        if len(request.targets)!=1 or request.rate_hz<0 or request.rate_hz>5:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT,"one read target, rate_hz in [0,5] required")
        target=request.targets[0];options=dictionary(request.options)
        allowed_options = {"request_id", "connection_id"}
        if target.capability == "connection":
            allowed_options.add("connection_scope")
        if set(options)-allowed_options:context.abort(grpc.StatusCode.INVALID_ARGUMENT,"unknown read options")
        last=0;sequence=0
        while context.is_active():
            if target.capability=="connection":
                registry = self.registry()
                group=next((g for g in catalog(self._options(registry)) if model_instance(g["id"])==target.instance_id),None)
                if group is None:context.abort(grpc.StatusCode.NOT_FOUND,"unknown model source")
                option=next((v for v in group["variants"] if v["id"]==options.get("connection_id")),None)
                if option is None:context.abort(grpc.StatusCode.INVALID_ARGUMENT,"connection_id required")
                scope = options.get("connection_scope", "")
                if not isinstance(scope, str) or len(scope) > 512:
                    context.abort(grpc.StatusCode.INVALID_ARGUMENT, "invalid model connection scope")
                try:
                    if scope and self.resolve is not None:
                        option, _ = self.resolve(group, option, registry)
                    secret = self.credential_for_option(option)
                    if self.handshake is None:
                        value = self._handshake(option, secret, connection_scope=scope)
                    else:
                        value = self.handshake(option, secret)
                    if option.get("transport")=="wallx-public-v2":
                        from cerebellum_robot.action_public import rtc_metadata
                        value=rtc_metadata(value, embodiment=option.get("embodiment"))
                    if secret:value=json.loads(json.dumps(value).replace(secret,"[redacted]"))
                except Exception as exc:
                    context.abort(grpc.StatusCode.UNAVAILABLE,"model service handshake failed: "+type(exc).__name__)
                timestamp=time.time_ns()
            elif target.instance_id=="application" and target.capability=="system0" and self.system0:
                value,timestamp=self.system0(),time.time_ns()
            else:
                known=any(model_instance(g["id"])==target.instance_id for g in catalog(self._options()))
                if not known or target.capability!="prediction":context.abort(grpc.StatusCode.NOT_FOUND,"unknown prediction target")
                with self.condition:
                    candidates=[r for k,r in self.records.items() if model_instance(r["model_id"])==target.instance_id
                        and r["prediction"] is not None and (not options.get("request_id") or options["request_id"]==k)]
                    record=candidates[-1] if candidates else None
                    value,timestamp=(record["prediction"],record["timestamp_ns"]) if record else (None,0)
                if value is None:
                    if request.mode==pb.ONCE:context.abort(grpc.StatusCode.NOT_FOUND,"prediction not retained")
                    with self.condition:self.condition.wait(.1)
                    continue
            if request.max_age_ms and (time.time_ns()-timestamp)/1e6>request.max_age_ms:
                context.abort(grpc.StatusCode.FAILED_PRECONDITION,"prediction sample is stale")
            if timestamp!=last:
                sequence+=1;last=timestamp
                yield pb.DataFrame(sequence=sequence,emitted_at_unix_ns=time.time_ns(),samples=[pb.Sample(target=target,
                    timestamp_unix_ns=timestamp,clock_id=self.runtime_id+".wallclock",timestamp_source="computed",
                    encoding="application/json",values=value if isinstance(value, Struct) else struct(value))])
            if request.mode==pb.ONCE:return
            with self.condition:self.condition.wait(1/(request.rate_hz or 5))

    @staticmethod
    def _handshake(option,credential, *, connection_scope=""):
        from cerebellum_robot.vla import warmup_vla_connection
        return warmup_vla_connection(option["uri"],timeout_s=10,api_key=credential,
            connection_scope=connection_scope) or {}

    @staticmethod
    def _infer(option,payload,request_id,cancelled):
        from cerebellum_robot.vla import infer_action_chunk, is_model_probe_scope
        from cerebellum_robot.vla_profile import declared_action_profile, observation_references, resolve_profile
        from domains.action_ops import _vla_api_key, _unified_options, _profile_document
        observation=payload["observation"]
        state=observation["state"]
        infer = infer_action_chunk
        if option.get('transport') == 'wallx-public-v2':
            if observation.get('rap_binding'):
                from functools import partial
                from cerebellum_robot.public_model_profiles import infer_bound_public
                infer = partial(infer_bound_public, infer_action_chunk, binding=observation['rap_binding'])
            else:
                from cerebellum_robot.action_binding import source_embodiment
                option = {**option, 'embodiment': source_embodiment(option.get('embodiment'), None)}
        options=payload.get("options") or {};rtc=options.get("rtc") or {}
        profile = _profile_document(option)
        if observation_references(option) and not option.get("action_contract_digest"):
            raise ValueError("model has no compatible RAP observation reference")
        expected = options.get("action_contract_digest")
        if expected is not None:
            if option.get("action_contract_digest") != expected:
                raise ValueError("model service action contract changed after admission")
            requested_frame = options.get("pose_reference")
            resolved_frame = resolve_profile(profile)["pose_reference"]
            if resolved_frame != requested_frame:
                raise ValueError(
                    f"RAP observation frame changed after admission ({requested_frame} → {resolved_frame})"
                )
        scope = options.get('connection_scope', '')
        if not is_model_probe_scope(scope):
            scope = (observation.get('rap_binding') or {}).get('runtime_id') or scope
        image_quality = options.get("image_quality")
        result=infer(instruction=payload["instruction"],task=payload.get("task"),
            prompt_variant=payload.get("prompt_variant"),state=state,views=observation["images"],
            uri=option["uri"],request_id=request_id,transport_name=option.get("transport","harrix-msgpack"),
            profile=profile,api_key=_vla_api_key(option),unified_options=_unified_options(option),
            connection_scope=scope,
            public_history_scope=options.get("public_history_scope", ""),
            isolated_connection=options.get("isolated_connection",not bool(options.get("connection_scope") or observation.get("rap_binding"))),
            timeout_s=options.get("timeout_s",60),image_quality=int(image_quality) if image_quality is not None else None,
            skip_first_step=options.get("skip_first_step",option.get("skip_first_step",True)),
            max_action_steps=int(options.get("max_action_steps",256)),cancel_check=cancelled,
            use_rtc=options.get("use_rtc",False),rtc_mode=rtc.get("mode","inference_time"),
            prev_action_chunk=rtc.get("prev_action_chunk"),inference_delay=rtc.get("inference_delay"),
            s_model=rtc.get("s_model"),execute_horizon=rtc.get("execute_horizon"),num_flow_steps=rtc.get("num_flow_steps"),
            predict_action_offset=int(rtc.get("predict_action_offset",1)),max_inference_delay=int(rtc.get("max_inference_delay",30)))
        declared = option.get("declared_action_profile")
        if declared is not None or option.get("transport", "harrix-msgpack") in {"harrix-msgpack", "wallx-unified"}:
            actual = declared_action_profile(result.get("metadata"))
            if declared is None and actual and not actual.get("observation_references"):
                manual = resolve_profile(profile)
                if all(manual[key] == value for key, value in actual.items()):
                    actual = None
            if actual != declared:
                raise ValueError("model service action contract changed after admission")
        if option.get('transport')=='wallx-public-v2':result.setdefault('source_embodiment', option.get('embodiment'))
        return result


class Server:
    def __init__(self,service):
        self.service=service
        self.pool=ThreadPoolExecutor(max_workers=8,thread_name_prefix="application-rap")
        self.server=grpc.server(self.pool,options=[("grpc.max_receive_message_length",MAX_MESSAGE),("grpc.max_send_message_length",MAX_MESSAGE)])
        rpc.add_RAPServicer_to_server(service,self.server)
        port=self.server.add_insecure_port("127.0.0.1:0")
        if not port:raise RuntimeError("cannot bind application RAP loopback endpoint")
        self.address=f"127.0.0.1:{port}"
    def start(self):
        self.server.start();return self
    def close(self):
        self.service.closed.set()
        with self.service.condition:self.service.condition.notify_all()
        self.server.stop(2).wait(3);self.pool.shutdown(wait=False,cancel_futures=True)


_server=None
_contract_discovery = None
_lock=threading.RLock()


def installation_identity():
    from data_sources.data_root import data_path
    import data_sources.json_store as json_store
    path=Path(data_path("application-rap-identity.json"))
    saved=json_store.read_dict(path) or {}
    identity=saved.get("runtime_id")
    if not isinstance(identity,str) or not identity:
        identity="cerebellum.application."+uuid.uuid4().hex
        path.parent.mkdir(parents=True, exist_ok=True)
        json_store.write_json(path,{"runtime_id":identity},fsync=True)
    return identity


def start(*,observe,system0,resolve=None):
    global _server, _contract_discovery
    from data_sources.model_contract_discovery import ModelContractDiscovery
    from data_sources.vla_registry import set_action_contract_discovery, vla_backends
    from domains.action_ops import _vla_api_key
    with _lock:
        if _server is None:
            def credential(ident):return _vla_api_key((vla_backends().get("by_id") or {}).get(ident) or {})
            _server=Server(ApplicationRAP(vla_backends,credential,observe=observe,system0=system0,resolve=resolve,runtime_id=installation_identity(),credential_for_option=_vla_api_key)).start()
            _contract_discovery = ModelContractDiscovery(_vla_api_key)
            set_action_contract_discovery(_contract_discovery)
        return _server


def address():
    with _lock:return _server.address if _server else ""


def stop():
    global _server, _contract_discovery
    from data_sources.vla_registry import set_action_contract_discovery
    with _lock:
        if _server is not None:_server.close();_server=None
        if _contract_discovery is not None:
            set_action_contract_discovery(None)
            _contract_discovery.close()
            _contract_discovery = None


def inventory():
    with _lock:
        if _server is None:return {"ok":False,"error":"application RAP is not running"}
        return {"ok":True,"endpoint":_server.address,"service":"rap.v3.RAP", "description":dictionary(_server.service._description())}
