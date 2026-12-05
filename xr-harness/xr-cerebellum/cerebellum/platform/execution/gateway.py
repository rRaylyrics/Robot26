"""One motion owner per registered runtime, independent of observation lifetimes.

The caller supplies an authenticated owner identity. No lock is held across
network I/O. Stop has its own path and only clears a barrier after the previous
stream exits and the runtime confirms that control is idle.
"""
from __future__ import annotations

from cpu_accounting import cpu_scope, cpu_stream

from collections import OrderedDict
from dataclasses import dataclass, field
import itertools
import logging
import threading
import time

import grpc
from cerebellum_robot.rap_protocol import rap_pb2 as pb, rap_pb2_grpc as rpc

_log = logging.getLogger("xr.gateway")


def _log_rtc_start(*, request_id, stream_id, idle_ms, open_ms, first_event_ms,
                   first_event_type, total_ms):
    """One bounded line per cold RTC ExecuteAction stream.

    Attribution only: this must never raise into the motion path.  The stage
    values are monotonic milliseconds, so a slow device activation is visible
    instead of being folded into the caller's ACK timeout.
    """
    try:
        def _ms(value):
            return "n/a" if value is None else f"{value:.3f}"
        _log.info(
            "rtc_gateway_start request_id=%s stream_id=%s idle_ms=%s "
            "open_ms=%s first_event_ms=%s first_event_type=%s total_ms=%.3f",
            request_id, stream_id, _ms(idle_ms), _ms(open_ms),
            _ms(first_event_ms), first_event_type, float(total_ms or 0.0))
    except Exception:  # noqa: BLE001 - diagnostics must not gate motion
        pass


class ControlError(RuntimeError):
    def __init__(self, code, detail=''):
        self.code=code
        super().__init__(detail or code)


@dataclass
class Lease:
    owner: str
    request_id: str
    action_id: str = ''
    kind: str = 'motion'
    call: object = None
    cancelled: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)
    # Late safety evidence must not be erased by an earlier idle result.
    failure: str = ''
    # Reservation generation and per-device lease serial captured at admission;
    # together they key the bounded terminal-release proof.
    generation: int = 0
    serial: int = 0


class Connection:
    def __init__(self,address):
        self.channel=grpc.insecure_channel(address)
        from cerebellum_robot.rap_connection import Connection as RapConnection
        backend=RapConnection(self.channel, metrics_peer=address)
        self.motion,self.state,self.env=backend.motion,backend.state,backend.env

    def recording_quality_source(self,address,target):
        """Pin the independently scheduled render lease, never an actuator."""
        self.state.Describe(pb.DescribeRequest(),timeout=5)
        description=self.state.RawDescription()
        if description is None:
            raise ControlError('invalid_render_lease')
        cap=next((c for c in description.capabilities
                  if (c.instance_id,c.capability)==(target.instance_id,target.capability)),None)
        profile='rap://x2real/official/simulation/'+target.capability+'/v1'
        if (cap is None or cap.contract.uri!=profile or cap.definition.profile!=profile
                or set(cap.resources)!={'x2real:render'} or not cap.binding_digest):
            raise ControlError('invalid_render_lease')
        return {'pin':{'runtime_id':description.runtime_id,'rap_addr':address},
                'bindings':[{'instance_id':cap.instance_id,'capability':cap.capability,
                             'binding_digest':cap.binding_digest}]}

    def idle(self,timeout):
        call=self.state.GetStatus(pb.StatusRequest(),timeout=timeout)
        try:
            response=next(call)
            if response.WhichOneof('result')!='runtime':
                raise ControlError('invalid_status')
            if response.runtime.busy or response.runtime.control_error:
                raise ControlError('stop_unconfirmed',response.runtime.control_error or 'runtime remains busy')
        finally: call.cancel()

    def close(self): self.channel.close()


@dataclass(frozen=True)
class TerminalProof:
    generation: int
    owner: str
    serial: int
    request_id: str
    action_id: str
    clean_exit: bool


@dataclass
class Device:
    connection: object
    active: Lease | None = None
    recording: Lease | None = None
    recording_error: str = ""
    stopping: bool = False
    blocked: str = ''
    stream_stop_unconfirmed: bool = False
    reservation: str | None = None
    holder: str | None = None
    transferring: bool = False
    reservation_revoked: bool = False
    history: OrderedDict = field(default_factory=OrderedDict)
    action_history: OrderedDict = field(default_factory=OrderedDict)
    # Bounded release evidence for the current reservation generation only.
    reservation_generation: int = 0
    lease_serial: int = 0
    release_proof: TerminalProof | None = None


class Gateway:
    def __init__(self,allowed,*,connect=Connection,on_reset_begin=None,on_reset_end=None):
        self.allowed=allowed
        self.connect=connect
        self.on_reset_begin=on_reset_begin or (lambda address:None)
        self.on_reset_end=on_reset_end or (lambda address,confirmed:None)
        self.lock=threading.RLock()
        self.devices={}
        self.closed=False
        # Read-only recording observers.  They see the exact ActionInput
        # packets this gateway publishes and the exact ActionEvent stream the
        # runtime returns; they never own, delay, or retry motion.  A broken
        # observer is logged once and detached so recording can never gate the
        # robot loop.
        self._action_observers=[]

    def _device(self,address):
        if address not in set(self.allowed()): raise ControlError('unregistered_device')
        with self.lock:
            if self.closed: raise ControlError('closed')
            if address not in self.devices:
                self.devices[address]=Device(self.connect(address))
            return self.devices[address]

    def add_action_observer(self, observer):
        """Register a non-blocking recorder observer (returned for removal)."""
        if observer not in self._action_observers:
            self._action_observers.append(observer)
        return observer

    def remove_action_observer(self, observer):
        try: self._action_observers.remove(observer)
        except ValueError: pass

    def _notify_action_observers(self,address,direction,message):
        # Snapshot the list under no lock: observers only append/remove at
        # recording start/stop, and an exception must never enter the motion
        # path.  No deep copy: the observer extracts its fields immediately.
        for observer in tuple(self._action_observers):
            try:
                observer(address,direction,message)
            except Exception as exc:  # noqa: BLE001 - recording is additive
                _log.warning("action observer failed direction=%s: %s: %s",
                             direction,type(exc).__name__,exc)
                self.remove_action_observer(observer)

    def snapshot(self,address):
        device=self._device(address)
        with self.lock:
            lease=device.active
            return {'owner':lease.owner if lease else None,
                    'request_id':lease.request_id if lease else None,
                    'stopping':device.stopping,'blocked':device.blocked,
                    'reservation':device.reservation,'holder':device.holder,'transferring':device.transferring,
                    'reservation_revoked':device.reservation_revoked}

    def reserve(self,address,owner):
        """Hold a device through inference gaps; does not issue robot commands.

        Returns a fresh generation token for every admission attempt, including
        a same-owner refresh.  A delayed release holding an older token must not
        be able to touch the replacement reservation or lease.
        """
        if not owner: raise ControlError('owner_required')
        device=self._device(address)
        with self.lock:
            if device.blocked: raise ControlError('stop_unconfirmed',device.blocked)
            if device.stopping or device.transferring: raise ControlError('control_busy')
            if device.reservation is not None:
                if device.reservation==owner and not device.reservation_revoked:
                    device.reservation_generation+=1
                    device.release_proof=None
                    return device.reservation_generation
                raise ControlError('control_reserved')
            if device.active is not None and device.active.owner!=owner:
                raise ControlError('control_busy')
            device.reservation=device.holder=owner
            device.reservation_revoked=False
            device.reservation_generation+=1
            device.release_proof=None
            return device.reservation_generation

    def reserve_many(self,addresses,owner,*,with_tokens=False):
        # reserve() performs no robot I/O. Hold the admission lock across the
        # group so partial acquisition can be rolled back before any dispatch.
        acquired=[]
        tokens={}
        with self.lock:
            try:
                for address in sorted(set(addresses)):
                    device=self._device(address)
                    previous=device.reservation
                    token=self.reserve(address,owner)
                    tokens[address]=token
                    if previous is None: acquired.append(device)
            except BaseException:
                for device in acquired:
                    device.reservation=device.holder=None
                    device.reservation_revoked=False
                    device.reservation_generation+=1
                    device.release_proof=None
                raise
        return tokens if with_tokens else None

    def handoff(self,address,reservation,expected_owner,next_owner,*,timeout=3,
                recover_stream_stop=False, completed_request_id=None):
        """Compare-and-transfer only after old actions exit and RAP confirms idle.

        Passing None releases the task reservation. The root reservation remains
        stable across model/manual holders, so stale handoffs cannot steal it.
        """
        if next_owner is not None and not next_owner: raise ControlError('owner_required')
        with self.lock:
            device=self.devices.get(address)
            if device is None or device.reservation!=reservation or device.holder!=expected_owner:
                raise ControlError('owner_mismatch')
            if device.stopping or device.transferring:
                raise ControlError('stop_in_progress', 'stop or ownership handoff already in progress')
            # Teleop's explicit exit can repair a lost terminal only while
            # it still holds the same task's reservation. The Stop below must
            # establish fresh quiescence and drain any remaining command RPC.
            recovering = (recover_stream_stop and next_owner == reservation
                          and expected_owner != reservation)
            if next_owner is not None and device.stream_stop_unconfirmed and not recovering:
                raise ControlError('stop_unconfirmed', device.blocked)
            if recovering and completed_request_id:
                proof = self._terminal_proof_locked(
                    device, expected_owner, device.reservation_generation)
                if (proof is not None and proof.clean_exit and proof.action_id
                        and proof.request_id == completed_request_id):
                    # This exact teleop action already confirmed terminal and
                    # idle. Consume its proof with the holder change, under
                    # the same lock that admits and fences new actions.
                    device.holder = next_owner
                    device.release_proof = None
                    return
            device.transferring=True
            device.release_proof=None
        try:
            # Final release and explicit teleop exit are scoped to the holder
            # above. Fresh Stop and idle proofs may clear a prior stream error.
            self._stop(device,pb.ControlRequest(stop=pb.StopRequest(reason='platform ownership handoff')),timeout,
                       clear_blocked=next_owner is None or recovering)
            with self.lock:
                if next_owner is not None:
                    if device.reservation_revoked:
                        raise ControlError('owner_revoked')
                    if device.stream_stop_unconfirmed:
                        raise ControlError('stop_unconfirmed', device.blocked)
                    device.blocked=''
                device.holder=next_owner
                if next_owner is None:
                    device.reservation=None
                    device.reservation_revoked=False
        finally:
            with self.lock: device.transferring=False

    @staticmethod
    def _check_holder(device,owner):
        if device.transferring: raise ControlError('control_busy')
        if device.reservation_revoked: raise ControlError('owner_revoked')
        if device.reservation is not None and device.holder!=owner:
            raise ControlError('control_reserved')

    @cpu_stream("control")
    def execute(self,address,owner,requests,*,register_cancel=None,authorize=None,expected_source=None,privileged=False):
        if not isinstance(owner,str) or not owner: raise ControlError('owner_required')
        requests=iter(requests)
        try: first=next(requests)
        except StopIteration: raise ControlError('empty_action') from None
        if not first.request_id: raise ControlError('request_id_required')
        device=self._device(address)
        if (privileged and len(first.targets)==1 and first.targets[0].capability in
                ('acquire_recording_quality','release_recording_quality')):
            # Only the resident platform controller can negotiate this narrow
            # IO lease. Native binding/resource validation remains mandatory.
            # Do not reserve motion, query actuator idle, or stop an unrelated
            # task when the independent render RPC finishes or disconnects.
            if first.HasField('chunk') or next(requests,None) is not None:
                raise ControlError('invalid_render_lease')
            if authorize is not None: authorize()
            source=device.connection.recording_quality_source(address,first.targets[0])
            call=device.connection.motion.ExecuteAction(iter((first,)),timeout=30,
                                                        expected_source=source)
            try:
                if register_cancel is not None and register_cancel(call.cancel) is False:
                    call.cancel()
                terminal=False
                for event in call:
                    if event.action.request_id!=first.request_id:
                        raise ControlError('unexpected_action')
                    terminal=event.action.status in ('succeeded','failed','cancelled')
                    yield event
                if not terminal: raise ControlError('missing_terminal_state')
            finally:
                call.cancel()
            return
        lease=Lease(owner,first.request_id)
        with self.lock:
            if authorize is not None: authorize()
            self._check_holder(device,owner)
            if device.blocked: raise ControlError('stop_unconfirmed',device.blocked)
            if device.stopping or device.active is not None: raise ControlError('control_busy')
            previous=device.history.get(first.request_id)
            if previous is not None and previous!=owner: raise ControlError('owner_mismatch')
            device.lease_serial+=1
            lease.generation=device.reservation_generation
            lease.serial=device.lease_serial
            device.release_proof=None
            device.active=lease
            device.history[first.request_id]=owner
            while len(device.history)>256: device.history.popitem(last=False)
        def cancel():
            lease.cancelled.set()
            if lease.call is not None:
                lease.call.cancel()
        terminal=False
        entered=False
        idle_confirmed=False
        # Attribution is scoped to one cold RTC stream (sequence 1 carries the
        # chunk). Serial actions are not logged, so this stays bounded.
        try:
            rtc_start=bool(first.HasField('chunk')) and int(first.sequence)==1
            stream_id=str(first.chunk.stream_id) if rtc_start else ''
        except Exception:  # noqa: BLE001 - timing must not gate admission
            rtc_start=False;stream_id=''
        execute_started=time.monotonic()
        open_started=first_event_at=idle_ms=open_ms=first_event_ms=None
        first_event_type=''
        start_logged=False
        try:
            if register_cancel is not None and register_cancel(cancel) is False: cancel()
            # Also gates a freshly restarted platform against a still-moving
            # runtime. A network error never becomes permission to execute.
            idle_started=time.monotonic()
            device.connection.idle(3)
            idle_ms=(time.monotonic()-idle_started)*1000.0
            idle_confirmed=True
            def inputs():
                for packet in itertools.chain((first,),requests):
                    if lease.cancelled.is_set(): return
                    if packet.request_id!=lease.request_id:
                        raise ControlError('request_id_changed')
                    self._notify_action_observers(address,'publish',packet)
                    yield packet
            open_started=time.monotonic()
            with self.lock:
                if lease.cancelled.is_set(): raise ControlError('execution_cancelled')
                source_args = ({'expected_source':expected_source}
                               if expected_source is not None else {})
                lease.call=device.connection.motion.ExecuteAction(inputs(),**source_args)
                entered=True
            open_ms=(time.monotonic()-open_started)*1000.0
            for event in lease.call:
                if first_event_ms is None:
                    first_event_at=time.monotonic()
                    first_event_ms=(first_event_at-open_started)*1000.0
                    first_event_type=str(event.type or '')
                if event.action.request_id!=lease.request_id:
                    raise ControlError('unexpected_action')
                lease.action_id=event.action.action_id
                if lease.action_id:
                    with self.lock:
                        device.action_history[lease.action_id]=owner
                        while len(device.action_history)>256: device.action_history.popitem(last=False)
                self._notify_action_observers(address,'event',event)
                if event.action.status in ('succeeded','failed','cancelled'):
                    # Confirm idle before this terminal reaches the SDK, and
                    # release the owner before yielding it: the caller may
                    # start the next RTC session as soon as it observes the
                    # terminal event. A terminal plus idle is already a safe
                    # release; the stream generator only has to unwind.
                    try:
                        device.connection.idle(3)
                    except BaseException as exc:
                        # A stop may already have completed its own idle check
                        # while this terminal was in flight. Keep this later
                        # failure so the stop cannot clear the barrier.
                        with self.lock: lease.failure=f'runtime idle was not confirmed: {exc}'
                        raise
                    terminal=True
                    with self.lock:
                        if device.active is lease:
                            device.active=None
                            # Only a still-current, unrevoked reservation with
                            # terminal+idle evidence earns bookkeeping release.
                            if (device.reservation is not None and device.holder == lease.owner
                                    and not device.reservation_revoked
                                    and not device.blocked and not device.stopping
                                    and not device.transferring
                                    and device.reservation_generation==lease.generation):
                                device.release_proof = TerminalProof(
                                    lease.generation, lease.owner, lease.serial,
                                    lease.request_id, lease.action_id,
                                    clean_exit=(event.action.status in ("succeeded", "cancelled")
                                                and not event.action.error),
                                )
                        lease.finished.set()
                yield event
            if not terminal: raise ControlError('missing_terminal_state')
        except Exception as exc:
            from cerebellum_robot.rap_connection import SourceChanged
            if isinstance(exc,SourceChanged) and idle_confirmed and not entered:
                # Local rejection before Write plus a real idle observation.
                # This is not a fabricated physical stop/terminal event.
                terminal=True
            raise
        finally:
            if lease.call is not None: lease.call.cancel()
            if entered and not terminal and lease.cancelled.is_set():
                # Only an explicit stop/cancel may ask the runtime for a late
                # terminal proof.  A stream that ended by itself without a
                # terminal is ambiguous: querying Control(cancel) could fabricate
                # a "cancelled" proof and erase the stop_unconfirmed barrier.
                try:
                    response=device.connection.motion.Control(pb.ControlRequest(
                        cancel=pb.ActionQuery(request_id=lease.request_id)),timeout=3)
                    if response.WhichOneof('result')=='action' and response.action.status in ('succeeded','failed','cancelled'):
                        try:
                            device.connection.idle(3)
                        except BaseException as exc:
                            with self.lock: lease.failure=f'runtime idle was not confirmed: {exc}'
                            raise
                        with self.lock: lease.failure=''  # late cleanup restored both proofs
                        terminal=True
                except Exception:
                    pass  # retain the barrier when cleanup cannot be confirmed
            if not entered and idle_confirmed and lease.cancelled.is_set(): terminal=True
            # If no packet was sent, a preflight failure still requires explicit
            # confirmation before a subsequent owner can take over.
            with self.lock:
                if not terminal:
                    device.blocked='stream ended without confirmed stop' if entered else 'runtime idle was not confirmed'
                    device.stream_stop_unconfirmed |= entered
                    lease.failure=lease.failure or device.blocked
                    device.release_proof=None
                if device.active is lease: device.active=None
                lease.finished.set()
            if rtc_start and not start_logged:
                # Emitted only after the terminal event/cleanup so file logging
                # can never delay the first ACK or the terminal proof. The
                # timestamps were captured on the stream path above.
                _log_rtc_start(
                    request_id=lease.request_id, stream_id=stream_id,
                    idle_ms=idle_ms, open_ms=open_ms,
                    first_event_ms=first_event_ms,
                    first_event_type=first_event_type or 'none',
                    total_ms=(
                        (first_event_at if first_event_at is not None
                         else time.monotonic()) - execute_started) * 1000.0)
                start_logged=True

    @staticmethod
    def _query_matches(lease,query):
        kind=query.WhichOneof('identifier')
        return ((kind=='request_id' and query.request_id==lease.request_id) or
                (kind=='action_id' and bool(lease.action_id) and query.action_id==lease.action_id))

    def prepare_stop(self,address,reason,*,reservation=None,require_reservation=False,
                     timeout=10):
        """Capture a local stop scope before dispatching stop work.

        An old task's delayed cleanup must not stop a newly admitted task.
        Validation shares the admission lock with _stop's stopping barrier.
        Root reservations survive chunk changes and delegated control; an
        unreserved stop is tied to the exact lease seen at request time.
        ``timeout`` bounds the optional explicit wait path; the default keeps
        the existing background-stop behaviour.
        """
        device=self._device(address)
        with self.lock:
            root=device.reservation
            lease=device.active
            valid=not require_reservation or (reservation is not None and root==reservation)

        def authorize():
            if (not valid or self.closed or self.devices.get(address) is not device
                    or device.reservation!=root
                    or (root is None and device.active is not lease)):
                raise ControlError('stop_scope_expired')

        def dispatch():
            started=time.monotonic()
            timings={}
            try:
                budget=max(.01,min(float(timeout or 10),60.0))
                self.control(address,'platform',pb.ControlRequest(stop=pb.StopRequest(reason=reason)),
                             timeout=budget,privileged=True,authorize=authorize,
                             stop_timings=timings)
            except ControlError as exc:
                if exc.code!='stop_scope_expired': raise
                return {'ok':False,'skipped':True,'error':'stop_scope_expired',
                        'elapsed_ms':(time.monotonic()-started)*1000}
            return {'ok':True,'elapsed_ms':(time.monotonic()-started)*1000,
                    'phases_ms':timings}
        return dispatch

    @cpu_scope("control")
    def control(self,address,owner,request,*,timeout=10,privileged=False,authorize=None,stop_timings=None):
        command=request.WhichOneof('command')
        if command not in ('stop','cancel','pause','resume'): raise ControlError('invalid_control')
        with self.lock:
            device=self.devices.get(address) if command in ('stop','cancel') else None
        device=device or self._device(address)
        if command=='stop':
            response=self._stop(device,request,timeout,authorize=authorize,timings=stop_timings,
                                release_retired_root=privileged)
            self.on_reset_end(address,True)
            return response
        query=getattr(request,command)
        with self.lock:
            if authorize is not None: authorize()
            lease=device.active
            if (device.stopping or device.transferring) and command in ('pause','resume'): raise ControlError('control_busy')
            if device.reservation_revoked and command in ('pause','resume'): raise ControlError('owner_revoked')
            if privileged:
                pass  # the platform controller already applies REST/MCP permissions
            elif lease is not None and self._query_matches(lease,query):
                if lease.owner!=owner: raise ControlError('owner_mismatch')
            elif query.WhichOneof('identifier')=='request_id' and device.history.get(query.request_id)==owner:
                pass  # an idempotent scoped cancellation of a completed action
            elif query.WhichOneof('identifier')=='action_id' and device.action_history.get(query.action_id)==owner:
                pass
            else: raise ControlError('unknown_owned_action')
        response=device.connection.motion.Control(request,timeout=timeout)
        if response.WhichOneof('result')!='action': raise ControlError('invalid_control_result')
        return response

    def _stop(self,device,request,timeout,authorize=None,timings=None,clear_blocked=True,
              release_retired_root=False):
        deadline=time.monotonic()+timeout
        with self.lock:
            if authorize is not None: authorize()
            if device.stopping: raise ControlError('stop_in_progress')
            device.release_proof=None
            lease=device.active
            if lease is not None and lease.kind=='reset': raise ControlError('reset_in_progress')
            root=device.reservation
            generation=device.reservation_generation
            device.stopping=True
            if lease is not None:
                lease.cancelled.set()
                # Stop admission immediately, but keep feedback alive until the
                # runtime publishes its terminal proof. Cancelling this socket
                # first erased that proof and made every fast stop look failed.
        confirmed=False
        try:
            phase_started=time.monotonic()
            response=device.connection.motion.Control(request,timeout=max(.01,deadline-time.monotonic()))
            if timings is not None:
                timings['runtime_stop_rpc']=(time.monotonic()-phase_started)*1000
            if response.WhichOneof('result')!='stopped': raise ControlError('invalid_stop_result')
            # Runtime.stop returns only after the backend is quiescent, but the
            # queued terminal ActionEvent can still be in flight. Check idle
            # now so it overlaps terminal delivery instead of running after it.
            # The existing feedback thread keeps running; no thread is spawned,
            # joined, or cancelled here.
            proof_started=time.monotonic()
            phase_started=proof_started
            device.connection.idle(max(.01,deadline-time.monotonic()))
            if timings is not None:
                timings['runtime_idle_check']=(time.monotonic()-phase_started)*1000
            # Idle alone is not release proof: the old stream must also finish
            # and leave its final disposition before admission can reopen.
            phase_started=time.monotonic()
            stream_finished=(lease is None or lease.finished.wait(
                max(0,deadline-time.monotonic())))
            phase_ended=time.monotonic()
            if timings is not None:
                timings['terminal_stream_wait']=(phase_ended-phase_started)*1000
                timings['terminal_proof_total']=(phase_ended-proof_started)*1000
            if not stream_finished:
                raise ControlError('stop_unconfirmed','previous command stream has not exited')
            # The feedback thread may have recorded a failure after our idle
            # check (for example its own post-terminal idle failed). Keep that
            # evidence instead of clearing blocked on the earlier proof.
            if lease is not None and lease.failure:
                raise ControlError('stop_unconfirmed',lease.failure)
            confirmed=True
            return response
        except BaseException as exc:
            with self.lock:
                device.blocked=(lease.failure if lease is not None and lease.failure else str(exc))
            raise
        finally:
            with self.lock:
                if confirmed and clear_blocked:
                    device.blocked=''
                    device.stream_stop_unconfirmed=False
                    # Run cleanup can revoke the root during this scoped Stop.
                    # Consume the proof before releasing the stopping barrier.
                    if (release_retired_root and root is not None
                            and device.reservation==device.holder==root
                            and device.reservation_generation==generation
                            and device.reservation_revoked and not device.transferring
                            and device.active is None and device.recording is None):
                        device.reservation=device.holder=None
                        device.reservation_revoked=False
                device.stopping=False

    @cpu_scope("control")
    def env_write(self,address,owner,method,request,*,timeout=300,privileged=False,register_cancel=None,authorize=None,expected_source=None):
        if not owner: raise ControlError('owner_required')
        if method not in ('Reset','SetRecording'): raise ControlError('invalid_env_write')
        reset=method=='Reset'
        if reset and not request.request_id: raise ControlError('request_id_required')
        if not reset and not request.HasField('enabled'): raise ControlError('recording_enabled_required')
        device=self._device(address)
        if reset and expected_source is not None:
            from data_sources.registered_targets import _public_rap_addr
            pin=expected_source.get('pin') or {}
            if _public_rap_addr(pin.get('rap_addr'))!=_public_rap_addr(address):
                raise ControlError('source_changed','admitted RAP endpoint changed')
        lease=Lease(owner,request.request_id if reset else 'recording',kind='reset' if reset else 'recording')
        with self.lock:
            if authorize is not None: authorize()
            # Platform recording control is independent of motion ownership;
            # reset and worker writes still require the reserved holder.
            if reset or not privileged: self._check_holder(device,owner)
            if device.stopping or device.recording is not None: raise ControlError('control_busy')
            if reset:
                if device.blocked: raise ControlError('stop_unconfirmed',device.blocked)
                if device.active is not None: raise ControlError('control_busy')
                device.active=lease
            else:
                if device.active is not None:
                    if device.active.kind=='reset': raise ControlError('reset_in_progress')
                    if not privileged and device.active.owner!=owner: raise ControlError('owner_mismatch')
                device.recording=lease
        def cancel():
            lease.cancelled.set()
            # RAP reset is not cancellable by Motion.Control. Keep observing its
            # result even if the caller disconnects, instead of releasing control.
            if not reset and lease.call is not None: lease.call.cancel()
        confirmed=False;prepared=False;source_rejected=False
        deadline=time.monotonic()+timeout
        try:
            if register_cancel is not None and register_cancel(cancel) is False: cancel()
            if reset:
                device.connection.idle(min(3,max(.01,deadline-time.monotonic())))
                prepared=True
                self.on_reset_begin(address)
            with self.lock:
                if lease.cancelled.is_set(): raise ControlError('execution_cancelled')
                source_args = ({'expected_source':expected_source}
                               if expected_source is not None else {})
                lease.call=getattr(device.connection.env,method).future(request,
                    timeout=max(.01,deadline-time.monotonic()),**source_args)
            response=lease.call.result()
            if reset:
                if not response.episode_id: raise ControlError('invalid_reset_result')
                device.connection.idle(min(3,max(.01,deadline-time.monotonic())))
            confirmed=True
            return response
        except Exception as exc:
            from cerebellum_robot.rap_connection import SourceChanged
            if isinstance(exc,SourceChanged) and reset and prepared and lease.call is None:
                # The pin rejected locally before opening Write. No reset result
                # needs confirmation; resume only the scope suspended above.
                self.on_reset_end(address,True)
                source_rejected=True
            raise
        finally:
            if reset and prepared and not source_rejected:
                # Only an observed result can reopen the data plane. Failure
                # keeps observations unavailable until a confirmed safety stop.
                try: self.on_reset_end(address,confirmed)
                except Exception:
                    confirmed=False
                    raise
                finally:
                    with self.lock:
                        if not confirmed: device.blocked='environment reset result unconfirmed'
                        if device.active is lease: device.active=None
                        lease.finished.set()
            elif reset and prepared:
                # Local source-pin rejection happens before the native Write is
                # opened, and was resumed by the SourceChanged handler above.
                with self.lock:
                    if device.active is lease: device.active=None
                    lease.finished.set()
            elif reset:
                with self.lock:
                    device.blocked='runtime idle was not confirmed before reset'
                    if device.active is lease: device.active=None
                    lease.finished.set()
            else:
                with self.lock:
                    device.recording_error='' if confirmed else 'recording control result unconfirmed'
                    if device.recording is lease: device.recording=None
                    lease.finished.set()

    @staticmethod
    def _token_for_address(reservation_token,address):
        if reservation_token is None: return None,False
        if isinstance(reservation_token,dict):
            if address not in reservation_token: return None,True
            return reservation_token[address],True
        return reservation_token,True

    def reservation_token_current_locked(self,owner,reservation_token):
        """True iff the token exactly covers the owner's current reservations.

        The token must name every device currently reserved by this owner at
        the matching generation.  An expanded same-owner scope therefore makes
        the old incomplete map stale instead of partially releasing it.
        Caller must hold self.lock.  IPC uses this before mutating credentials,
        preserving the Gateway.lock -> credential_lock order used by execute's
        authorize callback.
        """
        if reservation_token is None: return False
        if isinstance(reservation_token,dict):
            if not reservation_token: return False
            reserved={addr for addr,device in self.devices.items()
                      if device.reservation==owner}
            if set(reservation_token)!=reserved: return False
            for address,token in reservation_token.items():
                if token is None: return False
                device=self.devices.get(address)
                if device is None: return False
                if device.reservation!=owner: return False
                if device.reservation_generation!=token: return False
            return True
        matched=False
        for device in self.devices.values():
            if device.reservation==owner:
                matched=True
                if device.reservation_generation!=reservation_token: return False
        return matched

    def _terminal_proof_locked(self, device, owner, token):
        proof = device.release_proof
        if (device.holder == owner
                and not device.reservation_revoked
                and device.reservation_generation == token
                and device.active is None and device.recording is None
                and not device.blocked and not device.stream_stop_unconfirmed
                and not device.stopping and not device.transferring
                and proof is not None
                and proof.generation == token and proof.owner == owner
                and proof.serial == device.lease_serial):
            return proof
        return None

    def _release_terminal_locked(self, device, owner, token):
        if device.reservation != owner or self._terminal_proof_locked(device, owner, token) is None:
            return False
        device.reservation = device.holder = None
        device.reservation_revoked = False
        device.release_proof = None
        return True

    def revoke_owner(self,owner,*,release_delegated=True,reservation_token=None):
        # Revoke the root task even when manual control currently holds it.
        # Mark before I/O so concurrent transfers cannot revive this owner.
        # A generation token opts into bookkeeping-only release when this exact
        # reservation already proved terminal+idle.  Legacy callers pass no
        # token and keep the conservative stop-before-release behaviour.
        reservations=[]
        with self.lock:
            if (reservation_token is not None
                    and not self.reservation_token_current_locked(owner,reservation_token)):
                return {}
            for address,device in self.devices.items():
                token,scoped=self._token_for_address(reservation_token,address)
                if scoped and token is None: continue
                if token is not None and device.reservation_generation!=token: continue
                reserved=device.reservation==owner
                if token is not None and not reserved: continue
                if reserved:
                    if token is not None and self._release_terminal_locked(device,owner,token):
                        continue
                    device.reservation_revoked=True
                    reservations.append((address,device.holder))
                lease=device.active
                if lease is not None and (lease.owner==owner or reserved):
                    lease.cancelled.set()
                    # Reserved owners are stopped by handoff below. Preserve
                    # their feedback stream until that stop observes terminal
                    # proof; cancelling it here erases the very proof we need.
                    if not reserved and lease.call is not None and lease.kind!='reset':
                        lease.call.cancel()
                recording=device.recording
                if recording is not None and (recording.owner==owner or reserved):
                    recording.cancelled.set()
                    if recording.call is not None: recording.call.cancel()
        failures={}
        for address,holder in reservations:
            try:
                if holder!=owner and not release_delegated:
                    with self.lock: device=self.devices[address]
                    self._stop(device,pb.ControlRequest(stop=pb.StopRequest(reason='task revoked')),3,
                               clear_blocked=False)
                    failures[address]='delegated executor must confirm exit before release'
                else:
                    self.handoff(address,owner,holder,None)
            except Exception as exc:
                # Retain the reservation and revocation barrier for diagnosis
                # and an explicit retry; never silently free an uncertain stop.
                failures[address]=('stop_in_progress' if isinstance(exc, ControlError)
                                   and exc.code == 'stop_in_progress' else str(exc))
        return failures

    def close(self):
        # The application must stop active work before closing its command
        # service; shutdown itself still attempts a bounded safety stop.
        with self.lock:
            self.closed=True
            devices=list(self.devices.values())
        for device in devices:
            try:
                if device.active is not None or device.blocked or device.reservation is not None:
                    self._stop(device,pb.ControlRequest(stop=pb.StopRequest(reason='platform shutdown')),3)
            except Exception:
                pass  # retain the barrier for diagnostics; never report idle
            finally: device.connection.close()
