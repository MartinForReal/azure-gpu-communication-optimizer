"""Exercise the daemon and optional NFD reader with synthetic sysfs on Linux."""

import argparse
from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
import socket
import subprocess
import tempfile
import time
import urllib.request

from verify_locality import check_comparison, check_placement, placement_example


SKU = 'Standard_ND96isr_H100_v5'


def fixture(root):
    for i, domain in enumerate((1, 2, 3, 8, 9, 10, 11, 12)):
        gpu = f'{domain:04x}:00:00.0'
        nic = f'{0x101 + i:04x}:00:00.0'
        for bdf, vendor, code in [(gpu, '0x10de', '0x030200'), (nic, '0x15b3', '0x020700')]:
            device = root / 'sys/bus/pci/devices' / bdf
            device.mkdir(parents=True)
            (device / 'vendor').write_text(vendor)
            (device / 'class').write_text(code)
        proc = root / 'proc' / gpu
        proc.mkdir(parents=True)
        (proc / 'information').write_text(
            f'Device Minor: {i}\nGPU UUID: GPU-00000000-0000-4000-8000-{i+1:012x}\n')
        port = device / 'infiniband' / f'mlx5_ib{i}' / 'ports/1'
        (port / 'counters').mkdir(parents=True)
        (port / 'state').write_text('4: ACTIVE')
        (port / 'rate').write_text('400 Gb/sec (4X NDR)')
        (port / 'link_layer').write_text('InfiniBand')
        (port / 'counters/port_xmit_data').write_text('17')
        (port / 'counters/port_rcv_data').write_text('19')
        (port / 'gids').mkdir()
        (port / 'gids/0').write_text(f'fe80::{i+1}')
    (root / 'features.d').mkdir()


def check(agent, root, export, example=False, aligned=False, placement=False):
    fixture(root)
    features = root / 'features.d/agco'
    args = [agent, '--sku', SKU, '--sysfs', root / 'sys', '--gpu-proc', root / 'proc',
            '--state', root / 'state', '--socket', root / 'missing.sock']
    # Same vNUMA does not imply a unique pair. Inventory is independent of NUMA.
    for pci in ('0008', '0101', '0104'):
        (root / 'sys/bus/pci/devices' / (pci + ':00:00.0') / 'numa_node').write_text('0')
    devices = json.loads(subprocess.check_output([*args, '--pci-map']))['devices']
    if [devices[bdf + ':00:00.0']['localityGroup'] for bdf in ('0008', '0101', '0104')] != [
            'ndv5-04', 'ndv5-01', 'ndv5-04']:
        raise RuntimeError('same-NUMA endpoints lost their distinct XML groups')
    # Entirely synthetic PCI addresses, port IDs and rail names in a private fixture.
    inventory = root / 'rails.json'
    inventory.touch(mode=0o600, exist_ok=False)
    now = datetime.now(timezone.utc)
    sample_layout = {'sku': SKU, 'fabric': 'lab', 'expiresAt': (now + timedelta(minutes=2)).isoformat(),
               'ports': [{'pci': f'{0x101 + i:04x}:00:00.0', 'guid': f'{i+1:016x}', 'rail': f'r{7-i}'}
                         for i in range(8)]}
    inventory.write_text(json.dumps(sample_layout))
    args += ['--rail-inventory', inventory]
    report = json.loads(subprocess.check_output([*args, '--pci-map']))
    if not report.get('railProfile') or report.get('fabric') != 'lab':
        raise RuntimeError('no validated rail profile')
    if placement:
        print(json.dumps(placement_example(report)))
        return
    # The second synthetic host connects the same PCI slots to the opposite rails.
    # Ask the real agent to fingerprint that wiring instead of reproducing the hash here.
    def swap_rails(i, j):
        swapped = [dict(port) for port in sample_layout['ports']]
        swapped[i]['rail'], swapped[j]['rail'] = swapped[j]['rail'], swapped[i]['rail']
        inventory.write_text(json.dumps(sample_layout | {'ports': swapped}))
        return json.loads(subprocess.check_output([*args, '--pci-map']))

    other_report = swap_rails(-1, -2)
    if not example:
        # Swapping ungranted ports leaves the HCA order and pair controls intact.
        check_placement(report, other_report, swap_rails(0, 1))
    check_comparison(report, report if aligned else other_report, example)
    if example:
        return
    nic = report['devices']['0104:00:00.0']
    if not report['profileMatched'] or nic['ports'][0]['rail'] != 'r4' or nic['localityGroup'] != 'ndv5-04':
        raise RuntimeError('failed to resolve independently supplied rail')
    for key, bad in [('expiresAt', now.isoformat()), ('sku', 'wrong'), ('fabric', 'x\nunsafe=true'),
                     ('ports', sample_layout['ports'][:-1]), ('ports', sample_layout['ports'][1:] + [sample_layout['ports'][1]]),
                     ('ports', [dict(p, guid='0000000000000001') for p in sample_layout['ports']])]:
        inventory.write_text(json.dumps({**sample_layout, key: bad}))
        if subprocess.run([*args, '--pci-map'], capture_output=True, timeout=5).returncode == 0:
            raise RuntimeError(f'accepted invalid rail inventory: {key}')
    # The daemon gets its own fresh synthetic inventory. Slow CLI subprocesses
    # must not consume the previous fixture's deadline before this test starts.
    daemon_deadline = datetime.now(timezone.utc) + timedelta(minutes=2)
    inventory.write_text(json.dumps(sample_layout | {'expiresAt': daemon_deadline.isoformat()}))
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        addr = '127.0.0.1:' + str(sock.getsockname()[1])
    with subprocess.Popen([*args, '--listen', addr, '--ib-metrics', '--nfd-dir', features.parent], stderr=subprocess.PIPE) as proc:
        try:
            for _ in range(100):
                if proc.poll() is not None:
                    raise RuntimeError(proc.stderr.read().decode()[:350])
                if features.exists():
                    break
                time.sleep(.05)
            data = features.read_text()
            if 'feature.node.kubernetes.io/agco-pci-profile=ndv5' not in data or 'agco-rail-profile=' not in data or 'agco-fabric-group=lab' not in data:
                raise RuntimeError(data)
            expires = datetime.fromisoformat(data.splitlines()[0].split('=')[1].replace('Z', '+00:00'))
            if expires != daemon_deadline.replace(microsecond=0) or expires <= datetime.now(timezone.utc):
                raise RuntimeError('unexpected feature expiration')
            with urllib.request.urlopen('http://' + addr + '/metrics', timeout=3) as response:
                metrics = response.read().decode()
            for key, value in [('tx_bytes_total', 68), ('rx_bytes_total', 76), ('link_bps', 400000000000), ('active', 1)]:
                name = 'gpu_topology_ib_' + key
                if metrics.count(name + '{') != 8 or name + '{pci="0104:00:00.0",adapter="mlx5_ib3",port="1"} ' + str(value) not in metrics:
                    raise RuntimeError(name)
            if export:
                export.write_text(data)
        finally:
            proc.terminate()
            proc.wait(timeout=10)
    if features.exists():
        raise RuntimeError('shutdown did not withdraw NFD file')
    print('PASS: AGCO reporting lifecycle')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('agent', type=Path)
    parser.add_argument('--export', type=Path, help='save a synthetic feature file for an NFD worker test')
    sample = parser.add_mutually_exclusive_group()
    sample.add_argument('--example', action='store_true', help='print a synthetic comparison input and exit')
    sample.add_argument('--placement-example', action='store_true', help='print four synthetic workers for --placement-pairs')
    parser.add_argument('--aligned', action='store_true', help='use matching PCI-to-rail layouts with --example')
    args = parser.parse_args()
    if args.aligned and not args.example:
        parser.error('--aligned requires --example')
    with tempfile.TemporaryDirectory() as work:
        check(args.agent.resolve(strict=True), Path(work), args.export, args.example, args.aligned, args.placement_example)
