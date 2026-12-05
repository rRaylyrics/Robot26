/** 面板贡献的编译期契约（2026-11 平台插件化）。
 *
 * `src/panels/index.ts` 用 `import.meta.glob` 在构建期收集
 * `src/panels/contributions/*.ts`；后端用
 * `cerebellum/plugins/panels/manifests/*.json` 声明同一批可信面板。两者
 * 不是同一份文件，因此这里做自动对账：每个编译期贡献必须有同 id、同 slot
 * 的后端清单，反之亦然。新增面板只加两个文件，这个测试自动覆盖，不需要
 * 手写登记表。
 */
import { readFileSync, readdirSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import type { PanelContribution } from '../src/panels/registry';

interface PanelManifest {
  id: string;
  slot: string;
  protocol: string;
  version: string;
  enabled: boolean;
}

const contributions = import.meta.glob<{ default: PanelContribution }>(
  '../src/panels/contributions/*.ts',
  { eager: true },
);

// vitest 的 cwd 是 web/；显式解析到仓库内后端清单目录。
const manifestsDir = resolve(process.cwd(), '../cerebellum/plugins/panels/manifests');

function backendManifests(): PanelManifest[] {
  return readdirSync(manifestsDir)
    .filter((name) => name.endsWith('.json'))
    .sort()
    .map((name) => JSON.parse(
      readFileSync(`${manifestsDir}/${name}`, 'utf8'),
    ) as PanelManifest);
}

describe('编译期面板贡献 ↔ 后端清单契约', () => {
  it('每个贡献都有同 id + slot 的后端清单，且没有孤儿清单', () => {
    const compiled = Object.entries(contributions).map(([path, module]) => {
      expect(module.default, `${path} 缺少 default definePanel(...)`).toBeTruthy();
      return { path, id: module.default.id, slot: module.default.slot };
    });
    const backend = backendManifests();
    const byId = new Map(backend.map((item) => [item.id, item]));

    expect(compiled.length).toBeGreaterThan(0);
    expect(backend.length).toBe(compiled.length);
    for (const contribution of compiled) {
      const manifest = byId.get(contribution.id);
      expect(manifest, `${contribution.path} 没有后端清单 ${contribution.id}.json`).toBeTruthy();
      expect(manifest?.slot, `${contribution.id} 的挂载点不一致`).toBe(contribution.slot);
      expect(manifest?.protocol).toBe('panel-manifest-v1');
    }
    expect(new Set(compiled.map((item) => item.id))).toEqual(
      new Set(backend.map((item) => item.id)),
    );
  });

  it('清单与贡献的 id/slot 都不含动态或未知挂载点', () => {
    for (const manifest of backendManifests()) {
      expect(manifest.id).toMatch(/^[a-z][a-z0-9_.-]{0,63}$/);
      expect(manifest.slot).toBe('sysmon.after-header');
    }
  });
});
