/** XR tools; robot ownership is provided by the installation's xr-runtime service. */
import { Config, resolveConfig } from './config.mjs';
import { hostPlatformTools } from './host.mjs';
import { hostEx001Tools, resolveEx001 } from './ex001.mjs';
export { Config };
export { mcpRpc, mcpListTools } from './mcp.mjs';
export { parseEnvelope } from './inbox.mjs';
export { CerebellumClient, normalizeCerebellumBase, parseCerebellumUrl, rebindEmbodiedCerebellum } from './compat.mjs';
export const name = 'xr-agent';
export const inject = ['tools', 'xrRuntime'];
export async function apply(ctx, config) {
  const ex001 = resolveEx001();
  if (ex001) {
    hostEx001Tools(ctx, ex001);
    return;
  }
  const runtime = ctx.get('xrRuntime'), connection = ctx.get('xrCerebellum');
  const resolved = resolveConfig(config);
  let fiber, previous, closed = false, updates = Promise.resolve();
  const update = () => updates = updates.then(async () => {
    if (closed) return;
    const url = connection ? connection.effectiveMcpUrl() : (resolved.cerebellumUrl ? resolved.cerebellumUrl.replace(/\/+$/, '') + resolved.mcpPath : '');
    if (url === previous) return;
    await fiber?.dispose(); fiber = undefined; previous = url;
    if (!url) return;
    fiber = await ctx.plugin({ name: 'xr-platform-tools', inject: ['tools'],
      apply: async child => { await hostPlatformTools(child, resolved, runtime); } });
  });
  if (connection) ctx.effect(() => connection.subscribe(() => { update().catch(error => ctx.logger.error(error)); }));
  ctx.effect(() => async () => { closed = true; await updates.catch(error => ctx.logger.warn(error)); await fiber?.dispose(); });
  await update();
}
