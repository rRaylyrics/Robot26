"""Device reservations shared by temporary platform motion executors."""
import uuid

from .gateway import ControlError


class ControlReservation:
    def __init__(self, gateway, reservation=None, *, owner=None,
                 command_service=None, expected_sources=None):
        self.gateway = gateway
        self.owner = owner or 'platform-' + uuid.uuid4().hex
        self.addresses = set()
        self.reservation = reservation
        self.borrowed = set()
        self.command_service = command_service
        self.expected_sources = expected_sources or {}
        self.sources_pinned = False

    def acquire(self, addresses):
        if self.command_service is not None and self.expected_sources:
            pins = {address: self.expected_sources[address] for address in addresses}
            self.command_service.pin_owner_sources(self.owner, pins)
            self.sources_pinned = True
        for address in sorted(addresses):
            current = self.gateway.snapshot(address)
            if address in self.borrowed:
                if (current['reservation'] != self.reservation
                        or current['holder'] != self.owner or current['reservation_revoked']):
                    raise ControlError('owner_mismatch')
            elif self.reservation and current['reservation'] == self.reservation:
                self.gateway.handoff(address, self.reservation, self.reservation, self.owner)
                self.borrowed.add(address)
            else:
                self.gateway.reserve(address, self.owner)
            self.addresses.add(address)

    def close(self, *, recover_stream_stop=False, completed_requests=None):
        failures = self.gateway.revoke_owner(self.owner)
        for address in list(self.borrowed):
            try:
                current = self.gateway.snapshot(address)
                # Task cleanup may already have stopped us and released the
                # reservation. Never stop a subsequent task's device here.
                if current['reservation'] == self.reservation and current['holder'] == self.owner:
                    try:
                        recovery = {"recover_stream_stop": True} if recover_stream_stop else {}
                        request_id = (completed_requests or {}).get(address)
                        if request_id:
                            recovery["completed_request_id"] = request_id
                        self.gateway.handoff(address, self.reservation, self.owner,
                            None if current['reservation_revoked'] else self.reservation, **recovery)
                    except ControlError as exc:
                        if exc.code != 'owner_revoked': raise
                        # Revocation raced the return. Release after stop,
                        # rather than restoring an invalid model identity.
                        self.gateway.handoff(address, self.reservation, self.owner, None)
                self.borrowed.remove(address)
            except Exception as exc:
                failures[address] = str(exc)
        if failures:
            raise RuntimeError('control release unconfirmed: ' + repr(failures))
        self.addresses.clear()
        if self.sources_pinned:
            self.command_service.clear_owner_sources(self.owner)
            self.sources_pinned = False
