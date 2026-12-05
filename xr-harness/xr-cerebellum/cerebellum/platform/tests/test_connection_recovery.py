"""Connection recovery must never hold motion/input admission locks.

The upstream fix intentionally has no test: these deterministic fakes pin the
three properties the release depends on -- a blocked probe leaves both locks
free, a stale candidate cannot overwrite a changed selection, and shutdown
reclaims the recovery thread.
"""
from __future__ import annotations

import threading
import time

import pytest

from connection_recovery import ConnectionRecovery
from domains import system0 as system0_domain
import trajectory_replay


def _profile(key="dev", address="new"):
    return {"id": key, "kind": "vla", "label": key,
            "address": address, "summary": ""}


class _Registry:
    def __init__(self, connections):
        self.connections = connections
        self.errors = {key: "offline" for key in connections}


class _Host:
    def __init__(self, connections):
        self._SYSTEM0_INPUT_LOCK = threading.Lock()
        self._run_lock = threading.Lock()
        self.SYSTEM0_LOCK = threading.Lock()
        self._active = {}
        self._teleop_state = {}
        self._home_operation = None
        self._system0 = {"system0": "dev"}
        self.SYSTEM0_BY_ID = {}
        self.SYSTEM0_REGISTRY = _Registry(connections)
        self._system0_inputs = None
        self.installed = []
        self.invalidated = 0
        self.refreshed = 0

    def _install_adapter_profile(self, profile):
        self.installed.append(profile)
        self.SYSTEM0_BY_ID[profile["id"]] = profile

    def _invalidate_system0_observations(self):
        self.invalidated += 1

    def _request_control_refresh(self):
        self.refreshed += 1


@pytest.fixture
def host(monkeypatch):
    current = {"id": "dev", "motion_addr": "127.0.0.1:1"}
    fake = _Host({"dev": current})
    monkeypatch.setattr(system0_domain, "_srv", lambda: fake)
    monkeypatch.setattr(trajectory_replay, "is_busy", lambda: False)
    return fake, current


def test_blocked_probe_leaves_run_and_input_locks_free(host):
    fake, current = host
    started = threading.Event()
    release = threading.Event()
    published = []

    def probe(connection):
        started.set()
        assert release.wait(5)
        return _profile()

    recovery = ConnectionRecovery(
        lambda: {"dev": current}, probe,
        lambda connection, profile, error: published.append(
            (connection, profile, error)) or True,
    )
    try:
        recovery.start()
        assert started.wait(3), "probe never started"
        assert fake._run_lock.acquire(blocking=False)
        fake._run_lock.release()
        assert fake._SYSTEM0_INPUT_LOCK.acquire(blocking=False)
        fake._SYSTEM0_INPUT_LOCK.release()
    finally:
        release.set()
        deadline = time.monotonic() + 3
        while not published and time.monotonic() < deadline:
            time.sleep(0.02)
        recovery.close()

    assert published, "recovered candidate was not published"
    assert recovery.thread is not None and not recovery.thread.is_alive()


def test_stale_candidate_does_not_replace_a_changed_selection(host):
    fake, current = host
    stale = {"id": "dev", "motion_addr": "127.0.0.1:old"}

    # A different connection object for the same id means the config changed.
    assert system0_domain._publish_recovery(stale, _profile(), "") is True
    assert fake.installed == []
    assert fake.SYSTEM0_BY_ID == {}

    # The operator already refreshed this id: a late candidate is stale too.
    fake.SYSTEM0_REGISTRY.errors.pop("dev")
    assert system0_domain._publish_recovery(current, _profile(), "") is True
    assert fake.installed == []
    assert fake.SYSTEM0_BY_ID == {}
    assert fake.SYSTEM0_REGISTRY.errors == {}


def test_publish_respects_motion_and_input_locks(host):
    fake, current = host

    with fake._run_lock:
        assert system0_domain._publish_recovery(current, _profile(), "") is False
        # The input lock is released before returning False to the recovery loop.
        assert fake._SYSTEM0_INPUT_LOCK.acquire(blocking=False)
        fake._SYSTEM0_INPUT_LOCK.release()
        assert fake.installed == []

    with fake._SYSTEM0_INPUT_LOCK:
        assert system0_domain._publish_recovery(current, _profile(), "") is False
    assert fake.installed == []
    assert fake.SYSTEM0_REGISTRY.errors == {"dev": "offline"}


def test_successful_recovery_publishes_once_and_refreshes_control(host):
    fake, current = host
    profile = _profile()

    assert system0_domain._publish_recovery(current, profile, "") is True
    assert fake.installed == [profile]
    assert fake.SYSTEM0_BY_ID == {"dev": profile}
    assert "dev" not in fake.SYSTEM0_REGISTRY.errors
    assert fake.invalidated == 1
    assert fake.refreshed == 1


def test_close_stops_the_controller_while_a_probe_is_blocked():
    started = threading.Event()
    release = threading.Event()

    def probe(connection):
        started.set()
        assert release.wait(5)
        return _profile()

    recovery = ConnectionRecovery(
        lambda: {"dev": {"id": "dev"}}, probe, lambda *args: True)
    try:
        recovery.start()
        assert started.wait(3)
        began = time.monotonic()
        recovery.close()
        assert time.monotonic() - began < 3, "close waited on the blocked probe"
        assert recovery.stopped.is_set()
        assert recovery.thread is not None and not recovery.thread.is_alive()
    finally:
        release.set()


def test_close_is_bounded_with_an_idle_worker():
    recovery = ConnectionRecovery(
        lambda: {}, lambda connection: None, lambda *args: True)
    recovery.start()
    deadline = time.monotonic() + 2
    while recovery.thread is not None and recovery.thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)
    recovery.close()
    assert recovery.thread is not None and not recovery.thread.is_alive()


def test_periodic_probe_waits_between_successes():
    connection = {"id": "dev"}
    now = [0.0]
    published = []
    recovery = ConnectionRecovery(
        lambda: {"dev": connection}, lambda _: _profile(),
        lambda *result: published.append(result) or True,
        clock=lambda: now[0], refresh_s=30.0,
    )
    try:
        recovery.tick()
        recovery.attempts["dev"].future.result(timeout=3)
        recovery.tick()
        now[0] = 29
        recovery.tick()
        assert recovery.attempts["dev"].future is None
        now[0] = 30
        recovery.tick()
        recovery.attempts["dev"].future.result(timeout=3)
        recovery.tick()
        assert len(published) == 2
    finally:
        recovery.close()


def test_periodic_publication_updates_same_device_without_overwriting_explicit_refresh(host):
    fake, current = host
    fake.SYSTEM0_REGISTRY.errors.clear()
    previous = {**_profile(), "declaration_revision": "old", "descriptor": {"runtime_id": "rap"}}
    updated = {**previous, "declaration_revision": "new"}
    fake.SYSTEM0_BY_ID["dev"] = previous
    with fake._run_lock:
        assert system0_domain._publish_declaration(current, (previous, updated), "") is False
    assert system0_domain._publish_declaration(current, (previous, updated), "") is True
    assert fake.SYSTEM0_BY_ID["dev"] is updated
    replacement = {**updated, "descriptor": {"runtime_id": "other"}, "declaration_revision": "different"}
    assert system0_domain._publish_declaration(current, (updated, replacement), "") is True
    assert system0_domain._publish_declaration(current, (previous, previous), "") is True
    assert fake.installed == [updated]
