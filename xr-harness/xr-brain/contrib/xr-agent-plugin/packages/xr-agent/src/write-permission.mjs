/** Resolve XR write admission from the same effective session policy as the permission selector. */
function sessionWritePolicy(ctx, session, fastFlyStartup = false) {
  const presets = ctx.get('permissionPresets');
  const name = presets?.current(session);
  const sandbox = ctx.get('sandboxPolicy');
  if (name === 'read-only' || (sandbox?.overrideOf(session) ?? sandbox?.defaultMode) === 'read-only') return 'read-only';
  if (name === 'danger-full-access') {
    const spec = presets.resolve(name);
    if (spec.sandbox === 'danger-full-access' && spec.approval === 'never') return 'direct';
  }
  if (fastFlyStartup && name === 'workspace-write' && presets.resolve(name).sandbox === 'workspace-write') return 'direct';
  return 'approval';
}

/** Require the calling session's live write permission, including any one-time approval. */
export async function requireSessionWrite(ctx, exec, toolName, fastFlyStartup = false) {
  const session = exec.agent?.session;
  if (!session) throw new Error('XR writes require an active session and its approval channel.');
  const policy = sessionWritePolicy(ctx, session, fastFlyStartup);
  if (policy === 'read-only') throw new Error('This session is read-only. XR platform writes are disabled.');
  if (policy !== 'approval') return;
  const approval = ctx.get('approval');
  if (!approval) throw new Error('XR write requires an available session approval channel.');
  const result = await approval.request({ agent: exec.agent, toolName, callId: exec.callId,
    reason: 'Approve this XR robot write.', signal: exec.signal });
  if (result !== 'allowed-once') throw new Error('XR platform write was not approved.');
  if (sessionWritePolicy(ctx, session) === 'read-only') throw new Error('This session is read-only. XR platform writes are disabled.');
}
