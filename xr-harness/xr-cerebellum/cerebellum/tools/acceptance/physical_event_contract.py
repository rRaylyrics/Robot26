from dataclasses import dataclass, asdict
import math

# Facts are about observed *change of contact, support or direction*. They are not
# success/failure labels for the target task.

FACTS = {"contact","confirmed_grasp","carry","released_supported","slip_or_drop","unknown"}


@dataclass(frozen=True)
class PhysicalEvent:
    event_id: str
    type: str
    object_type: str
    task_id: str
    goal_id: str
    correction_epoch: int = 0
    observed_at: float = 0
    before_frame_id: str = ""
    after_frame_id: str = ""
    source_camera: str = ""
    from_zone: str = "unknown"
    to_zone: str = "unknown"
    evidence: str = "direct"
    uncertainty: str = ""


def validate_event(e: PhysicalEvent, now):
    if not isinstance(e, PhysicalEvent):
        raise TypeError("expected PhysicalEvent")
    if e.type not in FACTS:
        raise ValueError("unknown event kind")
    if not e.object_type or not e.goal_id or not e.task_id:
        raise ValueError("goal/object identity required")
    if not isinstance(now, (int,float)) or not 0 <= e.observed_at < now:
        raise ValueError("fact must be earlier than current observation")
    if not e.before_frame_id or not e.after_frame_id:
        raise ValueError("real frame ids are mandatory for physical fact")
    if not e.source_camera:
        raise ValueError("camera source required")
    if e.evidence != "direct":
        raise ValueError("obscured/unverified fact must not masquerade as direct")
    return asdict(e)


def matching_event_facts(events, *, task_id, goal_id, correction_epoch, current_time, required_type=None):
    facts = []
    for event in events or []:
        if not (event.task_id == task_id and event.goal_id == goal_id and event.correction_epoch == correction_epoch):
            continue
        if required_type and event.type != required_type:
            continue
        # Event gets edited into current scope only after explicit time+parent match.
        validate_event(event, current_time)
        facts.append(event)
    return tuple(facts)


def source_bound_event(candidate, frame_records, *, cutoff, task_id, goal_id, correction_epoch=0):
    """Give an observed support-change one real source identity and timeline.

    Identification of motion still comes from the observer. Frame/time/goal
    provenance comes from known recorded fields, not the model's claimed clock.
    A 'complete' predicted by a separate model is never a valid fact kind.
    """
    if not isinstance(candidate, dict):
        raise TypeError('source observation must be structured')
    kind = candidate.get('type')
    if kind not in ('grasp', 'carry', 'place', 'drop'):
        raise ValueError('a narrative or a whole-task verdict is not physical event evidence')
    if candidate.get('evidence') != 'direct':
        raise ValueError('unknown/occluded/uncertain fact cannot be recruited as a direct fact')
    identity = str(candidate.get('object') or '').strip()
    destination = str(candidate.get('destination') or '').strip()
    if not identity:
        raise ValueError('a verified event must name an observed object')
    if kind == 'place' and not destination:
        raise ValueError('place cannot be invented without a plainly observed support')
    times = {}
    camera = {}
    for frame in frame_records:
        ident = frame.get('frame_id')
        at = frame.get('at')
        if not isinstance(ident, str) or not ident or ident in times:
            raise ValueError('duplicate or empty frame record')
        if isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at):
            raise ValueError('uncertain clock must not become invented exact exposure time')
        times[ident] = float(at)
        camera[ident] = str(frame.get('camera') or 'unknown')
    before = candidate.get('before_frame_id')
    after = candidate.get('frame_id')
    if before not in times or after not in times:
        raise ValueError('source identities do not bind either boundary')
    if (isinstance(cutoff, bool) or not isinstance(cutoff, (int, float))
            or not math.isfinite(cutoff)):
        raise ValueError('query cutoff needs a known numerical source clock')
    if (not all(isinstance(value, str) and value.strip()
                for value in (task_id, goal_id))
            or isinstance(correction_epoch, bool)
            or not isinstance(correction_epoch, int) or correction_epoch < 0):
        raise ValueError('fact must stay in its issued task/goal/correction scope')
    if before == after or not times[before] < times[after] < cutoff:
        raise ValueError('only ordered, distinct, physical past source frames qualify')
    return {
        'frame':after, 'previous_frame':before,
        'time':times[after], 'type':kind, 'object':identity,
        'destination':destination, 'evidence':'direct',
        'source_cameras':[camera[before],camera[after]],
        'task_id':task_id,'goal_id':goal_id,
        'correction_epoch':correction_epoch,
    }


def confirmed_pickup(**kwargs):
    # Actual object goes with actual gripper, clear of old support, not just clamp.
    if not (kwargs.pop("moves_with_gripper") and kwargs.pop("clear_of_support")):
        return None
    return PhysicalEvent(type="confirmed_grasp", **kwargs)


def confirmed_supported(**kwargs):
    # Opening hand plus plainly resting target support. Not a disappearance claim.
    if not (kwargs.pop("opened_since_contact") and kwargs.pop("rests_on_support")):
        return None
    return PhysicalEvent(type="released_supported", **kwargs)


def dedupe_source_events(events):
    unique = []
    seen = set()
    for event in events:
        key = (event['type'],event['object'],event['frame'],event['previous_frame'],
               event['time'],event['destination'],event['task_id'],event['goal_id'],event['correction_epoch'])
        if key not in seen:
            unique.append(event)
            seen.add(key)
    return unique
