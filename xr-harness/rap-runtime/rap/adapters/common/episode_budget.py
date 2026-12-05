"""RAP management capability for changing the budget of a live episode."""
import asyncio

TARGET = {'instance_id': 'simulation', 'capability': 'set_episode_budget'}
RESOURCE = 'simulation:episode_budget'


def options_schema(maximum):
    return {'type': 'object', 'additionalProperties': False, 'properties': {
        'step_limit': {'type': 'integer', 'minimum': 1, 'maximum': maximum},
        'disable_step_limit': {'type': 'boolean', 'default': False},
    }, 'not': {'required': ['step_limit', 'disable_step_limit'],
               'properties': {'disable_step_limit': {'const': True}}}}


def parse(options, maximum):
    if options is None:
        return {}
    if not isinstance(options, dict) or set(options) - {'step_limit', 'disable_step_limit'}:
        raise ValueError('unsupported episode budget options')
    disable = options.get('disable_step_limit', False)
    if not isinstance(disable, bool):
        raise ValueError('disable_step_limit must be a boolean')
    if 'step_limit' in options:
        steps = options['step_limit']
        if (disable or isinstance(steps, bool) or not isinstance(steps, (int, float))
                or not 1 <= steps <= maximum or int(steps) != steps):
            raise ValueError('choose one valid positive step limit or disable the budget')
        return {'step_limit': int(steps)}
    return {'disable_step_limit': True} if disable else {}


def live_options(options, *, expected, episode, ended, steps, native, maximum):
    if not expected or expected != episode:
        raise ValueError('episode changed; read the current episode before updating its budget')
    if ended:
        raise ValueError('episode has already ended')
    options = parse(options, maximum)
    if not options.get('disable_step_limit') and options.get('step_limit', native) <= steps:
        raise ValueError('the new step limit must exceed the number of executed steps')
    return options


class EpisodeBudgetControl:
    devices = ()

    def __init__(self, worker, max_steps):
        # Native simulator processes import the budget options in their SDK
        # environment. Only the RAP server constructs this provider.
        from rap.contracts import declare
        from rap.io import Binding
        from rap.model import struct
        from rap.protocol import rap_pb2 as pb

        self.worker = worker
        schema = options_schema(max_steps)
        schema['properties']['expected_episode_id'] = {'type': 'string', 'minLength': 1}
        schema['required'] = ['expected_episode_id']
        cap = pb.CapabilityInstance(**TARGET, resources=[RESOURCE],
            definition=pb.CapabilityDefinition(profile='rap://management/simulation/set-episode-budget/v1',
                summary='Update the native step budget of the current simulation episode',
                access='write', kind='action', input=struct(schema),
                output=struct({'type': 'object', 'required': ['episode_id', 'step_limit', 'steps'],
                    'properties': {'episode_id': {'type': 'string'}, 'step_limit': {'type': ['integer','null']},
                        'steps': {'type': 'integer', 'minimum': 0}}}),
                semantics=struct({'unit': 'native_control_steps', 'applies_to': 'current_episode',
                    'default': 'omitting budget options restores the native step limit',
                    'application': 'between native ticks; no scene reset or physics advance'})))
        self.contracts = [declare(cap, {'max_steps': ({'type': 'integer', 'minimum': 1},
                                                       ['/input/properties/step_limit/maximum'])})]
        self.resources = [pb.ControlResource(key=RESOURCE, authority='simulation', sharing='exclusive',
                                             identity=pb.Identity(scope='simulation', local_id=RESOURCE))]
        self.bindings = [Binding(cap, write=self.write, unary=True, provider=self)]

    async def write(self, targets, _status):
        from rap.io import error, joined
        from rap.model import dictionary

        target, = targets
        try:
            return await joined(asyncio.to_thread(
                self.worker.call, target.capability, **dictionary(target.values)))
        except ValueError as exc:
            raise error('FAILED_PRECONDITION', str(exc)) from exc

    async def close(self):
        # CapabilityIO has drained every joined owner call before closing us.
        return
