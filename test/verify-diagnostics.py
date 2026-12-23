"""Check the public CLI using synthetic guest devices; no cluster or daemon."""

import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile


def check_examples(args):
    examples = Path(__file__).resolve().parents[1] / 'examples'
    model = json.loads(subprocess.check_output([*args, '--profile', '--pci-map']))['devices']
    template = json.loads((examples / 'ndv5-dedicated-ib.json').read_text())
    devices = template['spec']['spec']['devices']
    request, = devices['requests']
    rule = request['exactly']
    addresses = sorted(bdf for bdf, dev in model.items() if dev['kind'] == 'ib')
    expressions = [s['cel']['expression'] for s in rule.get('selectors', [])]
    if (rule['count'] != len(addresses) or rule.get('adminAccess')
            or sorted(re.findall(r'"([0-9a-f]{4}:00:00\.0)"', ' '.join(expressions))) != addresses
            or not any('!device.allowMultipleAllocations' in expr for expr in expressions)
            or devices.get('constraints') != [{'requests': [request['name']], 'distinctAttribute': 'dra.net/pciAddress'}]):
        raise RuntimeError('dedicated-IB example must request every NDv5 NIC once without sharing')

    for mode in ('derived', 'exact'):
        template = json.loads((examples / f'ndv5-{mode}.json').read_text())
        requests = template['spec']['spec']['devices']['requests']
        for req, kind in zip(requests, ('gpu', 'ib'), strict=True):
            rule = req['exactly']
            selector = rule['selectors'][-1]['cel']['expression']
            groups = {bdf: info['localityGroup'] for bdf, info in model.items() if info['kind'] == kind}
            if mode == 'derived':
                for expr in (selector, rule['derivedAttributes'][0]['expression']):
                    if json.loads(re.search(r'\{[^}]+\}', expr).group()) != groups:
                        raise RuntimeError(f'{kind} map differs from profile')
            elif [bdf for bdf, group in groups.items() if group == 'ndv5-04'] != re.findall(r'== "([^"]+)"', selector):
                raise RuntimeError(f'{kind} selector differs from group 04')


def check(agent, root):
    sku = 'Standard_ND96isr_H100_v5'
    for flag in ('--claim', '--placement', '--topology-provider', '--dranet-profile'):
        result = subprocess.run([agent, flag, '--version'], capture_output=True, timeout=5)
        if result.returncode == 0 or b'flag provided but not defined' not in result.stderr:
            raise RuntimeError(f'unexpected CLI surface: {flag}')

    args = [agent, '--sku', sku, '--sysfs', root / 'sys', '--gpu-proc', root / 'proc']
    check_examples(args)
    pci = root / 'sys/bus/pci/devices'
    for bdf, vendor, code in [('0008', '0x10de', '0x030200'), ('0104', '0x15b3', '0x020700'),
                              ('0101', '0x15b3', '0x020700')]:
        device = pci / (bdf + ':00:00.0')
        device.mkdir(parents=True)
        (device / 'vendor').write_text(vendor)
        (device / 'class').write_text(code)
        if vendor == '0x15b3':
            hca = 'mlx5_ib7' if bdf == '0104' else 'mlx5_ib2'
            port = device / 'infiniband' / hca / 'ports/1'
            (port / 'counters').mkdir(parents=True)
            (port / 'state').write_text('4: ACTIVE')
            (port / 'link_layer').write_text('InfiniBand')
            (port / 'counters/port_xmit_data').write_text('17')
            (port / 'counters/port_rcv_data').write_text('4611686018427387904')

    for nic, observed, want in [('0104', 'mlx5_ib7:1', ('matched', 'matched')),
                                ('0101', 'mlx5_ib2:1', ('mismatch', 'matched')),
                                ('0104', 'mlx5_ib2:1', ('matched', 'mismatch')),
                                ('0104', '', ('matched', 'unknown'))]:
        request = {'gpuPCI': '00000008:00:00.0', 'nicPCI': nic + ':00:00.0', 'observedPort': observed}
        data = subprocess.check_output([*args, '--check-path'], input=json.dumps(request), text=True, timeout=5)
        report = json.loads(data)
        if (report['allocation'], report['runtime']) != want or report['expectedNIC'] != '0104:00:00.0':
            raise RuntimeError(report)
        port = report['assignedPorts'][0]
        if port.get('txBytes') != 68 or 'rxBytes' in port:
            raise RuntimeError('wrong counter conversion or overflow')
    for invalid in ('{}', json.dumps(request) * 2, json.dumps(request) + ' ' * 4096):
        if subprocess.run([*args, '--check-path'], input=invalid, capture_output=True, text=True, timeout=5).returncode == 0:
            raise RuntimeError('accepted invalid grant')
    ports = pci / '0104:00:00.0/infiniband/mlx5_ib7/ports'
    (ports / '1/state').write_text('1: DOWN')
    for incomplete in (False, True):
        if incomplete:
            (ports / '1/state').write_text('4: ACTIVE')
            (ports / '2').mkdir()
        data = subprocess.check_output([*args, '--check-path'], input=json.dumps(request), text=True, timeout=5)
        if json.loads(data)['allocation'] != 'unknown':
            raise RuntimeError('accepted down or incomplete port inventory')
    print('PASS: direct guest diagnostics, allocation vs observed path, counter overflow, runtime-only CLI')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as work:
        check(Path(sys.argv[1]).resolve(strict=True), Path(work))
