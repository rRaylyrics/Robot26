/** xr-agent v2 configuration: the dynamic tool host's deployment knobs. */
import z from '@deepseek-ai/schemastery';
/**
 * Deployment knobs read as plain values: cordis wraps `volatile()` fields in
 * reactive observables (`.get()` reads), so a field stays non-volatile unless
 * the plugin reads it through the observable — live edits then restart the row.
 */
export const Config = z.object({
    cerebellumUrl: z.string().default('').description('XR platform base URL (e.g. http://127.0.0.1:5006). Empty = the platform tool family '
        + 'stays unregistered and never touches the robot; deploy must set it '
        + 'explicitly, or export XR_CEREBELLUM_URL.'),
    controlUrl: z.string().default('').description('Control-plane base URL (empty = same as cerebellumUrl).'),
    cerebellumCaCertPath: z.string().default('').description('Optional CA cert for https platforms.'),
    tlsVerify: z.union(['auto', 'strict', 'insecure']).default('auto').description('TLS verification mode. auto trusts private/loopback hosts, strict never does, insecure disables verification.'),
    mcpPath: z.string().default('/mcp').description('MCP endpoint path on the platform (streamable HTTP).'),
    toolAllowlist: z.array(z.string()).default([]).description('Restrict dynamically registered platform tools to these names (empty = register all discovered).'),
    toolDenylist: z.array(z.string()).default([]).description('Never register these platform tool names.'),
    cooldownThreshold: z.number().default(3).description('Consecutive write-tool failures before writes cool down.'),
    statePollMs: z.number().default(3000).description('Legacy state poll interval (ms).'),
    timeoutMs: z.number().default(15000).description('Per platform call timeout (ms).'),
});
/**
 * Apply the `XR_*` env fallbacks over the composed config.
 * @param config - validated plugin config from cordis.yml.
 * @param env - environment (injectable for tests).
 * @returns the resolved runtime config.
 */
export function resolveConfig(config, env = process.env) {
    const configured = config.cerebellumUrl.trim();
    const fromEnv = (env.XR_CEREBELLUM_URL ?? '').trim();
    return {
        ...config,
        cerebellumUrl: configured !== '' ? configured : fromEnv,
        controlUrl: config.controlUrl.trim() !== '' ? config.controlUrl : configured !== '' ? configured : fromEnv,
    };
}
