"""Check the optional NDv5 leaf group against synthetic guest devices on Linux."""

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import runpy
import subprocess
import tempfile
import time


reporting = runpy.run_path(str(Path(__file__).with_name('verify-reporting.py')))
PREFIX = 'feature.node.kubernetes.io/agco-'


def feature_file(args, root, previous=None):
    feature = root / 'features.d/agco'
    if previous:
        # Simulate an owned file left by a previous daemon, not a clean shutdown.
        feature.write_text(previous)
    cmd = [*args, '--state', root / 'state', '--socket', root / 'missing.sock',
           '--listen', '127.0.0.1:0', '--nfd-dir', feature.parent]
    with subprocess.Popen(cmd, stderr=subprocess.PIPE, text=True) as proc:
        try:
            for _ in range(100):
                if proc.poll() is not None:
                    raise RuntimeError('daemon stopped before publishing features')
                if feature.exists():
                    data = feature.read_text()
                    if data != previous:
                        break
                time.sleep(.05)
            else:
                raise RuntimeError('did not refresh the NFD feature file')
        finally:
            proc.terminate()
            _, log = proc.communicate(timeout=10)
    if proc.returncode or feature.exists():
        raise RuntimeError('daemon failed to withdraw features on shutdown')
    if 'private-' in data + log or re.search(r'GPU-[0-9a-f]{8}-', data + log, re.I):
        raise RuntimeError('private leaf evidence escaped into features or logs')
    return data


def check_gpus(report, verified, group, root):
    leaves = verified['leafSet']
    ids = leaves['gpuUUIDsByPCI']
    a, b = sorted(ids)[:2]
    replacement = 'GPU-abc12345-0000-4000-8000-000000000001'

    def with_ids(mapping):
        return dict(verified, leafSet=dict(leaves, gpuUUIDsByPCI=mapping))

    subset = dict(ids)
    del subset[a]
    report(with_ids(subset), 'missing GPU')
    report(with_ids(ids | {'00ff:00:00.0': replacement}), 'extra GPU')
    report(with_ids(subset | {'00ff:00:00.0': ids[a]}), 'wrong GPU PCI')
    report(with_ids(ids | {a: ids[b], b: ids[a]}), 'swapped GPU identities')
    report(with_ids(ids | {a: replacement}), 'wrong GPU UUID')

    info = root / 'proc' / a / 'information'
    original = info.read_text()
    info.write_text(original.replace(ids[a], ''))
    report(verified, 'missing live GPU UUID', classification='unknown:')
    legacy = dict(verified)
    del legacy['leafSet']
    if not report(legacy).get('railProfile'):
        raise RuntimeError('rail-only reporting unexpectedly requires live GPU UUIDs')
    info.write_text(original.replace(ids[a], replacement))
    report(verified, 'replaced GPU on unchanged PCI')
    if report(with_ids(ids | {a: replacement.upper()}))['leafGroup'] != group:
        raise RuntimeError('a refreshed local GPU identity changed peer equality')

    # Even agreement with the guest cannot qualify an invalid identity.
    for defect, bad in [('zero GPU UUID', 'GPU-00000000-0000-0000-0000-000000000000'),
                        ('malformed GPU UUID', 'GPU-short'), ('duplicate GPU UUID', ids[b].lower())]:
        info.write_text(original.replace(ids[a], bad))
        report(with_ids(ids | {a: bad}), defect)
    info.write_text(original)


def check_group_scope(report, verified, group):
    ports, leaves = verified['ports'], verified['leafSet']
    by_guid = leaves['leavesByGUID']
    reordered = dict(leaves, leavesByGUID=dict(reversed(by_guid.items())))
    if report(dict(verified, ports=ports[::-1], leafSet=reordered))['leafGroup'] != group:
        raise RuntimeError('JSON order changed the leaf group')
    a, b = ports[0]['guid'], ports[1]['guid']
    swapped = by_guid | {a: by_guid[b], b: by_guid[a]}
    for change, updates in [
            ('SKU', dict(sku='Standard_ND96isr_H200_v5')),
            ('fabric', dict(fabric='other')),
            ('authority', dict(leafSet=dict(leaves, authority='private-other'))),
            ('generation', dict(leafSet=dict(leaves, generation='private-next'))),
            ('one rail', dict(ports=[dict(ports[0], rail='r8'), *ports[1:]])),
            ('one leaf', dict(leafSet=dict(leaves, leavesByGUID=by_guid | {a: 'private-new'}))),
            ('same leaves on different rails', dict(leafSet=dict(leaves, leavesByGUID=swapped)))]:
        if report(verified | updates)['leafGroup'] == group:
            raise RuntimeError(f'leaf group ignored {change}')


def check_peers(report, verified, group, layout, peer):
    ports, leaves = verified['ports'], verified['leafSet']
    # A peer has fresh evidence, different device IDs and adapter names, and the
    # opposite PCI-to-rail layout. The leaf on each rail stays the same.
    reporting['fixture'](peer)
    peer_gpus = {}
    for pci, uuid in leaves['gpuUUIDsByPCI'].items():
        peer_gpus[pci] = uuid.replace('GPU-00000000', 'GPU-00000002')
        info = peer / 'proc' / pci / 'information'
        info.write_text(info.read_text().replace(uuid, peer_gpus[pci]))
    other_ports, other_leaves = [], {}
    for i, original in enumerate(reversed(ports)):
        pci = ports[i]['pci']
        ib = peer / 'sys/bus/pci/devices' / pci / 'infiniband'
        device = (ib / f'mlx5_ib{i}').rename(ib / f'peer{i}')
        (device / 'ports/1/gids/0').write_text(f'fe80::a{i}')
        guid = f'00000000000000a{i}'
        other_ports.append(dict(original, pci=pci, guid=guid))
        other_leaves[guid] = leaves['leavesByGUID'][original['guid']]
    now = datetime.now(timezone.utc)
    renewed = dict(leaves, gpuUUIDsByPCI=peer_gpus, leavesByGUID=other_leaves,
                   observedAt=(now - timedelta(minutes=5)).isoformat())
    other = report(dict(verified, leafSet=renewed, ports=other_ports,
                        expiresAt=(now + timedelta(hours=1)).isoformat()), host=peer)
    if other['railProfile'] == layout or other['leafGroup'] != group:
        raise RuntimeError('leaf equality confused with local wiring, identities, ordering or timestamps')


def check(agent, root, export):
    reporting['fixture'](root)
    now = datetime.now(timezone.utc)
    ports = [dict(pci=f'{0x101 + i:04x}:00:00.0', guid=f'{i+1:016x}', rail=f'r{7-i}') for i in range(8)]
    rails = dict(sku=reporting['SKU'], fabric='lab', expiresAt=(now + timedelta(minutes=2)).isoformat(), ports=ports)

    def command(data, host=root):
        inventory = host / 'inventory.json'
        inventory.write_text(json.dumps(data))
        return [agent, '--sku', data.get('sku', reporting['SKU']), '--sysfs', host / 'sys', '--gpu-proc', host / 'proc',
                '--rail-inventory', inventory]

    def report(data, reject=None, host=root, classification=None):
        result = subprocess.run([*command(data, host), '--pci-map'], capture_output=True, text=True, timeout=5)
        if 'private-' in result.stdout + result.stderr or 'GPU-' in result.stderr.upper():
            raise RuntimeError('private evidence in CLI output')
        if reject:
            if result.returncode != 1 or result.stdout or not result.stderr:
                raise RuntimeError(f'expected explicit rejection: {reject}')
            if classification and classification not in result.stderr:
                raise RuntimeError(f'expected {classification} for {reject}')
            return
        result.check_returncode()
        return json.loads(result.stdout)

    legacy = report(rails)
    ids = {pci: d['uuid'] for pci, d in legacy['devices'].items() if d['kind'] == 'gpu'}
    leaves = dict(authority='private-source', generation='private-revision', observedAt=now.isoformat(),
                  leavesByGUID={p['guid']: 'private-leaf-' + p['rail'] for p in ports})
    report(rails | {'leafSet': leaves}, 'missing GPU identity map')
    leaves['gpuUUIDsByPCI'] = ids
    aliases = {k.upper(): v for k, v in rails.items()}
    aliases['PORTS'] = [{k.upper(): v for k, v in p.items()} for p in ports]
    if report(aliases) != legacy:
        raise RuntimeError('case aliases changed a legacy rail-only report')
    repeated = rails | {'ports': [dict(p, RAIL=p['rail']) for p in ports]}
    if report(repeated) != legacy:
        raise RuntimeError('identical rail-only aliases changed the legacy report')
    report(repeated | {'leafSet': leaves}, 'a leaf set must not accept repeated aliases')
    report(rails | {'lEaFsEt': None}, 'mixed-case null opt-in')
    report(rails | {'lEaFsEt': leaves}, 'noncanonical opt-in')
    verified = rails | {'leafSet': leaves}
    report(verified | {'LEAFSET': None}, 'mixed-case override of a leaf set')

    def check_hint(inventory):
        joined = report(inventory)
        group = joined.pop('leafGroup', '')
        if not re.fullmatch('[0-9a-f]{32}', group) or joined != legacy or 'leafGroup' in legacy:
            raise RuntimeError('leaf opt-in must add only an opaque group to the verified rail map')
        data = feature_file(command(inventory), root)
        without = feature_file(command(rails), root, data)
        if sorted(data.splitlines()) != sorted([*without.splitlines(), PREFIX + 'leaf-group=' + group]):
            raise RuntimeError('expected only one additional NFD leaf group matching --pci-map')
        expiry = datetime.fromisoformat(data.splitlines()[0].split('=')[1].replace('Z', '+00:00'))
        if expiry != datetime.fromisoformat(rails['expiresAt']).replace(microsecond=0):
            raise RuntimeError('leaf group outlived or shortened the inventory window')
        return group, data

    group, data = check_hint(verified)
    check_gpus(report, verified, group, root)
    check_group_scope(report, verified, group)
    check_peers(report, verified, group, legacy['railProfile'], root / 'peer')

    by_guid = leaves['leavesByGUID']
    shared = dict.fromkeys(by_guid, 'private-shared')
    shared_inventory = dict(verified, leafSet=dict(leaves, leavesByGUID=shared))
    shared_group, shared_data = check_hint(shared_inventory)
    if shared_group == group:
        raise RuntimeError('a shared first leaf matched eight distinct leaves')
    check_peers(report, shared_inventory, shared_group, legacy['railProfile'], root / 'shared-peer')

    missing = dict(by_guid)
    first = missing.pop(ports[0]['guid'])
    report(dict(verified, sku='Standard_ND96amsr_A100_v4'), 'non-NDv5 profile')
    report(dict(verified, ports=ports[:-1]), 'partial rail inventory')
    report(dict(verified, ports=[dict(ports[0], rail=ports[1]['rail']), *ports[1:]]), 'duplicate rail')
    crossed = [dict(ports[0], guid=ports[1]['guid']), dict(ports[1], guid=ports[0]['guid']), *ports[2:]]
    report(dict(verified, ports=crossed), 'right GUIDs on wrong PCI addresses')
    for defect, mapping in [
            ('missing leaf', missing),
            ('foreign GUID', missing | {'0000000000000009': first}),
            ('zero GUID', missing | {'0000000000000000': first}),
            ('extra GUID', by_guid | {'0000000000000009': 'private-extra'}),
            ('partly shared leaves', by_guid | {ports[-1]['guid']: first})]:
        report(rails | {'leafSet': dict(leaves, leavesByGUID=mapping)}, defect)

    def check_withdrawal(bad, previous=data):
        refreshed = feature_file(command(bad), root, previous)
        if PREFIX + 'topology-matched=true' not in refreshed or any(
                PREFIX + key in refreshed for key in ('rail-profile', 'fabric-group', 'leaf-group')):
            raise RuntimeError('invalid evidence must withdraw external hints but keep local inventory')

    check_withdrawal(dict(rails, leafSet=dict(leaves, leavesByGUID=missing)))
    check_withdrawal(dict(verified, expiresAt=now.isoformat()))
    port = root / 'sys/bus/pci/devices/0108:00:00.0/infiniband/mlx5_ib7/ports/1'
    (port / 'state').write_text('1: DOWN')
    if report(rails).get('railProfile') != legacy['railProfile']:
        raise RuntimeError('link state changed the legacy rail layout')
    report(verified, 'down IB port', classification='ineligible:')
    check_withdrawal(verified)
    check_withdrawal(shared_inventory, shared_data)

    (port / 'state').write_text('4: ACTIVE')
    for field, bad in [('link_layer', 'Ethernet'), ('state', ''), ('state', '4: UNKNOWN'),
                       ('gids/0', 'fe80::'), ('gids/0', '2001::8'), ('gids/0', 'fe80::7')]:
        original = (port / field).read_text()
        (port / field).write_text(bad)
        report(verified, f'invalid local {field}: {bad}', classification='unknown:')
        (port / field).write_text(original)

    other = port.with_name('2')
    other.mkdir()
    for layer in ('InfiniBand', 'Ethernet'):
        (other / 'link_layer').write_text(layer)
        report(verified, 'second port on an expected HCA: ' + layer, classification='unknown:')
    port.parent.rename(root / 'missing-ports')
    report(verified, 'missing local ports', classification='unknown:')

    if export:
        export.write_text(data)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('agent', type=Path)
    parser.add_argument('--export', type=Path, help='save one synthetic daemon feature file for an NFD worker test')
    options = parser.parse_args()
    with tempfile.TemporaryDirectory() as work:
        check(options.agent.resolve(strict=True), Path(work), options.export)
    print('PASS: optional NDv5 leaf group')
