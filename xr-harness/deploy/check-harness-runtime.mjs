#!/usr/bin/env node
/** Exercise the native flock dependency resolved by the session persistence consumer. */
import assert from 'node:assert/strict';
import { mkdtemp, open, rm } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

async function check(checkout) {
  const consumer = join(resolve(checkout), 'packages/session/session-persistence-jsonl/package.json');
  const require = createRequire(pathToFileURL(consumer));
  if (process.platform === 'win32') {
    const { acquireLockHandleWin32, releaseLockHandleWin32 } = await import(
      pathToFileURL(join(resolve(checkout), 'packages/session/session-persistence-jsonl/src/win32.ts')).href
    );
    const directory = await mkdtemp(join(tmpdir(), 'xr-harness-semaphore-'));
    const path = join(directory, 'session.lock');
    let handle;
    try {
      handle = await acquireLockHandleWin32(path);
      await assert.rejects(acquireLockHandleWin32(path), { code: 'EBUSY' });
      await releaseLockHandleWin32(handle);
      handle = undefined;
      handle = await acquireLockHandleWin32(path);
      return { ok: true, platform: process.platform, arch: process.arch,
        semaphore: { acquire: true, exclusion: true, release: true } };
    } finally {
      if (handle !== undefined) await releaseLockHandleWin32(handle);
      await rm(directory, { recursive: true, force: true });
    }
  }
  const entry = require.resolve('@deepseek-ai/node-addon-system/flock');
  const { tryLockExclusive } = await import(pathToFileURL(entry).href);
  const directory = await mkdtemp(join(tmpdir(), 'xr-harness-flock-'));
  let first, second;
  try {
    first = await open(join(directory, 'session.lock'), 'a+');
    second = await open(join(directory, 'session.lock'), 'a+');
    // Importing the entry alone does not load system.node. Acquisition must run.
    await tryLockExclusive(first.fd);
    await assert.rejects(tryLockExclusive(second.fd), error => ['EAGAIN', 'EWOULDBLOCK'].includes(error.code));
    await first.close(); first = undefined;
    await tryLockExclusive(second.fd);
    return { ok: true, platform: process.platform, arch: process.arch,
      flock: { acquire: true, exclusion: true, release: true } };
  } finally {
    await first?.close();
    await second?.close();
    await rm(directory, { recursive: true, force: true });
  }
}

try {
  if (process.argv.length !== 3) throw new Error('Pass the pinned Harness checkout directory.');
  console.log(JSON.stringify(await check(process.argv[2])));
} catch (error) {
  console.error(`Harness session runtime check failed: ${error.message}\n`
    + 'Rebuild the complete pinned Harness artifacts, including build:native-system. --reuse-build requires the native payload as well as JavaScript and web assets.');
  process.exitCode = 1;
}
