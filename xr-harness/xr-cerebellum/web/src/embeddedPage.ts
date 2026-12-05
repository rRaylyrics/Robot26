/**
 * Generic URL state for the right-hand embedded web surface.
 *
 * This module deliberately has no XR-Harness, robot, or API knowledge.  The
 * page host only needs a safe HTTP(S) URL; the document itself owns its
 * application state inside the iframe. The component supplies its default
 * page as a fallback, while an operator can save another URL.
 */

/** Runtime key for the page shown by the generic embedded surface. */
export const EMBEDDED_PAGE_URL_KEY = 'xr.embeddedPageUrl';

/** Optional build-time default.  Kept separate from the Agent/XRH URL key. */
export const EMBEDDED_PAGE_ENV = 'VITE_EMBEDDED_PAGE_URL';

/**
 * Kept as a compatibility export for code that used to know about the old
 * brain-sidebar key.  It is intentionally not read by the generic page
 * resolver: an old XR-Harness URL must not silently become a new page
 * preset.  In particular, do not read `xr.brainChatUrl` here: that key
 * belongs to the brain API transport.
 */
export const LEGACY_EMBEDDED_PAGE_KEYS = ['xr.xrhChatUrl'] as const;

function isPrivateOrLocalHost(value: string): boolean {
  const host = value.toLowerCase().replace(/^\[|\]$/g, '').replace(/[.]$/, '');
  if (host === 'localhost' || host === '127.0.0.1' || host === '::1'
    || host.endsWith('.local') || host.endsWith('.lan')) return true;
  const octets = host.split('.').map(Number);
  if (octets.length !== 4 || octets.some((n) => !Number.isInteger(n) || n < 0 || n > 255)) {
    return false;
  }
  return octets[0] === 10
    || (octets[0] === 172 && octets[1]! >= 16 && octets[1]! <= 31)
    || (octets[0] === 192 && octets[1] === 168)
    || (octets[0] === 169 && octets[1] === 254);
}

/**
 * Normalize an operator-entered page URL.
 *
 * Unlike the brain API base normalizer, this preserves query strings and
 * fragments: a generic page may need either of them for routing or a signed
 * link.  Only HTTP(S) documents are accepted so `javascript:`, `file:`, and
 * `data:` cannot be smuggled into the iframe URL.
 */
export function normalizeEmbeddedPageUrl(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  // Reject `javascript:`, `file:`, `data:` and other explicit non-web
  // schemes before adding a convenience scheme to `www.example.com`.  A
  // hostname followed by a numeric port (`localhost:5007`) is not a scheme.
  const hasWebScheme = /^https?:\/\//i.test(trimmed);
  const looksLikeHostPort = /^(?:localhost|[a-z\d.-]+|\[[a-f\d:]+\]):\d+(?:[/?#]|$)/i.test(trimmed);
  if (!hasWebScheme && /^[a-z][a-z\d+.-]*:/i.test(trimmed) && !looksLikeHostPort) return null;
  let withScheme = trimmed;
  if (!hasWebScheme) {
    // Public names default to HTTPS.  Robot/LAN addresses commonly expose a
    // plain HTTP service, so keep the convenient no-scheme form usable there.
    const hostPart = trimmed.split(/[/?#]/, 1)[0]!.replace(/:\d+$/, '');
    withScheme = `${isPrivateOrLocalHost(hostPart) ? 'http' : 'https'}://${trimmed}`;
  }
  let parsed: URL;
  try {
    parsed = new URL(withScheme);
  } catch {
    return null;
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return null;
  if (!parsed.hostname) return null;

  // Keep the root slash stable and remove only redundant trailing slashes on
  // non-root paths.  URL#toString() may otherwise add a slash inconsistently
  // between browser implementations, which causes needless iframe reloads.
  const path = parsed.pathname === '/'
    ? '/'
    : parsed.pathname.replace(/\/+$/, '') || '/';
  return `${parsed.protocol}//${parsed.host}${path}${parsed.search}${parsed.hash}`;
}

/**
 * Resolve the generic page URL from explicit runtime input, build-time input,
 * and finally a caller-owned fallback.  `legacyUrl` remains in the signature
 * for source compatibility with older callers, but is ignored on purpose so
 * a former product URL cannot reappear as an implicit preset.
 * Empty result means the UI should show its URL entry state rather than
 * creating an iframe.
 */
export function resolveEmbeddedPageUrl(
  override: string,
  envUrl: string | undefined,
  legacyUrl = '',
  fallbackUrl = '',
): string {
  // Do not let an old XR-Harness/brain URL become a shipped default.  Keep
  // the argument to avoid breaking integrations compiled against the former
  // four-argument helper.
  void legacyUrl;
  return normalizeEmbeddedPageUrl(override)
    ?? normalizeEmbeddedPageUrl(envUrl ?? '')
    ?? normalizeEmbeddedPageUrl(fallbackUrl)
    ?? '';
}

/**
 * Browser-side resolution with per-operator persistence.
 *
 * `fallbackUrl` is intentionally supplied by the caller.  Keeping it out of
 * this module is what lets the generic surface stay independent from the
 * Agent/XR-Harness transport.  With no explicit runtime or build-time value,
 * this returns the empty string and the UI remains at its URL entry state.
 */
export function resolveEmbeddedPageUrlNow(fallbackUrl = ''): string {
  let override = '';
  let overridePresent = false;
  try {
    const stored = window.localStorage.getItem(EMBEDDED_PAGE_URL_KEY);
    overridePresent = stored !== null;
    override = stored ?? '';
  } catch {
    // Private browsing / disabled storage: use env and the caller fallback.
  }
  const configured = (import.meta.env.VITE_EMBEDDED_PAGE_URL as string | undefined) ?? '';
  const envUrl = configured.startsWith('/') && typeof window !== 'undefined'
    ? new URL(configured, window.location.origin).toString() : configured;
  // An empty runtime value is a deliberate "no page" choice (the Clear
  // button writes it).  Do not resurrect a build/deployment fallback after a
  // reload just because the operator cleared the rail.  A non-empty value
  // that was written by an older build or edited by hand may be malformed;
  // let the normal candidate chain recover to env/fallback in that case.
  if (overridePresent && !override.trim()) return '';
  return resolveEmbeddedPageUrl(override, envUrl, '', fallbackUrl);
}

/**
 * Explain browser-level URL constraints before an iframe is mounted.
 * Returns null when the target is safe to attempt.
 */
export function embeddedPageBlockReason(
  targetUrl: string,
  pageUrl = typeof window !== 'undefined' ? window.location.href : '',
): 'mixed-content' | 'self-embed' | null {
  let target: URL;
  let page: URL;
  try {
    target = new URL(targetUrl);
    page = new URL(pageUrl || 'http://127.0.0.1/');
  } catch {
    return null;
  }

  // An HTTPS console cannot load an HTTP child; browsers reject it before the
  // iframe's load/error events, so give the operator an actionable message.
  if (page.protocol === 'https:' && target.protocol === 'http:') return 'mixed-content';

  // Loading this exact console route inside itself creates an unbounded iframe
  // tree.  The operator should enter a separate Harness/page URL.
  const stripSlash = (path: string) => path.replace(/\/+$/, '') || '/';
  if (target.origin === page.origin && stripSlash(target.pathname) === stripSlash(page.pathname)) {
    return 'self-embed';
  }
  return null;
}
