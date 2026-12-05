"""Native RAP operations, serialized with platform tasks and System0 switches."""
from google.protobuf.json_format import MessageToDict
from system0_devices import execution_id


def read(server, selected):
    import motion_client
    if selected != execution_id(getattr(server, '_system0', {}), server._system0_selected_id()):
        return {"ok": False, "error": "System0 已改变，请刷新"}, 409
    key = server._system0_motion_addr(selected)
    try:
        transport = motion_client.stub_raw(key)
        from cerebellum_robot import platform_observations as pool
        if pool.configured():
            from cerebellum_robot.rap_protocol import rap_pb2 as pb
            description=transport.state.Describe(pb.DescribeRequest())
        else:
            description = transport.describe()
        result = {"ok": True, "system0": selected,
                  "description": MessageToDict(description, preserving_proto_field_name=True),
                  "status": MessageToDict(transport.status(), preserving_proto_field_name=True)}
        from cerebellum_robot.rap_protocol import rap_pb2 as pb
        worlds = [d.instance_id for d in description.devices if d.type == 'simulation']
        simulation = [pb.TargetRef(instance_id=c.instance_id, capability=c.capability)
                      for c in description.capabilities
                      if len(worlds) == 1 and c.instance_id == worlds[0] and c.capability in
                      ('clock', 'render_quality', 'performance_profile') and c.definition.kind == 'state']
        if simulation:
            frame = transport._once(transport.state.Read, simulation, 10)
            result['simulation'] = {sample.target.capability:
                MessageToDict(sample.values, preserving_proto_field_name=True) for sample in frame.samples}
        if server.SYSTEM0_BY_ID[selected].get("descriptor", {}).get("env"):
            result["env"] = {"description": transport.env_read("Describe"),
                             **transport.env_snapshot(include_score=True)}
        if selected != execution_id(getattr(server, '_system0', {}), server._system0_selected_id()) or key != server._system0_motion_addr(selected):
            return {"ok": False, "error": "System0 已改变，请刷新"}, 409
        return result, 200
    except Exception as exc:
        return {"ok": False, "error": str(exc)}, 503


def execute(server, request):
    import motion_client
    import trajectory_replay
    selected = request.get("system0")
    targets = request.get("targets")
    if (set(request) != {"system0", "targets"} or not isinstance(selected, str)
            or not isinstance(targets, list) or not 1 <= len(targets) <= 64
            or any(not isinstance(t, dict) or set(t) != {"instance_id", "capability", "action"}
                   or not isinstance(t["instance_id"], str) or not isinstance(t["capability"], str)
                   or not isinstance(t["action"], dict) for t in targets)
            or len({(t["instance_id"], t["capability"]) for t in targets}) != len(targets)):
        return {"ok": False, "error": "需要 system0 和非空 targets 数组"}, 400
    if not server._run_lock.acquire(blocking=False):
        return {"ok": False, "error": "任务或操作正在执行"}, 409
    try:
        if selected != execution_id(getattr(server, '_system0', {}), server._system0_selected_id()):
            return {"ok": False, "error": "System0 已改变，请刷新"}, 409
        if server._active.get("instruction") or server._teleop_state.get("active") or trajectory_replay.is_busy():
            return {"ok": False, "error": "执行层正在使用中"}, 409
        profile = server.SYSTEM0_BY_ID.get(selected, {})
        if profile.get("discovery_error") or selected in server.SYSTEM0_REGISTRY.errors:
            return {"ok": False, "error": "请先重新连接 RAP"}, 409
        transport = motion_client.stub_raw(server._system0_motion_addr(selected))
        capabilities = {(c.instance_id, c.capability) for c in transport.describe().capabilities
                        if c.definition.kind == "action"}
        if not all((t["instance_id"], t["capability"]) in capabilities for t in targets):
            return {"ok": False, "error": "目标不是 Describe 声明的动作能力"}, 400
        terminal, elapsed, _ = transport.execute(targets, timeout=120)
        return {"ok": terminal.status == "succeeded", "elapsed_ms": elapsed,
                "action": MessageToDict(terminal, preserving_proto_field_name=True)}, 200
    except Exception as exc:
        return {"ok": False, "error": str(exc)}, 503
    finally:
        server._run_lock.release()
