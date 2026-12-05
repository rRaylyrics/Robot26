import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  EMBEDDED_PAGE_URL_KEY,
  LEGACY_EMBEDDED_PAGE_KEYS,
  embeddedPageBlockReason,
  normalizeEmbeddedPageUrl,
  resolveEmbeddedPageUrl,
  resolveEmbeddedPageUrlNow,
} from '../src/embeddedPage';

// Keep deployment-specific .env defaults out of the resolver's unit fixtures.
beforeEach(() => { vi.stubEnv('VITE_EMBEDDED_PAGE_URL', ''); });
afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

describe('normalizeEmbeddedPageUrl', () => {
  it('accepts full HTTP(S) URLs and preserves query/hash routing', () => {
    expect(normalizeEmbeddedPageUrl(' https://example.com/work/?tab=chat#latest '))
      .toBe('https://example.com/work?tab=chat#latest');
    expect(normalizeEmbeddedPageUrl('http://192.0.2.65:5006/'))
      .toBe('http://192.0.2.65:5006/');
  });

  it('adds a convenient scheme for public and LAN host input', () => {
    expect(normalizeEmbeddedPageUrl('www.baidu.com')).toBe('https://www.baidu.com/');
    expect(normalizeEmbeddedPageUrl('10.0.0.65:5006')).toBe('http://10.0.0.65:5006/');
    expect(normalizeEmbeddedPageUrl('localhost:5007')).toBe('http://localhost:5007/');
    expect(normalizeEmbeddedPageUrl('robot.local:5007/chat')).toBe('http://robot.local:5007/chat');
    expect(normalizeEmbeddedPageUrl('[::1]:5007')).toBe('http://[::1]:5007/');
    expect(normalizeEmbeddedPageUrl('chatgpt.com:443/chat')).toBe('https://chatgpt.com/chat');
  });

  it('rejects non-web schemes and malformed values', () => {
    expect(normalizeEmbeddedPageUrl('javascript:alert(1)')).toBeNull();
    expect(normalizeEmbeddedPageUrl('file:///tmp/index.html')).toBeNull();
    expect(normalizeEmbeddedPageUrl('data:text/html,hello')).toBeNull();
    expect(normalizeEmbeddedPageUrl('http://')).toBeNull();
    expect(normalizeEmbeddedPageUrl('')).toBeNull();
  });
});

describe('resolveEmbeddedPageUrl', () => {
  it('uses explicit operator input before env, migration, and fallback', () => {
    expect(resolveEmbeddedPageUrl(
      'https://operator.example/chat',
      'https://env.example',
      'https://legacy.example',
      'https://fallback.example',
    )).toBe('https://operator.example/chat');
  });

  it('skips invalid candidates and can intentionally resolve to empty', () => {
    // The legacy argument is retained for API compatibility but is never an
    // implicit page choice.
    expect(resolveEmbeddedPageUrl('', 'javascript:bad', 'http://legacy.example/', '')).toBe('');
    expect(resolveEmbeddedPageUrl('', 'javascript:bad', '', '')).toBe('');
  });

  it('keeps an explicitly cleared runtime value empty across reloads', () => {
    vi.stubGlobal('window', {
      localStorage: {
        getItem: (key: string) => key === EMBEDDED_PAGE_URL_KEY ? '' : null,
      },
    });
    expect(resolveEmbeddedPageUrlNow('https://fallback.example/')).toBe('');
  });

  it('skips a malformed stored value and recovers to the configured fallback', () => {
    vi.stubGlobal('window', {
      localStorage: {
        getItem: (key: string) => key === EMBEDDED_PAGE_URL_KEY ? 'javascript:bad' : null,
      },
    });
    expect(resolveEmbeddedPageUrlNow('https://fallback.example/'))
      .toBe('https://fallback.example/');
  });

  it('uses the fallback only when the runtime key has never been written', () => {
    vi.stubGlobal('window', {
      localStorage: { getItem: () => null },
    });
    expect(resolveEmbeddedPageUrlNow('https://fallback.example/'))
      .toBe('https://fallback.example/');
  });

  it('does not resurrect a former XR-Harness page key as an implicit preset', () => {
    vi.stubGlobal('window', {
      localStorage: {
        getItem: (key: string) => {
          if (key === LEGACY_EMBEDDED_PAGE_KEYS[0]) return 'http://192.0.2.65:5007/';
          if (key === 'xr.brainChatUrl') return 'http://192.0.2.65:5058/';
          return null;
        },
      },
    });
    expect(resolveEmbeddedPageUrlNow()).toBe('');
  });

  it('resolves a deployment path against the console origin', () => {
    vi.stubEnv('VITE_EMBEDDED_PAGE_URL', '/xxrh');
    vi.stubGlobal('window', {
      location: { origin: 'http://robot.local:5217' },
      localStorage: { getItem: () => null },
    });
    expect(resolveEmbeddedPageUrlNow()).toBe('http://robot.local:5217/xxrh');
  });

  it('keeps the generic surface empty when no explicit URL is configured', () => {
    vi.stubGlobal('window', {
      localStorage: { getItem: () => null },
    });
    expect(resolveEmbeddedPageUrlNow()).toBe('');
  });
});

describe('embeddedPageBlockReason', () => {
  it('flags mixed content before an iframe is mounted', () => {
    expect(embeddedPageBlockReason(
      'http://robot.local:5006/',
      'https://robot.local:5006/',
    )).toBe('mixed-content');
  });

  it('flags recursive embedding of the current route but allows a distinct path', () => {
    expect(embeddedPageBlockReason(
      'https://robot.local:5006/',
      'https://robot.local:5006/',
    )).toBe('self-embed');
    expect(embeddedPageBlockReason(
      'https://robot.local:5006/xxrh/',
      'https://robot.local:5006/',
    )).toBeNull();
  });
});
