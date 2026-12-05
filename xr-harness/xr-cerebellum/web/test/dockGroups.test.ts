import { describe, expect, it } from 'vitest';
import { groupOwner, mergeDockGroups, normalizeDockGroups, type DockGroups } from '../src/dockGroups';

type Panel = 'feed' | 'mail' | 'vla' | 'watcher' | 'task';

describe('dock card groups', () => {
  it('moves a member between groups and keeps the destination window', () => {
    const before: DockGroups<Panel> = { feed: ['mail', 'watcher'], task: ['vla'] };
    const after = mergeDockGroups(before, 'mail', 'vla');
    expect(after).toEqual({ feed: ['watcher'], task: ['vla', 'mail'] });
    expect(groupOwner(after, 'mail')).toBe('task');
    expect(before.feed).toEqual(['mail', 'watcher']);
  });

  it('merges two groups without nesting and ignores a drop into the same group', () => {
    const before: DockGroups<Panel> = { feed: ['mail'], task: ['vla', 'watcher'] };
    expect(mergeDockGroups(before, 'feed', 'mail')).toBe(before);
    expect(mergeDockGroups(before, 'feed', 'task')).toEqual({ task: ['vla', 'watcher', 'feed', 'mail'] });
  });

  it('restores valid members once, rejecting obsolete ids and circular membership', () => {
    expect(normalizeDockGroups(['feed', 'mail', 'vla', 'watcher', 'task'], {
      feed: ['mail', 'feed', 'mail', 'removed'],
      mail: ['feed'],
      task: ['mail', 'vla'],
    })).toEqual({ feed: ['mail'], task: ['vla'] });
  });
});
