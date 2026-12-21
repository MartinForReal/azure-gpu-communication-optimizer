"""Add private, operator-supplied SHARP leaves to an offline rail comparison request."""

import json
from pathlib import Path
import re
import sys

from locality_plan import valid_rails
from trial_input import MAX_INPUT_BYTES, read_input
from trial_profile import reference_devices, timestamp, valid_id


MAX_TOPOLOGY_BYTES = 1024 * 1024


def read_leaves(path):
    if not path.is_file():
        raise ValueError('expected a snapshot file')
    with path.open('rb') as stream:
        raw = stream.read(MAX_TOPOLOGY_BYTES + 1)
    if len(raw) > MAX_TOPOLOGY_BYTES:
        raise ValueError('oversized snapshot')
    text = raw.decode('utf-8').replace('\r\n', '\n')
    leaves, switches = {}, set()
    # Parse the entire snapshot: even an unknown trailing row could hide a second membership.
    for row in text.removesuffix('\n').split('\n'):
        match = re.fullmatch(r'SwitchName=(\S+) Nodes=(\S+)', row)
        if not match:
            raise ValueError('invalid row')
        switch, nodes = match.groups()
        if not valid_id(switch) or switch in switches:
            raise ValueError('invalid switch')
        switches.add(switch)
        for token in nodes.split(','):
            if not re.fullmatch(r'0x[0-9A-Fa-f]{1,16}', token):
                raise ValueError('invalid GUID')
            guid = token[2:].lower().zfill(16)
            if guid == '0' * 16 or guid in leaves:
                raise ValueError('invalid membership')
            leaves[guid] = switch
    return leaves


def ib_ports(devices, reference, seen_guids):
    # An unrequested HCA can still make a requested GUID or rail ambiguous.
    by_rail = {}
    for pci, device in devices.items():
        kind, _ = reference[pci]
        if device['kind'] != kind:
            raise ValueError('device kind mismatch')
        if kind == 'gpu':
            if 'ports' in device:
                raise ValueError('unexpected GPU ports')
            continue
        port, = device['ports']
        rail, guid = port['rail'], port['guid']
        if (port['layer'] != 'InfiniBand'
                or type(port['number']) is not int or port['number'] != 1
                or not valid_rails([rail]) or rail in by_rail or guid in seen_guids
                or not re.fullmatch('[0-9a-f]{16}', guid) or guid == '0' * 16):
            raise ValueError('invalid IB port')
        seen_guids.add(guid)
        by_rail[rail] = (pci, guid)
    return by_rail


def augment(request, leaves):
    scope = ('authority', 'generation', 'fabric')
    workers, required = request['workers'], request['requiredRails']
    if (not valid_rails(required) or not all(valid_id(request[k]) for k in scope)
            or not isinstance(workers, list) or len(workers) < 2):
        raise ValueError('invalid scope')
    reference, instances, seen_guids = reference_devices(), set(), set()
    for worker in workers:
        instance, evidence, report = worker['instance'], worker['evidence'], worker['pciMap']
        if (not valid_id(instance) or instance in instances or evidence['instance'] != instance
                or any(evidence[k] != request[k] for k in scope) or report['fabric'] != request['fabric']):
            raise ValueError('inconsistent worker scope')
        instances.add(instance)
        # Do not mint or refresh observations. compare-rails still checks freshness.
        if (timestamp(evidence['observedAt']) >= timestamp(evidence['expiresAt'])
                or timestamp(worker['observedAt']) >= timestamp(report['expiresAt'])):
            raise ValueError('invalid time window')
        ports = evidence['ports']
        if not isinstance(ports, list):
            raise ValueError('invalid ports')
        rails = [port['rail'] for port in ports]
        if not valid_rails(rails) or not set(required).issubset(rails):
            raise ValueError('invalid rail coverage')
        observed = ib_ports(report['devices'], reference, seen_guids)
        for port in ports:
            if (type(port['number']) is not int or port['number'] != 1
                    or observed[port['rail']] != (port['pci'], port['guid'])):
                raise ValueError('port identity mismatch')
            leaf = leaves[port['guid']]
            if port.setdefault('leaf', leaf) != leaf:
                raise ValueError('conflicting leaf')


if __name__ == '__main__':
    try:
        option, topology = sys.argv[1:]
        if option != '--topology':
            raise ValueError('expected --topology')
        request = read_input(sys.stdin.buffer)
        augment(request, read_leaves(Path(topology)))
        # Serialize and check the whole document before writing any private bytes.
        text = json.dumps(request, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        output = (text + '\n').encode('utf-8')
        if len(output) > MAX_INPUT_BYTES:
            raise ValueError('oversized comparison request')
        sys.stdout.buffer.write(output)
    except (OSError, AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        sys.stderr.buffer.write(b'invalid SHARP input\n')
        sys.exit(2)
