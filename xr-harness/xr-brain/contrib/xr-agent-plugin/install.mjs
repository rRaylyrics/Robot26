/** Install the bundled XR layer through the supported DSH plugin manager. */
import { existsSync } from 'node:fs';
import { copyFile, mkdir, readFile, writeFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { homedir } from 'node:os';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';
import { pack } from './pack.mjs';
const root = resolve(dirname(fileURLToPath(import.meta.url)), '../..');
const profile = process.argv[2] || 'xr';
if (!/^[a-zA-Z0-9_-]+$/.test(profile)) throw new Error('Use a profile name containing letters, digits, underscores or hyphens.');
const run = (command, args) => {
  const result = spawnSync(command, args, { cwd: root, stdio: 'inherit', env: process.env });
  if (result.status !== 0) throw new Error(`${command} exited ${result.status}`);
};
if (!existsSync(resolve(root, 'apps/cli/lib/bin.js'))) run('pnpm', ['run', 'build']);
const profilePackage = resolve(process.env.DSH_HOME || resolve(homedir(), '.dsh'), 'profiles', profile, 'package.json');
if (!existsSync(profilePackage)) {
  const init = spawnSync(process.execPath, [resolve(root, 'apps/cli/lib/bin.js'), '--profile', profile,
    '--from-default-profile', 'web', '--dump-config'], { cwd: root, env: process.env, stdio: ['inherit', 'ignore', 'inherit'] });
  if (init.status !== 0) throw new Error('Could not initialize the XR web profile.');
  const manifest = JSON.parse(await readFile(profilePackage, 'utf8'));
  manifest.dsh.profile.bundles.push('@deepseek-ai/dsh-experimental-voice-input-bundle');
  await writeFile(profilePackage, JSON.stringify(manifest, null, 2) + '\n');
}
// pnpm can retain bytes for an unchanged file locator/version. Use the actual
// archive digest so reinstalling rebuilt source cannot silently load old code.
const snapshots = [];
for (const archive of await pack(process.env.XR_PACK_DIR)) {
  const digest = createHash('sha256').update(await readFile(archive)).digest('hex');
  const snapshot = resolve(dirname(archive), 'install', digest.slice(0, 24)+'.tgz');
  await mkdir(dirname(snapshot), { recursive: true });
  await copyFile(archive, snapshot);
  snapshots.push(snapshot);
}
run(process.execPath, [resolve(root, 'apps/cli/lib/bin.js'), 'plugin', '--profile', profile, 'add', ...snapshots]);
console.log(`XR installed. Start: pnpm dsh --profile ${profile}`);
console.log('Set XR_CEREBELLUM_URL and XR_API_KEY, or configure the connection and model in Plugins / Models.');
