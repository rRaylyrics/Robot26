"""Explicit contract specialization shared by native machine adapters."""
from ...contracts import declare
from ...model import dictionary
from ...conformance.core import suite_for_contract


def native_contracts(capabilities, *, semantic_parameters=(), schema_parameters=None):
    """Only adapter-specified fields may differ under the same contract URI."""
    bodies = []
    for cap in capabilities:
        parameters = {'label': ({'type': 'string'}, ['/summary'])}
        semantics = dictionary(cap.definition.semantics)
        for name, schema in semantic_parameters:
            if name in semantics:
                parameters[name] = (schema, ['/semantics/' + name])
        parameters.update((schema_parameters or {}).get(cap.capability, {}))
        bodies.append(declare(cap, parameters, suite=suite_for_contract(cap.definition.profile)))
    return bodies
