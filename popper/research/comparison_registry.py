"""Registered comparison engines shared by execution, adapters and replay."""
from __future__ import annotations

from ..core import ProtocolError


def supported_schemas():
    return frozenset({
        'figs-grouped-ci/v1',
        'paired-unit-ci/v1',
        'paired-unit-ci/v2',
        'open-unit-ci/v1',
        'prediction-packet-ci/v1',
    })


def supported_metrics(schema):
    """A declaration gate; successful execution still verifies full artifacts."""
    engine(schema)  # reject unknown registrations
    names = ('mae', 'mse') if schema in {'paired-unit-ci/v2', 'open-unit-ci/v1'} else ('mae',)
    return tuple({'name': name, 'direction': 'min'} for name in names)


def engine(schema):
    if schema == 'prediction-packet-ci/v1':
        from . import prediction_comparison
        return prediction_comparison
    if schema == 'open-unit-ci/v1':
        from . import open_comparison
        return open_comparison
    if schema == 'paired-unit-ci/v2':
        from . import unit_comparison
        return unit_comparison
    if schema == 'paired-unit-ci/v1':
        from . import paired_comparison
        return paired_comparison
    if schema in {'figs-grouped-ci/v1', None}:  # old FIGS descriptors had no tag
        from . import grouped_comparison
        return grouped_comparison
    raise ProtocolError('Unregistered comparison schema')


def compare(controller, baseline, observation, protocol):
    schema = protocol.get('schema')
    module = engine(schema)
    hid = observation['hypothesis_id']
    if schema in {'paired-unit-ci/v1', 'paired-unit-ci/v2'}:
        ids = [hid, protocol['hypothesis_contrasts'][hid]['alternative_id']]
    elif schema == 'open-unit-ci/v1':
        contrasts = protocol.get('hypothesis_contrasts') or {}
        ids = [hid, contrasts[hid]['alternative_id']] if hid in contrasts else [hid]
    else:
        ids = list(protocol['hypothesis_predictions'])
    return ids, module.compare_observations(controller.project, controller.run_dir, baseline, observation)


def verify_artifact(descriptor, observations):
    return engine(descriptor.get('comparison_schema')).verify_artifact(descriptor, observations)
