"""Shared launcher identity and bounded UTF-8 JSON input for trial commands."""

import json
import os


MAX_INPUT_BYTES = 16 * 1024 * 1024


def worker_target():
    """The caller must validate this identity against the current assignment."""
    return dict(workload=os.getenv('AGCO_TRIAL_WORKLOAD'), instance=os.getenv('AGCO_TRIAL_INSTANCE'),
                podUID=os.getenv('AGCO_TRIAL_POD_UID'))


def _unique_object(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError('duplicate key')
    return obj


def _reject_constant(_):
    raise ValueError('invalid JSON number')


def read_input(stream):
    raw = stream.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError('oversized document')
    return json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_object,
                      parse_constant=_reject_constant)
