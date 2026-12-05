/** Move saved local Harness root URLs to the platform's mounted companion. */
export function migrateHarnessUrl(raw: string, platformOrigin: string): string {
  try {
    const target = new URL(raw);
    const platform = new URL(platformOrigin);
    const loopback = (host: string) => ['localhost', '127.0.0.1', '[::1]'].includes(host);
    const sameHost = target.hostname === platform.hostname
      || (loopback(target.hostname) && loopback(platform.hostname));
    if (!sameHost || !['3080', '5007', '5008'].includes(target.port)
      || target.pathname !== '/') return raw;
    const mounted = new URL('/xxrh', platformOrigin);
    target.searchParams.delete('token');
    mounted.search = target.search;
    mounted.hash = target.hash;
    return mounted.toString();
  } catch {
    return raw;
  }
}
