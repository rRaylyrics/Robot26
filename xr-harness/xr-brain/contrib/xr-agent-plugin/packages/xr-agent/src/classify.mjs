/** Read/write classification for dynamically discovered platform tools. */
/**
 * Tool names that always bypass the write gate: safety stops must answer
 * even while writes cool down or while a human gate is pending.
 */
export const SAFETY_TOOLS = new Set([
    'robot_safe_stop', 'robot_cancel_action', 'platform_safe_stop',
]);
/**
 * Read-only platform tool names, mirrored from the platform's own admission
 * classes (robot_toolset_mcp READ_ONLY_TOOLS). A name not listed here is
 * treated as a write and passes through the discipline wrapper.
 */
export const READ_ONLY_TOOLS = new Set([
    'toolset_health', 'robot_describe', 'robot_status', 'robot_get_state',
    'robot_get_obs', 'robot_get_action_status', 'robot_env_describe',
    'robot_env_state', 'robot_env_score', 'robot_get_recording',
    'robot_get_video_streams', 'object_segment', 'object_pose',
    'grasp_estimate', 'vlm_query', 'plan', 'collision_check',
    'policy_list', 'policy_get', 'vla_infer', 'look', 'platform_snapshot',
    'platform_read', 'attachment', 'recording_status',
]);
const platformReads = ['snapshot', 'run_context', 'read', 'attachment', 'recording_status'];
const rapReads = ['profiles', 'describe', 'status', 'state', 'obs', 'action_status'];
const legacyTools = new Map(Object.entries({
    platform_read: 'platform', platform_write: 'platform', platform_control: 'platform',
    motion_run: 'motion', motion_action: 'motion', attachment: 'platform', look: 'look', rap: 'rap',
}));

/** A step is also subject to the local allow/deny list for its underlying tool. */
export function pipelineChild(step, discovered) {
    if (!step || typeof step !== 'object' || Array.isArray(step)) return undefined;
    if (Object.hasOwn(step, 'tool')) return step.tool;
    const op = typeof step.op === 'string' ? step.op.trim() : undefined;
    return discovered?.has(op) ? op : legacyTools.get(op);
}

function readStep(step) {
    const child = pipelineChild(step);
    if (Object.hasOwn(step ?? {}, 'tool')) {
        if (!['platform', 'look', 'rap'].includes(child) || Object.hasOwn(step, 'op')
            || !step.arguments || typeof step.arguments !== 'object' || Array.isArray(step.arguments)) return false;
        return classifyTool(child, step.arguments) === 'read';
    }
    if (step?.op === 'rap') return classifyTool('rap', { params: step.params }) === 'read';
    return ['platform_read', 'look', 'attachment'].includes(step?.op);
}

/** Unknown tools and operations, including dynamic device calls, require write admission. */
export function classifyTool(name, args = {}) {
    if (name === 'platform' && args.op === 'control' && args.params?.domain === 'run' && args.params?.operation === 'stop') return 'safety';
    if (name === 'platform' && platformReads.includes(args.op)) return 'read';
    if (name === 'rap' && rapReads.includes(args.op === undefined ? 'profiles' : args.op)
        && (args.params === undefined || (args.params && typeof args.params === 'object' && !Array.isArray(args.params)))
        && args.params?.op === undefined && args.params?.operation === undefined) return 'read';
    if (name === 'pipeline' && Array.isArray(args.steps) && args.steps.length && args.steps.every(readStep)) return 'read';
    if (SAFETY_TOOLS.has(name)) return 'safety';
    if (READ_ONLY_TOOLS.has(name)) return 'read';
    return 'write';
}
