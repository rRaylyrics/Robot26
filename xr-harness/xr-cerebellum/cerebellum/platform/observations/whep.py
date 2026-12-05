"""Shared WHEP receive and fan-out transport, independent of recording policy."""
from __future__ import annotations
import collections
import logging
import os
import socket
import threading
import time
import uuid

from cpu_accounting import cpu_scope

logger = logging.getLogger(__name__)


def _receive_buffers(pc):
    """Bounded burst headroom for H.264 keyframes on this receiver's sockets.

    aioice currently requests 256 KiB. Allow bounded burst headroom for
    high-detail keyframes; do not change OS/global defaults
    or another peer's sockets. The transport internals are optional diagnostics:
    unsupported versions retain their existing buffer and normal error handling.
    """
    observed = []
    seen = set()
    for receiver in getattr(pc, 'getReceivers', lambda: [])():
        ice = getattr(getattr(receiver, 'transport', None), 'transport', None)
        connection = getattr(getattr(ice, 'iceGatherer', None), '_connection', None)
        for protocol in getattr(connection, '_protocols', ()):
            transport = getattr(protocol, 'transport', None)
            sock = transport.get_extra_info('socket') if transport is not None else None
            if sock is None or sock.fileno() in seen:
                continue
            seen.add(sock.fileno())
            for size in (4*1024*1024, 1024*1024):
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, size)
                    break
                except OSError:
                    continue
            try:
                observed.append(sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF))
            except OSError:
                pass
    return observed

# aiortc gathers ICE candidates through aioice's module function. Bind the
# filter to the receiver context instead of racing process-global replacement
# and restoration when several atomic camera sources run concurrently.
from contextvars import ContextVar
_ice_addresses = ContextVar('observation_ice_addresses', default=frozenset())
_ice_filter_lock = threading.Lock()


def _install_ice_filter():
    import aioice.ice as ice
    with _ice_filter_lock:
        if getattr(ice.get_host_addresses, '_observation_filter', False):
            return
        original=ice.get_host_addresses
        def filtered(*args, **kwargs):
            addresses=original(*args, **kwargs)
            allowed=_ice_addresses.get()
            return ([address for address in addresses if address in allowed] or addresses) if allowed else addresses
        filtered._observation_filter=True
        ice.get_host_addresses=filtered


class _WhepConsumer:
    """常驻 WHEP 流的一个读者：独立有界队列 + 就绪集，接口对齐录制器用到的部分。

    关键纪律：慢读者只丢自己的旧帧（dropped 计数），绝不阻塞收流线程，也不影响
    其它读者（例如另一个录制/预览）。``stop()`` 只退订，不停掉共享的常驻流。
    """

    def __init__(self, producer: "_WhepStreams", name: str, *, maxlen: int = 96):
        self._producer = producer
        self.name = str(name)
        self.whep_urls = dict(producer.whep_urls)
        self.frames: collections.deque = collections.deque(maxlen=maxlen)
        self.condition = threading.Condition()
        self.ready: set[str] = set()
        self.received = 0
        self.dropped = 0
        self.closed = False

    def _push(self, payload) -> None:
        with self.condition:
            if self.closed:
                return
            if len(self.frames) >= self.frames.maxlen:
                self.dropped += 1
            self.frames.append(payload)
            self.received += 1
            self.ready.add(payload.get("camera"))
            self.condition.notify_all()

    def take(self, timeout: float):
        with self.condition:
            if not self.frames:
                self.condition.wait(timeout)
            return self.frames.popleft() if self.frames else None

    def wait_some(self, timeout: float) -> float:
        started = time.monotonic()
        deadline = started + max(0.0, float(timeout))
        with self.condition:
            while not self.ready:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.condition.wait(min(remaining, 0.05))
        return round((time.monotonic() - started) * 1000.0, 1)

    def wait_ready(self, timeout: float) -> float:
        wanted = {camera for camera, url in self.whep_urls.items() if url}
        started = time.monotonic()
        deadline = started + max(0.0, float(timeout))
        with self.condition:
            while wanted and not wanted <= self.ready:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.condition.wait(min(remaining, 0.05))
        return round((time.monotonic() - started) * 1000.0, 1)

    def discard_pending(self) -> int:
        with self.condition:
            dropped = len(self.frames)
            self.frames.clear()
            self.dropped = 0
            return dropped

    def stop(self) -> None:
        with self.condition:
            self.closed = True
            self.frames.clear()
            self.condition.notify_all()
        self._producer._unsubscribe(self.name)

    def stats(self) -> dict:
        with self.condition:
            return {"received": self.received, "pending": len(self.frames),
                    "dropped": self.dropped, "cameras_ready": sorted(self.ready),
                    "transport": "whep_shared", "consumer": self.name}


def _whep_interface_addresses(hosts) -> list[str]:
    """去媒体服务器要走哪块网卡？返回那块网卡的本机地址（可多个）。

    当本机同时连接 LAN 和 VPN 时，各接口可能使用不同的 MTU。
    aiortc 默认把所有网卡都当 host candidate 报给 MediaMTX，ICE 选中哪一对是
    **随机的**；选中 Tailscale/VPN 那对时，DTLS 证书飞行（>MSS）被分片，
    分片丢一个就握手失败——表现就是"约 1/5 会话握手成功但永远收不到帧"
    （日志：DTLS handshake failed (connection error)，ICE 已 completed）。
    只在这块"真能到服务器"的网卡上收发候选，握手就稳定了。

    做法：UDP socket 连一下媒体服务器地址（不发包），读内核选出来的源地址。
    """
    addresses: list[str] = []
    for host in hosts or ():
        try:
            infos = socket.getaddrinfo(host, 9, type=socket.SOCK_DGRAM)
        except OSError:
            continue
        for family, socktype, proto, _canon, sockaddr in infos:
            try:
                with socket.socket(family, socktype, proto) as sock:
                    sock.settimeout(0.5)
                    sock.connect(sockaddr)
                    local = sock.getsockname()[0]
            except OSError:
                continue
            if local and local not in addresses:
                addresses.append(local)
    return addresses


class _WhepStreams:
    """WHEP 接入（aiortc），逐帧产出带平台接收时钟的解码帧。

    每帧 payload = {camera, timestamp_unix_ms, timestamp_source, pts,
    width, height, frame}。``frame`` 是 aiortc 的 av.VideoFrame：录制线程拿它
    压成归档 JPEG（_whep_frame_jpeg）。当前 timestamp_source=receive_wallclock、
    clock_id=platform.receipt，不代表传感器曝光时间。队列只留最近
    96 帧（≈1s，三路 30fps）——像素帧比只有元数据时重得多，录制线程跟不上时
    宁可如实丢帧（dropped），也不无限攒内存。
    """

    def __init__(self, whep_urls: dict[str, str], *, loop=None,
                 frame_observer=None, retain_frames=True) -> None:
        self.whep_urls = dict(whep_urls)
        # 多消费者 fan-out（2026-11）：常驻流可以被录制等读者共享，各读各的有界
        # 队列；慢消费者丢自己的旧帧，不拖慢收流，也不影响其它消费者。
        self._consumers: dict[str, "_WhepConsumer"] = {}
        self._consumer_lock = threading.Lock()
        # 2026-10-27：常驻回看池（h264_ring）需要**每一帧**的解码结果，而录制
        # 线程只消费自己需要的采样点。observer(camera, payload) 在这里被调用：
        # 失败只记错误，永远不影响收流（回看是增强，录制是主业务）。
        self.frame_observer = frame_observer
        self.frames: collections.deque = collections.deque(maxlen=96 if retain_frames else 0)
        self.condition = threading.Condition()
        self.stop_event = threading.Event()
        self.reconfigure = {camera: threading.Event() for camera in self.whep_urls}
        # Set only after the receive thread has completed its cleanup. The
        # service uses this (not the mere return of stop()) before handing the
        # same capability to RAP.
        self.stopped_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.received = 0
        self.dropped = 0
        self.errors = 0
        self.reconnects = 0
        self.last_error = ""
        # 已经出过第一帧的相机（start() 里的就绪等待用）。
        self.ready: set[str] = set()
        # 实际用来收流的本机地址（诊断用；见 _whep_interface_addresses）。
        self.local_addresses: list[str] = []
        self.receive_buffers: dict[str, list[int]] = {}
        self._pc = None
        self._session = None

    def start(self) -> "_WhepStreams":
        self.thread = threading.Thread(target=self._run, name="platform-whep", daemon=True)
        self.thread.start()
        return self

    def wait_some(self, timeout: float) -> float:
        """等到**至少一路**出首帧（最多 timeout 秒），返回等待毫秒。

        用来快速判断"WHEP 这条链通不通"：通就继续等齐三路，一路都不通就是媒体
        服务/网络不可用，立刻降级观测流，别让录制空转。
        """
        started = time.monotonic()
        deadline = started + max(0.0, float(timeout))
        with self.condition:
            while not self.ready and not self.stop_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.condition.wait(min(remaining, 0.05))
        return round((time.monotonic() - started) * 1000.0, 1)

    def wait_ready(self, timeout: float) -> float:
        """等三路都出过第一帧（最多 timeout 秒），返回实际等待毫秒。

        WHEP 从建连到首帧实测 0.8–1.6s（空 ICE 表后）。recorder 在任务启动**之前**
        建流，这里把它等成"已就绪"再放任务跑：否则任务开头那一两秒注定没有画面，
        回放时间轴的左缘就比动作晚——而这段空的成因（建连慢）跟记录本身无关。
        某路相机坏了也不会拖住任务：超时即返回，缺的那路按 dropped/缺档如实记。
        """
        wanted = {camera for camera, url in self.whep_urls.items() if url}
        if not wanted:
            return 0.0
        started = time.monotonic()
        deadline = started + max(0.0, float(timeout))
        with self.condition:
            while not wanted <= self.ready and not self.stop_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.condition.wait(min(remaining, 0.05))
        return round((time.monotonic() - started) * 1000.0, 1)

    def discard_pending(self) -> int:
        """丢弃建流期攒下的帧（就绪前的"半套"画面），返回丢弃数。

        三路是各自建连的：先到的相机可能在另外两路还没出图时就已经攒了半秒帧。
        这批帧进入采样会让包开头出现「只有一路」的样本（实测开头十几拍就缺两路）
        ——建流期的画面本来就不是任务内容，宁可从"三路都就绪"那一拍开始记。
        """
        with self.condition:
            dropped = len(self.frames)
            self.frames.clear()
            # 建流期的溢出（消费者还没起来）不是录制丢帧，清账免得误判。
            self.dropped = 0
            return dropped

    @cpu_scope("media_transport")
    def _run(self) -> None:
        import asyncio

        async def main():
            from .media_cpu import start_loop_accounting

            self._loop=asyncio.get_running_loop()
            start_loop_accounting(self._loop)
            self._main_task=asyncio.current_task()
            if self.stop_event.is_set(): return
            import aiohttp
            from aiortc import (RTCConfiguration, RTCPeerConnection,
                                RTCSessionDescription)
            # 只在这块"能到媒体服务器"的网卡上报 host candidate：否则 ICE 可能
            # 选中 Tailscale/VPN（MTU 1280/1400）那一对，DTLS 握手分片丢失后
            # 整路永远收不到帧（详见 _whep_interface_addresses 的现场分析）。
            from urllib.parse import urlparse
            hosts = {urlparse(url).hostname for url in self.whep_urls.values() if url}
            allowed = set(_whep_interface_addresses(hosts))
            self.local_addresses = sorted(allowed)
            _install_ice_filter()
            _ice_addresses.set(frozenset(allowed))
            # 必须显式给空 iceServers：aiortc 的默认配置带公共 STUN
            # (stun.l.google.com:19302)，setLocalDescription 会等 STUN 回包——
            # 现场没有外网时每次连接白等 aioice 的 5s 超时，实测首帧晚 6–7s，
            # 任务开头那几秒就没有画面。本机/局域网用 host candidate 直连即可
            # （MediaMTX 就在同一个网段），空表让 gather 立刻完成。
            configuration = RTCConfiguration(iceServers=[])
            async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=self.HTTP_TIMEOUT_S,
                                                  sock_connect=3,
                                                  sock_read=5)) as session:
                self._session = session
                tasks = [
                    asyncio.create_task(self._probe(camera, url, RTCPeerConnection,
                                                    RTCSessionDescription, configuration))
                    for camera, url in self.whep_urls.items() if url
                ]
                await asyncio.gather(*tasks, return_exceptions=True)

        try:
            asyncio.run(main())
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001 - 流失败由录制线程按错误计数
            self.errors += 1
            self.last_error = f"{type(exc).__name__}: {exc}"
            import traceback
            traceback.print_exc()
        finally:
            self._loop=None
            self._main_task=None
            self.stopped_event.set()

    # 单路 WHEP 连接看门狗（见 _probe_once）：偶发一次"握手成功但不出帧"的
    # 会话（实测约 1/10，MediaMTX 侧不记 error），死等只会让整路缺席。
    # 首帧延迟的**主因是相机关键帧间隔**：实测 GOP=60 帧（2s），新读者要等下一个
    # 关键帧，所以正常首帧 0.3–2.0s（中位 1.65s）。判死阈值必须大于 GOP，否则
    # 会在关键帧到达前误杀 → 重连 → 再等一个 GOP，相机就"晚开"好几秒（现场
    # run-34a4d4857eaf 前视相机晚 0.72s 就是这么来的）。4.0s = 2s GOP ×2 的余量。
    #
    # The startup budget below is a *wall-clock* bound for one whole attempt,
    # not just the post-connect watchdog. SDP/ICE, the WHEP POST and the
    # DELETE/PC cleanup happen outside the watchdog and must be accounted for.
    CONNECT_TIMEOUT_S = 4.0
    STALL_TIMEOUT_S = 3.0
    RECONNECT_DELAY_S = 0.2
    ICE_GATHER_TIMEOUT_S = 5.0
    ICE_GATHER_POLL_S = 0.1
    HTTP_TIMEOUT_S = 8.0
    PC_CLOSE_TIMEOUT_S = 1.0
    WHEP_DELETE_TIMEOUT_S = 1.0
    CLEANUP_TIMEOUT_S = PC_CLOSE_TIMEOUT_S + WHEP_DELETE_TIMEOUT_S
    STOP_TIMEOUT_S = 3.0

    @classmethod
    def attempt_budget_s(cls) -> float:
        """Worst-case wall clock for one connection attempt, including cleanup."""
        return (cls.ICE_GATHER_TIMEOUT_S + cls.HTTP_TIMEOUT_S +
                cls.CONNECT_TIMEOUT_S + cls.CLEANUP_TIMEOUT_S)

    @classmethod
    def startup_budget_s(cls) -> float:
        """Bounded readiness window for the owner of this transport.

        A receiver may legitimately miss the first keyframe, hit its own
        CONNECT_TIMEOUT_S after SDP/ICE, reconnect, and then wait for another
        GOP before producing its first frame.  The startup window therefore
        covers two complete attempts (each with its own SDP/ICE setup,
        watchdog and cleanup) plus the reconnect delay.  It remains finite; the
        per-attempt watchdogs are unchanged.
        """
        return 2 * cls.attempt_budget_s() + cls.RECONNECT_DELAY_S

    async def _probe(self, camera, url, pc_cls, desc_cls, configuration=None) -> None:
        """一路 WHEP 的常驻订阅：断了就重连（每路独立，互不影响）。"""
        import asyncio
        while not self.stop_event.is_set():
            self.reconfigure[camera].clear()
            try:
                await self._probe_once(camera, url, pc_cls, desc_cls, configuration)
            except Exception as exc:  # noqa: BLE001 - 断流/建连失败都走重连
                self.errors += 1
                self.last_error = f"{camera}: {type(exc).__name__}: {exc}"
                logger.info('shared WHEP reconnect camera=%s reason=%s', camera, str(exc))
            if self.stop_event.is_set():
                return
            # 单路断流不能拖垮整包：短暂退避后重来，三路尽量保持齐套。
            self.reconnects += 1
            await asyncio.sleep(self.RECONNECT_DELAY_S)

    def request_reconnect(self, camera):
        """A confirmed render format change bypasses the stall watchdog.

        The resident receive task still owns cleanup and the next connection;
        the requester must not create a competing transport.
        """
        self.reconfigure[camera].set()

    async def _probe_once(self, camera, url, pc_cls, desc_cls, configuration=None) -> None:
        """建一次 WHEP 会话并维持到断流/停止；异常即判定这一路失效。"""
        import asyncio
        from urllib.parse import urljoin
        pc = pc_cls(configuration=configuration) if configuration is not None else pc_cls()
        pc._observation_epoch=uuid.uuid4().hex
        transceiver = pc.addTransceiver("video", direction="recvonly")
        from .h264_source import attach

        tap = attach(getattr(transceiver, 'receiver', None),
                     retain_encoded=self.frame_observer is not None)
        if self.frame_observer is not None:
            pc._observation_encoded = tap
        track_tasks = []
        stats = {"frames": 0, "last_frame": 0.0}
        session_location = {"url": ""}

        @pc.on("track")
        def on_track(track):
            if track.kind != "video":
                return
            async def reader():
                while not self.stop_event.is_set():
                    try:
                        frame = await track.recv()
                    except Exception:
                        return
                    stats["frames"] += 1
                    stats["last_frame"] = time.monotonic()
                    await self._on_frame(camera, frame, pc)
            track_tasks.append(asyncio.ensure_future(reader()))

        try:
            async def prepare_local():
                await pc.setLocalDescription(await pc.createOffer())
                gather_steps=max(1,int(self.ICE_GATHER_TIMEOUT_S/self.ICE_GATHER_POLL_S))
                for _ in range(gather_steps):
                    if pc.iceGatheringState == "complete" or self.stop_event.is_set():
                        break
                    await asyncio.sleep(self.ICE_GATHER_POLL_S)
            await asyncio.wait_for(prepare_local(), self.ICE_GATHER_TIMEOUT_S)
            self.receive_buffers[camera] = _receive_buffers(pc)

            async def prepare_remote():
                resp = await self._session.post(
                    url, data=pc.localDescription.sdp,
                    headers={"Content-Type": "application/sdp"})
                if resp.status not in (200, 201):
                    raise RuntimeError(f"WHEP {resp.status} {(await resp.text())[:120]}")
                # WHEP 会话 URL（Location）：关流时 DELETE 掉，别让服务端把旧会话
                # 留到 ICE 超时才回收——旧会话占着 reader，会让新会话偶发不出帧。
                location = resp.headers.get("Location") or ""
                if location:
                    session_location["url"] = urljoin(str(resp.url), location)
                await pc.setRemoteDescription(desc_cls(await resp.text(), "answer"))
            await asyncio.wait_for(prepare_remote(), self.HTTP_TIMEOUT_S)
            # 看门狗：建连后首帧超时 / 已出帧后又断（连接状态 failed 或长时间
            # 没有新帧）都算这一路失效，交给 _probe 重连。
            connected_at = time.monotonic()
            while not self.stop_event.is_set():
                await asyncio.sleep(0.1)
                if self.reconfigure[camera].is_set():
                    raise RuntimeError('WHEP render configuration changed')
                if pc.connectionState in ("failed", "closed"):
                    raise RuntimeError(f"connection {pc.connectionState}")
                last = stats["last_frame"]
                if not last:
                    if time.monotonic() - connected_at > self.CONNECT_TIMEOUT_S:
                        raise RuntimeError("no frame after WHEP connect")
                elif time.monotonic() - last > self.STALL_TIMEOUT_S:
                    raise RuntimeError("WHEP stream stalled")
        finally:
            async def cleanup():
                for task in track_tasks:
                    task.cancel()
                try:
                    await asyncio.wait_for(pc.close(), self.PC_CLOSE_TIMEOUT_S)
                except Exception:  # noqa: BLE001 - best effort, still DELETE
                    pass
                if session_location["url"]:
                    try:
                        from aiohttp import ClientTimeout
                        await self._session.delete(
                            session_location["url"],
                            timeout=ClientTimeout(total=self.WHEP_DELETE_TIMEOUT_S))
                    except Exception:  # noqa: BLE001 - 回收失败不影响录制
                        pass

            # stop() cancels the receive task on purpose. Shield the bounded
            # cleanup from that cancellation so the upstream HTTP session and
            # peer connection are released before the thread signals stopped.
            cleanup_task=asyncio.ensure_future(cleanup())
            cancelled=False
            while not cleanup_task.done():
                try:
                    await asyncio.shield(cleanup_task)
                except asyncio.CancelledError:
                    cancelled=True
                    if not self.stop_event.is_set():
                        cleanup_task.cancel()
                        raise
            if cancelled and not self.stop_event.is_set():
                raise asyncio.CancelledError()

    async def _on_frame(self, camera, frame, pc) -> None:
        # WebRTC synchronization-source timestamps describe packet receipt,
        # not sensor exposure. Keep this clock explicitly separate from telemetry.
        abs_ms = None
        try:
            for receiver in pc.getReceivers():
                sources = receiver.getSynchronizationSources()
                if sources and getattr(sources[0], "timestamp", None) is not None:
                    abs_ms = int(sources[0].timestamp.timestamp() * 1000)
                    break
        except Exception:  # noqa: BLE001 - 取不到就退回本地墙钟（并记 source）
            abs_ms = None
        if abs_ms is None:
            abs_ms = int(time.time() * 1000)
            source = "receive_wallclock"
        else:
            source = "receive_wallclock"
        payload = {
            "camera": camera,
            "stream_epoch": getattr(pc,"_observation_epoch",str(id(pc))),
            "timestamp_unix_ms": abs_ms,
            "timestamp_source": source,
            "clock_id": "platform.receipt",
            "pts": getattr(frame, "pts", None),
            "width": getattr(frame, "width", 0),
            "height": getattr(frame, "height", 0),
            # 像素本体随 payload 走：录制线程要把它压成归档 JPEG。帧对象只在
            # 队列里活到被 take() 取走——队列有上限（见类注记），不会攒住。
            "frame": frame,
        }
        tap = getattr(pc, '_observation_encoded', None)
        if tap is not None:
            unit = tap.take(payload['pts'])
            if unit is not None:
                payload['h264_source'] = unit
        self._publish(camera, payload)

    def _publish(self, camera, payload) -> None:
        """一帧解码结果：进本流队列 + 喂 observer（h264_ring）+ 分发给所有消费者。"""
        with self.condition:
            if self.stop_event.is_set(): return
            if self.frames.maxlen:
                if len(self.frames) >= self.frames.maxlen:
                    self.dropped += 1
                self.frames.append(payload)
            self.received += 1
            # 首帧到齐 = 该路"已就绪"（start() 的就绪等待据此放行）。
            self.ready.add(camera)
            self.condition.notify_all()
        with self._consumer_lock:
            consumers = list(self._consumers.values())
        for consumer in consumers:
            consumer._push(payload)
        if self.frame_observer is not None:
            try:
                self.frame_observer(camera, payload)
            except Exception as exc:  # noqa: BLE001 - 回看池异常不得影响收流
                with self.condition:
                    self.last_error = f"observer: {type(exc).__name__}: {exc}"

    def subscribe(self, name: str, *, maxlen: int = 96) -> "_WhepConsumer":
        """订阅一条常驻流的帧（同 name 幂等）。返回独立有界队列的消费者。"""
        with self._consumer_lock:
            existing = self._consumers.get(name)
            if existing is not None and not existing.closed:
                return existing
            consumer = _WhepConsumer(self, name, maxlen=maxlen)
            self._consumers[name] = consumer
            return consumer

    def _unsubscribe(self, name: str) -> None:
        with self._consumer_lock:
            self._consumers.pop(name, None)

    def take(self, timeout: float):
        with self.condition:
            if not self.frames:
                self.condition.wait(timeout)
            return self.frames.popleft() if self.frames else None

    def stop(self, timeout: float | None = None) -> bool:
        """Cancel the receiver and report whether its thread actually exited.

        Returning ``False`` is meaningful: the caller must not hand the same
        camera to another transport until this owner has released its session.
        """
        self.stop_event.set()
        loop=getattr(self,'_loop',None)
        task=getattr(self,'_main_task',None)
        if loop is not None and task is not None:
            try: loop.call_soon_threadsafe(task.cancel)
            except RuntimeError: pass  # loop completed concurrently
        with self.condition:
            self.frames.clear()
            self.condition.notify_all()
        with self._consumer_lock:
            consumers=list(self._consumers.values())
        for consumer in consumers: consumer.stop()
        thread=self.thread
        if thread is None:
            self.stopped_event.set()
            return True
        if thread is threading.current_thread():
            return not thread.is_alive()
        wait=self.STOP_TIMEOUT_S if timeout is None else max(0.0,float(timeout))
        thread.join(wait)
        return self.stopped_event.is_set() and not thread.is_alive()

    def stats(self) -> dict:
        with self.condition:
            return {"received": self.received, "pending": len(self.frames),
                    "dropped": self.dropped, "errors": self.errors,
                    "reconnects": self.reconnects,
                    "cameras_ready": sorted(self.ready),
                    "local_addresses": list(self.local_addresses),
                    "udp_receive_buffers": {k:list(v) for k,v in self.receive_buffers.items()},
                    "transport": "whep", "last_error": self.last_error,
                    "timescale": "absolute_unix_ms"}
