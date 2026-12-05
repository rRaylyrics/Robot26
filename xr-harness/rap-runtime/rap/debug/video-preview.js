'use strict';
// Read-only viewer with a lifetime independent of the action RPC.
const VideoPreview = (() => {
  const $ = s => document.querySelector(s);
  const make = (tag, text) => { const e = document.createElement(tag); if (text) e.textContent = text; return e; };
  let config, device, session;
  const manuallyStopped = new Set();
  function cancelRead(s) {
    if (s.reading) fetch('/api/cancel', {method: 'POST', keepalive: true,
      headers: {'Content-Type': 'application/json', 'X-Debug-Token': config.getToken()},
      body: JSON.stringify({call_id: s.id})}).catch(() => {});
  }
  function stop() {
    const s = session; session = null;
    if (s) {
      cancelRead(s); s.abort.abort(); clearInterval(s.timer);
      for (const tile of s.tiles.values()) {
        tile.close?.();
        if (tile.url) URL.revokeObjectURL(tile.url);
        tile.img.removeAttribute('src');
      }
    }
    $('#video-grid').replaceChildren(); $('#video-status').textContent = '未开启';
    $('#video-stop').disabled = true;
    $('#video-start').disabled = !device || !$('#video-source').value;
  }
  function configure(value) {
    stop(); device = value;
    const caps = (device?.describe.capabilities || []).filter(c =>
      c.definition.access === 'read' && ['rgb_stream', 'rgb'].includes(c.capability));
    const rank = c => (c.capability === 'rgb_stream' ? 0 : 2) + (c.definition.output?.properties?.streams || c.definition.output?.properties?.images ? 0 : 1);
    caps.sort((a, b) => rank(a) - rank(b));
    $('#video-source').replaceChildren(...caps.map(c => {
      const option = make('option', c.instance_id + '.' + c.capability + (c.capability === 'rgb' ? ' · 连续图像' : ' · 视频流'));
      option.value = JSON.stringify({instance_id: c.instance_id, capability: c.capability}); return option;
    }));
    $('#video-source').disabled = $('#video-start').disabled = !caps.length;
    $('#video-status').textContent = caps.length ? '未开启' : '未声明 RGB 预览能力';
    if (caps.length && !manuallyStopped.has(device.id)) start();
  }
  function tileFor(s, name) {
    if (s.tiles.has(name)) return s.tiles.get(name);
    const figure = make('figure'), img = make('img'), caption = make('figcaption');
    const status = make('span', '等待画面'); img.alt = name;
    caption.append(make('strong', name), status); figure.append(img, caption);
    const tile = {figure, img, status, count: 0, received: 0};
    figure.dataset.camera = name;
    const order = camera => ({
      'camera.left_wrist': 0, 'camera.wrist1': 0, 'camera.front': 1, 'camera.head': 1,
      'camera.right_wrist': 2, 'camera.wrist2': 2,
    })[camera] ?? 3;
    const grid = $('#video-grid');
    const next = [...grid.children].find(child => order(child.dataset.camera) > order(name));
    s.tiles.set(name, tile); grid.insertBefore(figure, next || null); return tile;
  }
  function update(s, tile, src, timestamp, objectURL = false) {
    if (session !== s) { if (objectURL) URL.revokeObjectURL(src); return; }
    const previous = tile.url; tile.url = objectURL ? src : null; tile.img.src = src;
    if (previous) URL.revokeObjectURL(previous);
    received(s, tile);
  }
  function received(s, tile) {
    tile.received = Date.now(); tile.count++; tile.figure.dataset.frames = String(tile.count);
    tile.figure.classList.remove('stale'); tile.status.textContent = '';
    showStatus(s);
  }
  function showStatus(s) {
    const tiles = [...s.tiles.values()];
    const playing = tiles.filter(t => t.received && !t.figure.classList.contains('stale')).length;
    const unavailable = tiles.some(t => t.figure.classList.contains('stale'));
    const status = playing ? playing + ' 路预览' : '连接中';
    $('#video-status').textContent = unavailable
      ? (playing ? status + ' · 部分预览异常' : '预览异常 · 可重新连接')
      : status + (s.fallback ? ' · RGB 备用预览' : '');
  }
  function fail(s, tile, message) {
    if (session !== s) return;
    tile.failed = true; tile.figure.classList.add('stale'); tile.status.textContent = message;
    showStatus(s);
  }
  function streamURL(stream, address) {
    const url = stream.url ? new URL(stream.url) : new URL('http://' + address);
    if (!stream.url) {
      if (!stream.endpoint?.startsWith('/') || !Number.isInteger(stream.port) || stream.port < 1 || stream.port > 65535) throw Error('视频地址声明不完整');
      url.port = String(stream.port); url.pathname = stream.endpoint;
    }
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) throw Error('视频地址必须为 HTTP(S)');
    return url;
  }
  async function whepOffer(peer, signal) {
    await peer.setLocalDescription(await peer.createOffer());
    if (peer.iceGatheringState !== 'complete') {
      await new Promise((resolve, reject) => {
        const finish = error => {
          clearTimeout(timer);
          peer.removeEventListener('icegatheringstatechange', check);
          signal.removeEventListener('abort', check);
          if (error) reject(error); else resolve();
        };
        const check = () => {
          if (signal.aborted) finish(signal.reason);
          else if (peer.iceGatheringState === 'complete') finish();
        };
        const timer = setTimeout(() => finish(Error('WebRTC ICE 收集超时')), 5000);
        peer.addEventListener('icegatheringstatechange', check);
        signal.addEventListener('abort', check);
        check();
      });
    }
    signal.throwIfAborted();
    if (!peer.localDescription?.sdp) throw Error('WebRTC 未生成 SDP');
    return peer.localDescription.sdp;
  }
  async function whep(s, tile, url) {
    const peer = new RTCPeerConnection();
    const video = make('video'), controller = new AbortController();
    let sessionURL, frameCallback, closed = false;
    const release = () => {
      if (!sessionURL) return;
      fetch(sessionURL, {method: 'DELETE', credentials: 'omit', keepalive: true}).catch(() => {});
      sessionURL = null;
    };
    const close = () => {
      if (closed) return;
      closed = true;
      clearTimeout(deadline);
      controller.abort();
      release();
      peer.close();
      if (frameCallback !== undefined) video.cancelVideoFrameCallback(frameCallback);
      video.srcObject = null;
    };
    const broken = message => {
      close();
      streamFailure(s, tile, message);
    };
    const deadline = setTimeout(() => broken('WebRTC 超时，未收到画面'), 8000);
    tile.close = close;
    tile.img.hidden = true;
    video.autoplay = video.muted = video.playsInline = true;
    video.setAttribute('aria-label', tile.figure.dataset.camera);
    tile.img.after(video);
    const onFrame = () => {
      if (closed || session !== s) return;
      clearTimeout(deadline);
      received(s, tile);
      if (video.requestVideoFrameCallback) frameCallback = video.requestVideoFrameCallback(onFrame);
    };
    if (video.requestVideoFrameCallback) frameCallback = video.requestVideoFrameCallback(onFrame);
    else video.ontimeupdate = onFrame;
    try {
      peer.addTransceiver('video', {direction: 'recvonly'});
      peer.ontrack = ({track}) => { if (!closed) video.srcObject = new MediaStream([track]); };
      peer.onconnectionstatechange = () => {
        if (!closed && peer.connectionState === 'failed') broken('WebRTC 连接失败');
      };
      const offer = await whepOffer(peer, controller.signal);
      const response = await fetch(url, {method: 'POST', credentials: 'omit', cache: 'no-store',
        headers: {'Content-Type': 'application/sdp'}, body: offer, signal: controller.signal});
      if (!response.ok) throw Error('WHEP HTTP ' + response.status);
      const location = response.headers.get('Location');
      if (location) {
        const resource = new URL(location, response.url || url);
        if (resource.origin === url.origin && !resource.username && !resource.password) sessionURL = resource;
      }
      if (closed) { release(); return; }
      await peer.setRemoteDescription({type: 'answer', sdp: await response.text()});
    } catch (e) {
      if (!closed) broken(e.message + '；请检查视频地址可达性与 CORS');
    }
  }
  async function mjpeg(s, tile, url) {
    const response = await fetch(url, {signal: s.abort.signal, credentials: 'omit', cache: 'no-store'});
    if (!response.ok) throw Error('视频 HTTP ' + response.status);
    if (!response.headers.get('content-type')?.toLowerCase().includes('multipart/x-mixed-replace')) throw Error('视频响应不是 MJPEG');
    const reader = response.body.getReader(), decoder = new TextDecoder();
    let buffer = new Uint8Array(), header = null, size = 0;
    try {
      while (session === s) {
        const {done, value} = await reader.read();
        if (done) throw Error('视频已断开，点击开始预览重连');
        const joined = new Uint8Array(buffer.length + value.length); joined.set(buffer); joined.set(value, buffer.length); buffer = joined;
        if (buffer.length > 8 * 1024 * 1024) throw Error('视频单帧超出预览上限');
        while (buffer.length) {
          if (header === null) {
            let end = -1;
            for (let i = 0; i < buffer.length - 3; i++) {
              if (buffer[i] === 13 && buffer[i + 1] === 10 && buffer[i + 2] === 13 && buffer[i + 3] === 10) { end = i; break; }
            }
            if (end < 0) break;
            header = decoder.decode(buffer.subarray(0, end));
            size = Number(header.match(/content-length:\s*(\d+)/i)?.[1]);
            if (!size || size > 8 * 1024 * 1024 || !/content-type:\s*image\/jpeg/i.test(header)) throw Error('MJPEG 帧头不受支持');
            buffer = buffer.slice(end + 4);
          }
          if (buffer.length < size) break;
          const bytes = buffer.slice(0, size);
          if (bytes[0] !== 255 || bytes[1] !== 216) throw Error('视频帧不是 JPEG');
          update(s, tile, URL.createObjectURL(new Blob([bytes], {type: 'image/jpeg'})),
            header.match(/x-timestamp-unix-ns:\s*(\d+)/i)?.[1], true);
          buffer = buffer.slice(size); header = null;
        }
      }
    } finally { await reader.cancel().catch(() => {}); }
  }
  function frame(s, value) {
    for (const sample of value.samples || []) {
      const streams = sample.values?.streams || (sample.values?.url || sample.values?.endpoint ? [sample.values] : []);
      for (const stream of streams) {
        const tile = tileFor(s, stream.instance_id || sample.target.instance_id);
        if (tile.started) continue; tile.started = true;
        const isWhep = stream.transport === 'whep';
        if (isWhep) s.hasWhep = true;
        try {
          const url = streamURL(stream, s.device.address);
          if (isWhep) {
            whep(s, tile, url).catch(e => streamFailure(s, tile, e.message));
            continue;
          }
          const link = make('a', '打开源地址'); link.href = url.href; link.target = '_blank'; link.rel = 'noopener noreferrer'; tile.figure.append(link);
          if (stream.transport !== 'http' || stream.encoding !== 'mjpeg') throw Error('此格式暂不内嵌，请选择 rgb 连续图像');
          mjpeg(s, tile, url).catch(e => { if (!s.abort.signal.aborted) fail(s, tile, e.message + '；请检查视频地址可达性与 CORS'); });
        } catch (e) { fail(s, tile, e.message); }
      }
      for (const image of sample.values?.images || [sample]) {
        if (!image.data || !['png', 'jpeg', 'jpg'].includes(image.encoding?.toLowerCase())) continue;
        const tile = tileFor(s, image.target?.instance_id || sample.target.instance_id);
        const encoding = image.encoding.toLowerCase() === 'png' ? 'png' : 'jpeg';
        update(s, tile, 'data:image/' + encoding + ';base64,' + image.data, image.timestamp_unix_ns);
      }
    }
  }
  function streamFailure(s, tile, message) {
    fail(s, tile, message);
    if (!s.reading && [...s.tiles.values()].every(t => t.failed)) useRgbFallback(s);
  }
  function useRgbFallback(s) {
    if (session !== s || !s.hasWhep) return;
    const option = JSON.stringify({...s.target, capability: 'rgb'});
    const source = $('#video-source');
    if (![...source.options].some(item => item.value === option)) return;
    source.value = option;
    start(true);
  }
  async function start(fallback = false) {
    stop(); if (!device || !$('#video-source').value) return;
    manuallyStopped.delete(device.id);
    const target = JSON.parse($('#video-source').value), streaming = target.capability === 'rgb_stream';
    const s = {id: config.uid(), device, target, fallback, abort: new AbortController(),
      tiles: new Map(), reading: true, began: Date.now()}; session = s;
    $('#video-stop').disabled = false; $('#video-status').textContent = '连接中';
    s.timer = setInterval(() => {
      for (const tile of s.tiles.values()) if (!tile.failed && Date.now() - (tile.received || s.began) > 3000) {
        if (tile.close && !tile.received) continue; // WHEP has a separate first-frame deadline.
        tile.figure.classList.add('stale'); tile.status.textContent = '超过 3 秒未收到新帧';
      }
      if (s.tiles.size) showStatus(s);
    }, 1000);
    try {
      const response = await fetch('/api/call', {method: 'POST', signal: s.abort.signal,
        headers: {'Content-Type': 'application/json', 'X-Debug-Token': config.getToken()},
        body: JSON.stringify({device: device.id, method: 'rap.v3.RAP/Read', call_id: s.id,
          args: {targets: [target], mode: streaming ? 'ONCE' : 'CONTINUOUS', ...(streaming ? {} : {rate_hz: fallback ? 2 : 5})},
          timeout: streaming ? 15 : 900, limit: 1})});
      if (!response.ok) throw Error((await response.json()).error || '读取失败');
      const reader = response.body.getReader(), decoder = new TextDecoder(); let buffer = '', finished = false;
      while (session === s) {
        const {done, value} = await reader.read(); buffer += decoder.decode(value, {stream: !done});
        let end;
        while ((end = buffer.indexOf('\n')) >= 0) {
          const event = JSON.parse(buffer.slice(0, end)); buffer = buffer.slice(end + 1);
          if (event.kind === 'started' && session !== s) cancelRead(s);
          if (session !== s) continue;
          if (event.kind === 'message') frame(s, event.message);
          if (event.kind === 'error') throw Error(event.error);
          if (event.kind === 'finished') {
            finished = true; s.reading = false;
            if (event.receipt.grpc_status !== 'OK') throw Error(event.receipt.error || event.receipt.grpc_status);
          }
        }
        if (done) break;
      }
      if (session === s && !finished) throw Error('预览读取连接中断');
      if (session === s && !s.tiles.size) throw Error('该能力未返回可预览的 RGB 或视频地址');
      if (session === s && streaming && [...s.tiles.values()].every(tile => tile.failed)) useRgbFallback(s);
      if (session === s && !streaming) throw Error('连续读取已结束，请重新开始预览');
    } catch (e) {
      if (session === s) {
        cancelRead(s); s.abort.abort(); clearInterval(s.timer);
        for (const tile of s.tiles.values()) {
          tile.close?.();
          fail(s, tile, '预览已停止');
        }
        $('#video-status').textContent = e.message;
      }
    }
  }
  function init(value) {
    config = value; $('#video-start').onclick = () => start();
    $('#video-stop').onclick = () => { if (device) manuallyStopped.add(device.id); stop(); };
    $('#video-source').onchange = () => { if (session) start(); };
  }
  return {init, configure, stop};
})();
