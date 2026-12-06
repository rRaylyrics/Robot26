/** Pack the complete XR family with its unpublished sibling packages embedded. */
import { cp, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';
import { syncClientLocales } from './sync-client-locales.mjs';
const suite = dirname(fileURLToPath(import.meta.url));
function packPackage(cwd, destination) {
  // Windows npm.cmd cannot be executed directly by spawnSync. Use npm's JS
  // entry point when supplied by the caller, keeping paths as argv entries.
  const npmCli = /npm-cli\.js$/i.test(process.env.npm_execpath ?? '') ? process.env.npm_execpath
    : join(dirname(process.execPath), 'node_modules/npm/bin/npm-cli.js');
  const useCli = process.platform === 'win32' && npmCli && /npm-cli\.js$/i.test(npmCli);
  const args = ['pack', '--ignore-scripts', '--json', '--pack-destination', destination];
  const result = spawnSync(useCli ? process.execPath : 'npm', useCli ? [npmCli, ...args] : args,
    { cwd, encoding: 'utf8' });
  if (result.status !== 0) throw new Error(result.stderr || 'npm pack failed');
  const [record] = JSON.parse(result.stdout);
  return record;
}

export async function pack(destination = resolve(suite, '../../dist/xr')) {
  destination = resolve(destination);
  await syncClientLocales({ check: true });
  const stage = await mkdtemp(join(tmpdir(), 'xr-plugin-pack-'));
  try {
    const app = join(stage, 'package');
    await cp(join(suite, 'packages/xr-app'), app, { recursive: true });
    await cp(join(suite, 'ORIGINS.md'), join(app, 'ORIGINS.md'));
    await cp(join(suite, '../../LICENSE'), join(app, 'LICENSE'));
    const manifest = JSON.parse(await readFile(join(app, 'package.json'), 'utf8'));
    for (const name of manifest.bundledDependencies) {
      await cp(join(suite, 'packages', name.split('/')[1]), join(app, 'node_modules', name), { recursive: true });
    }
    await mkdir(destination, { recursive: true });
    const record = packPackage(app, destination);
    const expected = manifest.bundledDependencies;
    if (expected.some(name => !record.bundled?.includes(name))) throw new Error('XR archive omitted a sibling package');
    await writeFile(join(destination, 'manifest.json'), JSON.stringify({
      harness: '0.2.2-rc.2', suite: manifest.version, archive: record.filename,
      integrity: record.integrity, bundled: record.bundled,
    }, null, 2) + '\n');
    return [join(destination, record.filename)];
  } finally { await rm(stage, { recursive: true, force: true }); }
}
if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  for (const archive of await pack(process.argv[2])) console.log(archive);
}
