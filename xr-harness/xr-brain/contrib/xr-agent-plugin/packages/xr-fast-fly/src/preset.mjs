/** The saved selection can differ from the immutable creation header. */
export function currentPreset(session, registry) {
  return registry?.presetForSession(session)
    ?? session?.snapshotEvents?.().findLast(event => event.type === 'agent-preset/selected')?.data.agentPreset
    ?? session?.header?.agentPreset ?? 'standard';
}
