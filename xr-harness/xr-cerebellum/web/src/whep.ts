/**
 * Resolve the session Location from a WHEP response.
 *
 * The platform advertises relative signaling URLs by default, and its
 * `Location` is relative too. `new URL(location, whepUrl)` rejects that pair
 * because the base itself is not absolute. Anchor the signaling path to the
 * page first, then resolve the response header against that request URL.
 */
export function resolveWhepSessionUrl(
  location: string | null | undefined,
  whepUrl: string,
  pageHref: string | undefined = globalThis.location?.href,
): string | null {
  const value = String(location || '').trim();
  if (!value) return null;
  const requestUrl = new URL(whepUrl, pageHref || 'http://localhost/');
  return new URL(value, requestUrl).toString();
}

/** Complete ICE gathering before POST; no incomplete SDP-fragment PATCH requests. */
export async function whepOffer(pc: RTCPeerConnection): Promise<string> {
  await pc.setLocalDescription(await pc.createOffer());
  if (pc.iceGatheringState !== 'complete') {
    await new Promise<void>((resolve, reject) => {
      const finish = (error?: Error): void => {
        clearTimeout(timer);
        pc.removeEventListener('icegatheringstatechange', check);
        pc.removeEventListener('connectionstatechange', check);
        if (error) reject(error); else resolve();
      };
      const check = (): void => {
        if (pc.connectionState === 'closed') finish(new Error('WHEP connection closed'));
        else if (pc.iceGatheringState === 'complete') finish();
      };
      const timer = setTimeout(() => finish(new Error('WHEP ICE gathering timed out')), 5000);
      pc.addEventListener('icegatheringstatechange', check);
      pc.addEventListener('connectionstatechange', check);
      check();
    });
  }
  if (!pc.localDescription?.sdp) throw new Error('WHEP offer is empty');
  return pc.localDescription.sdp;
}
