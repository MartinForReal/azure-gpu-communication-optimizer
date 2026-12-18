"""Run the Linux provider and its client with synthetic sysfs, no GPU or cluster."""

import json
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path


def check(binary, root):
    sku = 'Standard_ND96isr_H100_v5'
    snapshot = root / 'provider' / 'topology.json'
    sock = snapshot.with_suffix('.sock')
    profile = json.loads(subprocess.check_output([binary, '--profile', '--sku', sku]))
    for kind, vendor, code in [('GPUs', '0x10de', '0x030200'), ('NICs', '0x15b3', '0x020700')]:
        for i, bdf in enumerate(profile[kind]):
            dev = root / 'sys/bus/pci/devices' / bdf
            dev.mkdir(parents=True)
            (dev / 'vendor').write_text(vendor)
            (dev / 'class').write_text(code)
            if kind == 'NICs':
                port = dev / f'infiniband/mlx5_ib{7-i}/ports/1'
                (port / 'counters').mkdir(parents=True)
                (port / 'gids').mkdir()
                (port / 'gids/0').write_text(f'fe80::{i+1}')
                (port / 'state').write_text('4: ACTIVE')
                (port / 'link_layer').write_text('InfiniBand')
                (port / 'counters/port_rcv_data').write_text('100')

    now = datetime.now(timezone.utc)
    rails = root / 'rails.json'
    rails.write_text(json.dumps({
        'observedAt': now.isoformat(), 'expiresAt': (now + timedelta(minutes=5)).isoformat(),
        'ports': [{'guid': '0000000000000004', 'bdf': '0104:00:00.0',
                   'railID': 'rail-a', 'switchID': 'leaf-01'}],
    }))
    common = [binary, '--provider-dir', snapshot.parent]
    for flags in [['--profile', '--topology-provider'], ['--check-path', '--claim', 'exact'], []]:
        bad = subprocess.run([*common, *flags], capture_output=True, timeout=5)
        if not bad.returncode or snapshot.parent.exists():
            raise RuntimeError('accepted conflicting or incomplete local flags')
    server = subprocess.Popen([*common, '--topology-provider', '--sku', sku,
                               '--sysfs', root / 'sys', '--gpu-proc', root / 'proc', '--rail-file', rails])
    try:
        for _ in range(100):
            if snapshot.exists() or server.poll() is not None:
                break
            time.sleep(0.05)
        if not snapshot.exists():
            raise RuntimeError('provider did not publish')
        payload = {'gpuPCI': '0008:00:00.0', 'nicPCI': '0104:00:00.0', 'observedPort': 'mlx5_ib4:1'}
        result = json.loads(subprocess.check_output([*common, '--check-path'], text=True,
                                                    input=json.dumps(payload), timeout=5))
        if result['runtime'] != 'matched' or result['allocation'] != 'matched':
            raise RuntimeError('wrong path report')
        port = result['assignedPorts'][0]
        if port['railID'] != 'rail-a' or port['rxBytes'] != 400 or 'txBytes' in port:
            raise RuntimeError('wrong rail or traffic')
        metrics = subprocess.check_output(['curl', '-qfsS', '--noproxy', '*', '--unix-socket', sock,
                                           'http://localhost/metrics'], text=True, timeout=5)
        if 'rail="rail-a"' not in metrics or '0000000000000004' in metrics:
            raise RuntimeError('incorrect metrics labels')
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
            raise
    if server.returncode or snapshot.exists() or sock.exists():
        raise RuntimeError('provider did not shut down cleanly')
    print('PASS: local provider, driver path, rail, metrics, shutdown (synthetic)')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as work:
        check(Path(sys.argv[1]).resolve(strict=True), Path(work))
