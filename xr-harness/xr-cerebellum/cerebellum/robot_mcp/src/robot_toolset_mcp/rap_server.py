"""Register tools from RAP Describe, without importing device adapters or drivers."""
from __future__ import annotations

import asyncio
import atexit
import copy
import functools
import hashlib
import json
import uuid
from typing import Annotated, Any, Literal

from pydantic import Field
from mcp.server.fastmcp.tools import Tool
from mcp.types import CallToolResult

from .audit import ToolAuditLogger
from .rap_client import ActionCall, RapClient
from .visual import visual_result
from .response import receipt
from .robot_profile import RobotPolicy, describe_page, summarize_execution, episode_progress, current_progress
from .proposal_edits import edit_schema

INSTRUCTIONS = """Tools and target schemas come from the connected RAP Describe, not a machine preset.
When agent_action_defaults is declared, this MCP fixes those options and sends them explicitly.
For grasp_center commands read tcp_pose; end_pose always remains native EEF on compatibility backends.
Episode reset, pause/cancel/stop and manual recording are managed by the platform through RAP, not MCP.
Use only advertised instance_id/capability pairs. Read robot_describe for exact input/output,
semantics and verification: units, frames, TCP reference, gripper convention and completion
are backend contracts. Missing calibration, limits, home poses or scoring rules are unknown;
never transfer them from another device. Finger travel and total jaw width are different quantities;
use only the conversion declared by that device. TCP height alone does not give fingertip clearance. RGB and calibration do not alone give a unique 3D point.
This MCP exposes RGB, not depth. State keeps source timestamps and frame IDs.
Read current state/images before acting and verify measured feedback afterwards. A tool success
or commands_sent is not proof of physical arrival, contact, grasp, or task completion.
execute_action accepts sequential batches; targets in one batch follow the backend's synchronization
contract. confirm_motion=false previews batch 0 via RAP planning when supported: inspect
planning.ok, required_steps, remaining_steps and reason. ok=null means planning is unavailable,
not collision-free. Execution validates current state and preserves the episode budget;
compatible backends can reuse an unchanged preview plan. Preview uncertain targets when useful,
not as a mandatory extra call before every action. If an action schema
has no steps field, do not add one: RAP computes the duration. For RoboDojo v3, required_steps
includes bounded settling, executed_steps is the actual cost, and track is one control interval.
If a planned path exceeds the remaining episode budget, no motion occurred. While budget remains,
try a nearer supported goal or intermediate waypoint instead of treating that one path rejection
as episode exhaustion. Shorter segments are not guaranteed to reduce the total cost: check feedback.
Do not silently disable the limit, reset, truncate a planned trajectory, or fabricate a smaller budget.
Only perform motion requested by the user. Connection checks are read-only. Do not invent a
pose when visual evidence is unavailable. Check returned action status even when MCP succeeds.
Use task_shell for repeated visual/numeric calculations, validate scripts and reuse them within
the task. Use execute_policy for bounded RAP call combinations and numeric feedback; it cannot
visually interpret images inside its loop. Its triangulate(views) helper computes a 3D point from matched undistorted pixels and current camera calibration; no depth is read. Return images to the model for visual decisions.
Select the same physical corner/mark, not bounding-box centers or unrelated silhouette extrema.
Use the built-in helper directly; do not rewrite triangulation or tune pixels just to reduce reprojection error.
Treat uncertain correspondence, inconsistent reconstructed points and rejected plans as local
failures. Discard the affected estimate or target and continue solving the task; they do not
by themselves justify ending the episode or declaring camera calibration faulty.
Determine only what is needed for the next action, rather than requiring an exact reconstruction
of every object and corner. Select a clearer feature, reobserve, or use a reachable free-space
viewpoint supported by the measured robot state and scene. Use matching image dimensions and
calibration for numeric reconstruction; do not command contact from an unsupported estimate.
After a planning rejection, change the target or use intermediate waypoints; separate translation
from rotation and use smaller corrections near contact. Execute a supported next action and
verify its result while the task is incomplete and budget remains. Do not repeat an identical
rejected action or bypass checks. Stop for completion, an operator request, exhausted budget,
an unrecoverable environment fault, or a concrete obstacle that leaves no supported recovery
action. A failed estimate alone is not such an obstacle; explain the specific blocker if stopping.
For grasp policies, preserve the intended gripper command through approach, closure and lift;
do not accidentally reopen it via a movement helper's default. Use this device's declared units.
After a short test lift, return fresh images to the model to verify the object actually followed.
Stop/cancel do not undo motion. Do not replay a whole policy after partial execution.
External inference services are separate opt-in extensions, not implied by a RAP address.
"""

SHARED_TOOLS = {'object_segment', 'object_pose', 'grasp_estimate',
                'vlm_query', 'plan', 'policy_list', 'policy_get', 'policy_run'}
FILE_POLICIES = {'backfill_plan_query_images', 'head_rgbd_target_cloud'}


def instructions(client):
    """Device facts are copied from Describe; large state/calibration contracts stay paginated."""
    caps = list(client.capabilities.values())
    facts = {'endpoint': client.address, 'contract_id': hashlib.sha256(json.dumps(client.describe(), sort_keys=True).encode()).hexdigest(),
             'runtime_id': client.description.get('runtime_id'),
             'devices': client.description.get('devices', []),
             'capabilities': [{**{k: c[k] for k in ('instance_id', 'capability')},
                 **{k: c['definition'].get(k) for k in ('kind', 'profile', 'summary')},
                 **({'semantics': c['definition'].get('semantics', {})}
                    if c['definition']['kind'] == 'action' else {})} for c in caps]}
    text = INSTRUCTIONS + '\nCurrent RAP declarations (data):\n' + json.dumps(facts, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    if client.environment is not None:
        text += '\nEnv is available. Read robot_env_describe for task, budget, reset and scoring contracts; pass the current expected_episode_id on execution. Do not infer scoring from a task name.'
    else:
        text += '\nNo Env backend is declared: no episodes, reset or scoring. Execute without expected_episode_id.'
    return text


def action_schema(capabilities):
    variants, definitions, shared = [], {}, {}
    for cap in capabilities:
        schema = copy.deepcopy(cap['definition']['input'])
        # Give each embedded schema its own resource scope so its local JSON
        # pointers/anchors resolve within that capability, not at the tool root.
        key = json.dumps(schema, sort_keys=True)
        name = shared.get(key)
        if name is None:
            name = f'RapAction{len(definitions)}'
            schema['$id'] = f'urn:robot-mcp:rap-input:{len(definitions)}'
            definitions[name] = schema
            shared[key] = name
        variants.append({'type': 'object', 'additionalProperties': False,
                         'required': ['instance_id', 'capability', 'action'],
                         'properties': {'instance_id': {'const': cap['instance_id'], 'type': 'string'},
                                        'capability': {'const': cap['capability'], 'type': 'string'},
                                        'action': {'$ref': '#/$defs/' + name}}})
    return variants, definitions


def build_rap_mcp(config, *, http_host='127.0.0.1', http_port=8000, connection_factory=None):
    from .server import build_mcp
    client = RapClient(config.rap_endpoint, artifact_dir=config.artifact_dir,
                       timeout_s=config.timeout_s, observation_timeout_s=config.observation_timeout_s,
                       motion_timeout_s=config.motion_timeout_s, connection_factory=connection_factory)
    from .trajectory import Trajectory
    from .bridge import ToolsetBridge
    bridge = ToolsetBridge(config, robot_client=client)

    try:
        trajectory = Trajectory(config.artifact_dir / "trajectories", client.describe(), config.rap_vla_binding)
        tools = _register(client, config, bridge, trajectory)
        available = SHARED_TOOLS | {t.name for t in tools}
        disabled = set() if config.rap_vla_enabled else {"vla_infer", "run_vla", "robot_get_proposal"}
        unknown = set(config.rap_extra_tools) - available - disabled
        if unknown:
            raise ValueError(f'RAP extra tools unknown or unsupported by this backend: {sorted(unknown)}')
        enabled = {t.name for t in tools} | set(config.rap_extra_tools)
        mcp = build_mcp(config, http_host=http_host, http_port=http_port,
                        _tool_names=SHARED_TOOLS & enabled, _robot_client=client,
                        _policy_names=FILE_POLICIES, _instructions=instructions(client) + ("" if config.rap_vla_enabled else "\nVLA is disabled by deployment. Use advertised action batches; VLA inference and proposals are unavailable."),
                        _tools=[t for t in tools if t.name in enabled], _bridge=bridge,
                        _trajectory=trajectory)
    except BaseException:
        bridge.close()
        client.close()
        raise
    # Stateless HTTP creates a protocol session per request. Shared RPC clients
    # belong to this process, not to an individual MCP session.
    atexit.register(client.close)
    atexit.register(bridge.close)
    # Platform embedding: release cached clients when System 0 is switched,
    # without waiting for the long-lived platform process to exit.
    mcp.rap_resources = (client, bridge)
    return mcp


def _register(client, config, bridge, trajectory):
    from .motion import MotionCoordinator
    motions = MotionCoordinator()
    code_policy = None
    tools = []
    audit = ToolAuditLogger(config.log_path)
    step_driven = any({'episode_id', 'simulation_step'} <= set(c['definition'].get('output', {}).get('properties', {}))
                      for c in client.capabilities.values() if c['definition']['kind'] == 'state')
    policy = RobotPolicy(config.artifact_dir, step_driven=step_driven) if client.environment is not None else None

    def tool(fn):
        # FastMCP runs synchronous handlers on its event loop. Offload RPCs so Stop
        # remains callable during an action, read, inference or reset.
        audited = audit.tool(fn.__name__)(fn)
        if asyncio.iscoroutinefunction(fn):
            tools.append(Tool.from_function(audited))
        else:
            @functools.wraps(audited)
            async def threaded(**kwargs):
                return await asyncio.to_thread(audited, **kwargs)
            tools.append(Tool.from_function(threaded))
        return fn

    @tool
    def toolset_health(services: list[str] | None = None) -> dict[str, Any]:
        """Check robot, sam3, pose, grasp, collision, plan, vlm, vla and policy independently.

        Defaults to RAP only; pass services for explicitly configured extensions.
        Reports extension availability separately from enabled tool exposure. HTTP/model
        services without a health contract receive a TCP check only, never inference.
        Does not enable tools; configure mcp.rap_extra_tools and restart to opt in.
        """
        from .rap_health import check_health
        if services is None:
            services = ['robot']
        result = check_health(client, bridge, config, services, FILE_POLICIES)
        result['extensions'] = {k: v for k, v in result['extensions'].items() if v['checked']}
        return receipt(result, config.artifact_dir)

    @tool
    def robot_describe(instance_id: str = '', capability: str = '', section: str = 'summary',
                       offset: Annotated[int, Field(ge=0)] = 0) -> dict[str, Any]:
        """Bounded capability summary or one contract section. Follow next_offset with identical selectors.

        section: summary, input, output, semantics, verification, environment. Details require
        instance_id + capability from section=summary. Depth is not exposed by this MCP.
        All pages are available here; do not use filesystem read.
        section=devices returns the device tree. Capability semantics define units, coordinate
        frames, TCP reference and any calibration/geometry actually supplied by this backend.
        Do not assume that an EEF is a grasp centre, or that a gripper value is normalized.
        """
        return describe_page(client, instance_id, capability, section, offset)

    if policy and config.robot_profile and config.rap_vla_enabled and config.rap_vla_binding:
        @tool
        def robot_get_proposal(proposal_id: str, offset: Annotated[int, Field(ge=0)] = 0,
                               limit: Annotated[int, Field(ge=1, le=20)] = 3) -> dict[str, Any]:
            """Read indexed original VLA batches before editing joint/gripper/timing or a segment.
            Follow next_offset; no filesystem access needed. Does not move or refresh expiry.
            Use proposal_edits or replacement batches to submit an edited proposal.
            """
            return policy.proposal_page(proposal_id, client.env_state(), offset, limit)

    @tool
    def robot_status() -> dict[str, Any]:
        """Read live RAP health, busy state and per-capability availability/reasons."""
        return client.status()

    @tool
    def robot_get_video_streams() -> dict[str, Any]:
        """Return advertised video channels and current capability availability."""
        return client.video_streams()

    @tool
    def robot_get_recording(recording_id: str = '', camera: str = '',
                            start_s: Annotated[float, Field(ge=0)] = 0,
                            end_s: Annotated[float | None, Field(gt=0)] = None,
                            frame_count: Annotated[int, Field(ge=1, le=4)] = 3,
                            offset: Annotated[int, Field(ge=0)] = 0,
                            limit: Annotated[int, Field(ge=1, le=20)] = 10) -> CallToolResult:
        """Review saved videos, including previous episodes; never reads the live camera or moves.

        Omit recording_id to list recent clips (offset/limit pagination). Select a listed ID
        to return actual decoded MCP images, default first/middle/last per camera. camera
        selects one listed channel; start_s/end_s select a clip-time interval in seconds.
        frame_count is per camera, at most 12 images total. Historical frames are NOT current
        observations or evidence of the current robot state. Requires mcp.rap_recording_dir
        pointing to this RAP worker's read-only recordings mount.
        """
        from .recording_review import review_recording
        return review_recording(config.rap_recording_dir, recording_id, camera=camera,
            start_s=start_s, end_s=end_s, frame_count=frame_count, offset=offset, limit=limit)

    kinds = {cap['definition']['kind'] for cap in client.capabilities.values()}
    if 'state' in kinds:
        @tool
        def robot_get_state(targets: list[dict[str, str]] | None = None,
                            max_age_ms: Annotated[int, Field(ge=0, le=60000)] = config.state_max_age_ms,
                            max_skew_ms: Annotated[int, Field(ge=1, le=60000)] = 100) -> dict[str, Any]:
            """Read named RAP state targets once; omitted targets selects every state capability.

            max_age_ms=0 opts into cached reads only when a RoboDojo backend advertises explicit_accept_cached;
            older backends retain their default age check. Source timestamps and skew checks remain.
            """
            return client.read(targets=targets, max_age_ms=max_age_ms, max_skew_ms=max_skew_ms)

    if kinds & {'observation', 'state'}:
        @tool
        def robot_get_obs(targets: list[dict[str, str]] | None = None,
                          include_state: bool = True,
                          max_skew_ms: Annotated[int, Field(ge=1, le=60000)] = 100) -> CallToolResult:
            """Read advertised state and observations by default; omit stream URLs.

            Calibration is in visual_feedback.frames[].camera_geometry, once per displayed RGB.
            Full source samples and static contracts are archived; robot_describe serves contracts.
            Explicit targets override defaults, including include_state: list every desired
            state and RGB capability together. Camera-only targets return no arm state.
            Reads do not advance simulation. Returns the latest available image blocks and
            original timestamps. Updated RoboDojo uses explicit accept_cached; other backends apply
            their default age policy. A returned
            frame is not necessarily newly captured. Cross-sample skew is still checked.
            """
            if not targets and include_state:
                targets = [{'instance_id': i, 'capability': c} for (i, c), cap in client.capabilities.items()
                           if cap['definition']['kind'] in {'state', 'observation'}
                           and c != 'rgb_stream']
            # Fetch camera metadata in the SAME read as pixels, including explicit RGB-only requests.
            if targets is None:
                targets = [{'instance_id': i, 'capability': c}
                           for (i, c), cap in client.capabilities.items()
                           if cap['definition']['kind'] == 'observation']
            targets = [dict(t) for t in targets]
            selected = {(t['instance_id'], t['capability']) for t in targets}
            for instance, capability in list(selected):
                geometry = (instance, 'camera_geometry')
                if capability == 'rgb' and geometry in client.capabilities and geometry not in selected:
                    targets.append({'instance_id': instance, 'capability': 'camera_geometry'})
                    selected.add(geometry)
            data = client.read(observation=True, targets=targets, max_age_ms=0, max_skew_ms=max_skew_ms)
            return visual_result(data, observation=True, artifact_dir=config.artifact_dir)

    actions = [cap for cap in client.capabilities.values() if cap['definition']['kind'] == 'action']
    if actions:
        async def execute_action(batches: Annotated[list[list[dict[str, Any]]] | None, Field(min_length=1)] = None,
                                 confirm_motion: bool = False, request_id: str = '',
                                 expected_episode_id: str = '', proposal_id: str = '',
                                 correction_reason: str = '',
                                 proposal_edits: list[dict[str, Any]] | None = None,
                                 video_frames: Literal["last", "keyframes"] = "last") -> CallToolResult:
            """Preview or execute sequential batches; targets within a batch follow RAP's synchronization contract.

            One batch is a single action; multiple batches form one RAP ExecuteAction stream.
            Every batch in a stream must keep the same instance_id/capability pairs and order.
            To change action types (e.g. gripper then move_eef), use separate execute_action
            calls, or sequence those calls in execute_policy.
            Action fields, units and grouping come from the target's Describe input and semantics.
            Preview with confirm_motion=false: inspect planning.ok, required_steps, remaining_steps
            and reason. Preview plans batch 0 only; ok=null means planning unavailable. Execution
            replans from measured state and respects the episode budget. For schemas without steps,
            omit it: RAP plans duration, returns planned_steps/actual executed_steps, and may finish
            early on stable feedback. Never infer collision safety
            from schema validation. Completion is defined by the backend, not by MCP transport success.
            Use execute_policy for bounded combinations of preview, conditional action and numeric checks.
            Return to the model for new visual decisions. Never execute stale chunks.
            Each action must match its advertised schema, including units and target grouping.
            """
            if not config.rap_vla_enabled and (proposal_id or proposal_edits is not None):
                raise ValueError("VLA proposals are disabled; use direct batches")
            call = ActionCall()
            request_id = request_id or str(uuid.uuid4())
            try:
                with motions.external_motion(str(uuid.uuid4())):
                    provenance = {"mode": "direct"}
                    if policy and (proposal_id or proposal_edits is not None):
                        env = await asyncio.to_thread(client.env_state)
                        batches, provenance = policy.resolve(proposal_id=proposal_id, batches=batches,
                            correction_reason=correction_reason,
                            episode=expected_episode_id, env=env, proposal_edits=proposal_edits)
                        # Validate before consumption; uncertain dispatches must never be replayed.
                        for batch in batches:
                            client.validate_targets(batch)
                        if confirm_motion:
                            provenance['execution_artifact'] = policy.save({'batches': batches,
                                'expected_episode_id': expected_episode_id, 'request_id': request_id,
                                'provenance': provenance.copy()})
                            policy.invalidate()
                    elif proposal_id or proposal_edits is not None:
                        raise ValueError('VLA proposals require an Env-backed model binding')
                    result = await asyncio.to_thread(client.execute_batches, batches,
                        confirm_motion=confirm_motion, request_id=request_id, call=call,
                        expected_episode_id=expected_episode_id)
            except asyncio.CancelledError:
                call.cancel()
                raise
            if policy and (config.robot_profile or not config.rap_vla_enabled):
                result = summarize_execution(result) if result.get('executed') else result
                result['episode_progress'] = await asyncio.to_thread(current_progress, client)
                if provenance:
                    result['provenance'] = provenance
                result['full_result_artifact'] = policy.save(result)
                # Keep complete per-batch feedback on disk; the Agent sees terminal outcome.
                result['feedback_count'] = len(result.pop('feedback', []))
                result.pop('batches', None)
                result.pop('targets', None)
            if result.get('executed'):
                return visual_result(result, artifact_dir=config.artifact_dir, frame_selection=video_frames)
            from mcp.types import TextContent
            return CallToolResult(content=[TextContent(type='text', text=json.dumps(result))], structuredContent=result)

        variants, definitions = action_schema(actions)
        registered = Tool.from_function(audit.tool('execute_action')(execute_action))
        registered.parameters['properties']['batches'] = {'anyOf': [
            {'type': 'array', 'minItems': 1, 'items': {'type': 'array', 'minItems': 1,
             'items': {'oneOf': variants}}}, {'type': 'null'}], 'default': None}
        registered.parameters.setdefault('$defs', {}).update(definitions)
        registered.parameters['properties']['proposal_edits'] = {'anyOf': [
            edit_schema({'type': 'array', 'minItems': 1, 'items': {'oneOf': variants}}),
            {'type': 'null'}], 'default': None}
        registered.parameters['additionalProperties'] = False
        if client.environment and client.environment.get('recording', {}).get('automatic_execute_action'):
            registered.description += (
                ' Confirmed executions automatically record one clip per camera for the entire stream. '
                'The terminal result.recording includes status/error, recording_id, action_id, files '
                '(camera, path, frames, duration_s); full metadata is in full_result_artifact. '
                'Paths are on that RAP worker, not local files or download URLs. Preview does not record. '
                'Terminal frames are returned as MCP images; select video_frames=keyframes or robot_get_recording for temporal review. '
                'Inspect these images before the next motion; an unavailable visual result forbids blind execution. '
                'Failed/cancelled actions retain partial recordings; query robot_get_action_status after '
                'a disconnect. Recording failure does not imply motion failure; do not retry motion to fix video.')
        # Available instance_id/capability pairs are already enumerated by the schema's
        # oneOf `const` values; full contracts belong in robot_describe, not the description.
        tools.append(registered)

        @tool
        def robot_get_action_status(action_id: str = '', request_id: str = '',
                                    include_video: bool = False) -> CallToolResult:
            """Query exactly one action_id or request_id, including uncertain RPC outcomes.
            Default returns status without images; include_video adds terminal frames."""
            result = client.action_status(action_id, request_id)
            if policy and (config.robot_profile or not config.rap_vla_enabled):
                result = summarize_execution(result)
                result['current_episode_progress'] = current_progress(client)
            return visual_result(result, artifact_dir=config.artifact_dir,
                                 include_images=include_video, frame_selection="last")

    if client.environment is not None:
        @tool
        def robot_env_describe() -> dict[str, Any]:
            """Read discovered Env tasks, seed semantics, scoring source and verification scope."""
            return copy.deepcopy(client.environment)

        @tool
        def robot_env_state(include_score: bool = False) -> dict[str, Any]:
            """Read episode_id, state and optional recording; include_score adds score from the same snapshot."""
            return receipt(client.env_state(include_score=include_score), config.artifact_dir)

        @tool
        def robot_env_score() -> dict[str, Any]:
            """Read current episode scoring without stepping the simulation."""
            return client.env_score()

    live_vla = bool(config.rap_vla_enabled and config.rap_vla_binding)
    if live_vla:
        from .rap_vla import VlaBinding
        binding = VlaBinding(client, config)

        @tool
        def vla_infer(instruction: str) -> dict[str, Any]:
            """Read live state/images and infer a joint chunk without moving. In robot mode returns
            actual images/state plus a proposal_id for lossless original execution; inspect validation_errors.
            instruction may be the full task or a grounded, verifiable subgoal based on current
            state/images after repeated failure. Preserve the final objective and check the outcome.
            Native VLA gripper normalization is preserved. Explicit action corrections require new
            explicit proposal edits or replacement batches. Never silently edit invalid proposals.
            """
            with motions.external_motion(str(uuid.uuid4())):
                if policy:
                    policy.proposal = None
                inference = binding.infer(instruction)
                if not config.robot_profile:
                    return inference
                env = client.env_state(include_score=True)
                summary = policy.propose(inference, env)
                result = visual_result({**inference['observation'], **summary,
                    'episode_progress': episode_progress(env)}, observation=True, artifact_dir=config.artifact_dir)
                return result

    if config.rap_vla_enabled and config.vla_uri and not live_vla:
        @tool
        def vla_infer(instruction: str | dict[str, str], views: dict[str, str], state: dict[str, Any],
                      timeout_s: float = 120, image_quality: int = 90,
                      skip_first_step: bool = True, max_action_steps: int = 256) -> dict[str, Any]:
            """Infer Wall-X 14D actions from explicitly supplied model state and views; never execute them."""
            from .vla import infer_action_chunk
            if not config.vla_uri:
                raise ValueError('VLA WebSocket URI is not configured')
            return infer_action_chunk(instruction=instruction, views=views, state=state, uri=config.vla_uri,
                                       timeout_s=timeout_s, image_quality=image_quality,
                                       skip_first_step=skip_first_step, max_action_steps=max_action_steps)

    if config.rap_vla_enabled and config.rap_vla_binding and 'run_vla' in config.rap_extra_tools:
        from .rap_vla import VlaBinding
        binding = VlaBinding(client, config)

        @tool
        async def run_vla(task: str, subtask: str = '', confirm_motion: bool = False,
                          rounds: Annotated[int, Field(ge=1)] = 1) -> dict[str, Any]:
            """Run VLA using the deployment's explicit, Describe-validated model/frame/unit binding."""
            results = []
            with motions.external_motion(str(uuid.uuid4())):
                for _ in range(rounds):
                    instruction = ({'task': task, 'subtask': subtask} if binding.format == 'wallx_eef14'
                                   else '\n'.join(filter(None, (task, subtask))))
                    inference = await asyncio.to_thread(binding.infer, instruction)
                    batches = binding.batches(inference['raw_actions'])
                    call = ActionCall()
                    try:
                        result = await asyncio.to_thread(client.execute_batches, batches,
                            confirm_motion=confirm_motion, call=call,
                            expected_episode_id=inference['expected_episode_id'])
                    except asyncio.CancelledError:
                        call.cancel()
                        raise
                    results.append({'inference': inference, 'execution': result})
                    if result.get('ok') is False:
                        raise RuntimeError('VLA action failed: ' + json.dumps(result))
            return {'executed': confirm_motion, 'rounds': results}

    @tool
    def collision_check(states: Annotated[list[dict[str, Any]], Field(min_length=1)],
                        visualize: bool = False) -> dict[str, Any]:
        """Check explicit joint configurations using configured MoveIt; its model must match the RAP device."""
        return bridge.collision_check(states, visualize)

    for registered in tools:
        props = registered.parameters.get('properties', {})
        if registered.name == 'robot_describe':
            props['instance_id']['enum'] = ['', *sorted({c['instance_id'] for c in client.capabilities.values()})]
            props['capability']['enum'] = ['', *sorted({c['capability'] for c in client.capabilities.values()})]
            props['section']['enum'] = ['summary', 'devices', 'input', 'output', 'semantics', 'verification', 'environment']
        if registered.name in {'robot_get_state', 'robot_get_obs'}:
            readable = [c for c in client.capabilities.values() if c['definition']['kind'] in
                        ({'state'} if registered.name == 'robot_get_state' else {'state', 'observation'})]
            refs = [{'type': 'object', 'required': ['instance_id', 'capability'], 'additionalProperties': False,
                     'properties': {k: {'type': 'string', 'const': c[k]} for k in ('instance_id', 'capability')}} for c in readable]
            props['targets'] = {'anyOf': [{'type': 'array', 'items': {'oneOf': refs}}, {'type': 'null'}], 'default': None}
        if registered.name == 'execute_action':
            if client.environment is None:
                props.pop('expected_episode_id', None)
            if not (config.rap_vla_enabled and config.rap_vla_binding and policy):
                for key in ('proposal_id', 'proposal_edits', 'correction_reason'):
                    props.pop(key, None)
            if not client.environment or not client.environment.get('recording', {}).get('automatic_execute_action'):
                props.pop('video_frames', None)

    if kinds:
        from .code_policy import CodePolicy
        code_policy = CodePolicy(tools, config.artifact_dir, trajectory, motions)

        @tool
        async def execute_policy(code: Annotated[str, Field(min_length=1, max_length=50000)],
                                 inputs: dict[str, Any] | None = None,
                                 confirm_motion: bool = False,
                                 timeout_s: Annotated[float, Field(ge=1, le=600)] = config.policy_timeout_s) -> CallToolResult:
            """Execute a bounded Python policy in a separate process. Set result to JSON output.

            Use rap.<tool>(keyword_arguments) with the SAME arguments as existing tools:
            robot_describe, robot_status, robot_get_state, robot_get_obs, robot_env_state,
            robot_env_score, robot_get_proposal, vla_infer, execute_action, robot_get_action_status
            (only if the backend supports them). Returns each tool's structured JSON to code.
            inputs supplies JSON data. Supports functions, loops, conditions, lists/dicts and
            numeric builtins and get/items/keys/values/append/extend/copy/pop on containers.
            Built-in triangulate(views, max_reprojection_error_px=3.0, min_ray_angle_deg=1.0):
            >=2 views of the SAME physical corner/mark, each {pixel:[u,v], K:3x3,
            T_world_camera:4x4, image_size:[width,height]}; image_size is optional bounds checking.
            Use undistorted pixels with matching K and current optical camera-to-world matrices
            (+X right,+Y down,+Z forward), shared world frame and metres. No depth is used.
            Returns ok, point_world_m, ray_angle_deg, reprojection_errors_px, depths_m,
            ray_distances_m and reason; failed geometry returns no point. Check result.ok.
            Match points visually before calling; it does not identify pixels or objects.
            Low reprojection error is not proof of correct correspondence or calibration.
            Use result = triangulate(inputs["views"]), without imports or a custom solver.
            No imports, file/network access, arbitrary attributes or packages.
            Each child call is recorded. One reasoning decision authorizes the whole policy;
            internal calls do not query the LLM. Use numeric feedback for internal decisions;
            getting RGB does NOT make the LLM inspect images mid-policy. Return to the LLM for
            visual interpretation. Latest visual receipt is returned as actual MCP images.
            Child action videos are at response["result"]["recording"], not response["recording"].
            Observation pixels/availability use visual_feedback, not images/ok. The outer tool
            independently returns authoritative action_receipts and visual_feedback, regardless
            of the program's result summary. policy_status describes code execution; actions_ok
            and action_summary describe child motion outcomes. null means no confirmed action
            outcome. Neither proves grasp or task success. Check planning.ok on previews.
            Child execute_action defaults to preview. If Env exists, pass expected_episode_id.
            Actual motion requires confirm_motion=true BOTH here and on the child call.
            Check child ok/status before continuing. Timeout/cancellation do not undo completed
            actions; never replay a whole policy blindly. Cancelling the MCP request cancels the policy.
            Env reset and shell tools are intentionally not exposed within a policy.
            """
            return await code_policy.run(code, inputs or {}, confirm_motion, timeout_s)

    if not client.description.get('channels') and not any(c.get('channels') for c in client.capabilities.values()) and not any(
            c['capability'] == 'rgb_stream' for c in client.capabilities.values()):
        tools = [t for t in tools if t.name != 'robot_get_video_streams']
    if not config.rap_recording_dir or not client.environment or not client.environment.get('recording', {}).get('automatic_execute_action', client.environment.get('recording', {}).get('supported')):
        tools = [t for t in tools if t.name != 'robot_get_recording']
    return [t for t in tools if t.name != 'collision_check' or t.name in config.rap_extra_tools]
