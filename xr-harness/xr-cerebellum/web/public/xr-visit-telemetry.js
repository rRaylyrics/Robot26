/* Managed, same-origin Harness iframe only. Report byte counts to its console tab. */
(() => {
  if (window === window.parent || !/^\/xxrh(?:\/|$)/.test(location.pathname)) return;
  try {
    if (window.parent.location.origin !== location.origin) return;
  } catch {
    return;
  }

  const localHarness = (value) => {
    try {
      const url = new URL(value, location.href);
      if (url.protocol === 'ws:') url.protocol = 'http:';
      else if (url.protocol === 'wss:') url.protocol = 'https:';
      return url.origin === location.origin && (/^\/xxrh(?:\/|$)/.test(url.pathname)
        || url.pathname === '/xr-visit-telemetry.js');
    } catch {
      return false;
    }
  };
  const encoder = new TextEncoder();
  function byteLength(value) {
    if (typeof value === 'string') return encoder.encode(value).byteLength;
    if (value instanceof Blob) return value.size;
    if (value instanceof ArrayBuffer || ArrayBuffer.isView(value)) return value.byteLength;
    if (value instanceof URLSearchParams) return byteLength(value.toString());
    if (value instanceof FormData) {
      let length = 0;
      value.forEach((part, name) => { length += byteLength(part) + byteLength(name); });
      return length;
    }
    return 0;
  }

  let down = 0, up = 0;
  let timer;
  function publish() {
    clearTimeout(timer);
    timer = undefined;
    if (!down && !up) return;
    window.parent.postMessage({ type: 'xr-visit-harness-traffic', down, up }, location.origin);
    down = 0;
    up = 0;
  }
  function add(received, sent) {
    down += received;
    up += sent;
    if (timer === undefined && (down || up)) timer = setTimeout(publish, 1000);
  }

  if (typeof PerformanceObserver === 'function') {
    new PerformanceObserver(list => {
      for (const entry of list.getEntries()) {
        if (localHarness(entry.name)) add(entry.transferSize || 0, 0);
      }
    }).observe({ type: 'resource', buffered: true });
  }

  // The parent already owns the iframe HTML entry. Observe its own resources
  // here, plus application payloads unavailable to Resource Timing.
  const fetchNative = window.fetch;
  window.fetch = function(resource, options) {
    const request = fetchNative.call(this, resource, options);
    const url = resource instanceof Request ? resource.url : resource;
    if (options?.body != null && localHarness(url)) add(0, byteLength(options.body));
    return request;
  };

  window.WebSocket = new Proxy(window.WebSocket, {
    construct(Target, args, NewTarget) {
      const socket = Reflect.construct(Target, args, NewTarget);
      if (!localHarness(socket.url)) return socket;
      socket.addEventListener('message', event => add(byteLength(event.data), 0));
      const sendNative = socket.send;
      socket.send = function(data) {
        const open = this.readyState === Target.OPEN;
        const result = sendNative.call(this, data);
        if (open) add(0, byteLength(data));
        return result;
      };
      return socket;
    },
  });
  window.addEventListener('pagehide', publish);
})();
