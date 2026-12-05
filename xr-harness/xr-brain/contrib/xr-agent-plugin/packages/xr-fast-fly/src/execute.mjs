/** Dispatch one native call through the current DSH batch executor. */
export async function executeNative(parent, name, args, callId, signal) {
  const batch = await parent.ctx.tools.execute({
    calls: [{ type: 'tool-call', id: callId, name, arguments: JSON.stringify(args) }],
    agent: parent, signal,
  });
  const result = batch.results[0]?.result;
  if (!result) throw new Error('Native executor omitted the call result; reconcile before retrying.');
  return result;
}
