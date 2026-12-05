"""Discover a service's explicitly versioned action semantics without inference."""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Lock
from time import monotonic

from cerebellum_robot.vla_profile import declared_action_profile
from websockets.exceptions import ConnectionClosed


def read_profile(uri, credential):
    import msgpack
    from websockets.sync.client import connect

    headers = {"Authorization": f"Bearer {credential}"} if credential else None
    with connect(uri, additional_headers=headers, open_timeout=2, close_timeout=1,
                 max_size=65536, compression=None) as websocket:
        return declared_action_profile(msgpack.unpackb(websocket.recv(timeout=2), raw=False))


class ModelContractDiscovery:
    """Expose cached server declarations as effective options, without registry writes."""

    def __init__(self, credential, probe=read_profile):
        self._credential = credential
        self._probe = probe
        self._workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="action-contract")
        self._lock = Lock()
        self._cache = OrderedDict()
        self._pending = {}
        self._closed = False

    def close(self):
        with self._lock:
            self._closed = True
        self._workers.shutdown(wait=False, cancel_futures=True)

    def _profile(self, option):
        uri = option.get("uri")
        if not uri or option.get("transport", "harrix-msgpack") not in {"harrix-msgpack", "wallx-unified"}:
            return None
        if (option.get("profile") or {}).get("pose_reference") not in (None, "native"):
            return None
        credential = self._credential(option)
        key = (uri, sha256(credential.encode()).digest())
        with self._lock:
            if self._closed:
                return None
            future = self._pending.get(key)
            if future is not None and future.done():
                del self._pending[key]
                retry_after = 10
                try:
                    profile = future.result()
                    if profile:
                        retry_after = 60
                except (OSError, ConnectionClosed):
                    # A failed handshake does not establish that the service
                    # withdrew its declaration. Inference still checks the
                    # declaration on its own connection before publishing.
                    _, profile = self._cache.get(key, (0, None))
                except Exception:
                    profile = None
                self._cache[key] = (monotonic() + retry_after, profile)
                self._cache.move_to_end(key)
                if len(self._cache) > 64:
                    self._cache.popitem(last=False)
            deadline, profile = self._cache.get(key, (0, None))
            if monotonic() >= deadline and key not in self._pending and len(self._pending) < 4:
                self._pending[key] = self._workers.submit(self._probe, uri, credential)
            return profile

    def enrich(self, registry):
        options = []
        for option in registry["options"]:
            profile = self._profile(option)
            if profile:
                option = {**option, "declared_action_profile": profile}
                if not profile.get("observation_references"):
                    option["profile"] = {**(option.get("profile") or {}), **profile}
            options.append(option)
        return {**registry, "options": options, "by_id": {option["id"]: option for option in options}}
