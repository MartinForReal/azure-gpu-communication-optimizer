"""Exercise the offline SHARP adapter through its private stdin/stdout CLI."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from verify_locality import bind_grant_ids, make_worker


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/sharp-leaves.py'
SNAPSHOT = (b'SwitchName=A.0_blue-1 Nodes=0x9,0xb001,0x000000000000A001\r\n'
            b'SwitchName=A1 Nodes=0xa002\n'
            b'SwitchName=B1 Nodes=0xb002\n')


def request():
    scope = dict(authority='operator', generation='g1', fabric='lab')
    start, end = '2026-01-01T01:00:00Z', '2026-01-01T01:02:00Z'

    def worker(instance, ports):
        devices = {p['pci']: dict(kind='ib', ports=[dict(number=1, layer='InfiniBand',
                                                        guid=p['guid'], rail=p['rail'])]) for p in ports}
        return dict(instance=instance, observedAt=start, grant={'authorized': False},
                    pciMap=dict(fabric='lab', devices=devices, expiresAt=end),
                    evidence=dict(**scope, instance=instance, observedAt=start, expiresAt=end, ports=ports))

    # Opposite PCI-to-rail wiring. One leaf has already been supplied.
    return dict(**scope, requiredRails=['r0', 'r1'], note='synthetic \u03b1', workers=[
        worker('worker-a', [dict(pci='0101:00:00.0', number=1, guid='000000000000a001', rail='r0', leaf='A.0_blue-1'),
                            dict(pci='0102:00:00.0', number=1, guid='000000000000a002', rail='r1')]),
        worker('worker-b', [dict(pci='0101:00:00.0', number=1, guid='000000000000b002', rail='r1'),
                            dict(pci='0102:00:00.0', number=1, guid='000000000000b001', rail='r0')]),
    ])


def comparison_request():
    # Layout and digests from test/verify-reporting.py bin/agent --example --aligned.
    # Replay the synthetic inventory without requiring a Linux agent for discovery.
    devices = {}
    for i, domain in enumerate((1, 2, 3, 8, 9, 10, 11, 12)):
        group = f'ndv5-{i + 1:02}'
        devices[f'{domain:04x}:00:00.0'] = dict(kind='gpu', localityGroup=group,
                                                uuid=f'GPU-00000000-0000-4000-8000-{i + 1:012x}')
        port = dict(number=1, layer='InfiniBand', state='4: ACTIVE', adapter=f'mlx5_ib{i}', rail=f'r{7 - i}')
        devices[f'{0x101 + i:04x}:00:00.0'] = dict(kind='ib', localityGroup=group, ports=[port])
    report = dict(source='guest+profile', profileMatched=True, sku='Standard_ND96isr_H100_v5',
                  fabric='lab', devices=devices, expiresAt=(datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat(),
                  profileSHA256='c26ff47f1decf03d44ee6e90c4a8afd3bddeec334c5545008f33af2a297e2834',
                  railProfile='e9a09a6ab223b4d160ccfca86bcc1bf2')
    workers = [make_worker(report, index) for index in (1, 2)]
    for worker, peer in zip(workers, reversed(workers)):
        for port in worker['evidence']['ports']:
            del port['leaf']
        worker['grant'] = dict(workload='job-a', instance=worker['instance'], peerInstances=[peer['instance']],
                               observedAt=worker['observedAt'], expiresAt=report['expiresAt'],
                               gpuPCI=['000c:00:00.0', '000b:00:00.0'],
                               nicPCI=['0107:00:00.0', '0108:00:00.0', '0101:00:00.0'],
                               authorized=True, reachable=True, capacityVerified=True,
                               hcaFilterUnset=True, hostNamesVerified=True)
        bind_grant_ids(worker)
    return dict(workload='job-a', authority='operator', generation='g1', fabric='lab',
                requiredRails=['r0', 'r1'], workers=workers)


class SharpLeavesCLI(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'private-snapshot.txt'

    def convert(self, data, snapshot=SNAPSHOT, options=None):
        self.path.write_bytes(snapshot)
        if options is None:
            options = ['--topology', str(self.path)]
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        return subprocess.run([sys.executable, '-B', str(SCRIPT), *options],
                              input=raw, capture_output=True, timeout=10)

    def assert_invalid(self, result):
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b'')
        self.assertEqual(result.stderr, b'invalid SHARP input\n')

    def test_joins_every_guid_and_only_fills_missing_leaves(self):
        data = request()
        expected = deepcopy(data)
        a, b = expected['workers']
        a['evidence']['ports'][1]['leaf'] = 'A1'
        b['evidence']['ports'][0]['leaf'] = 'B1'
        b['evidence']['ports'][1]['leaf'] = 'A.0_blue-1'
        for source in (data, expected):
            result = self.convert(source)
            self.assertEqual((result.returncode, result.stderr), (0, b''))
            self.assertEqual(json.loads(result.stdout), expected)

    def test_comparison_not_conversion_withholds_a_trial_for_expired_evidence(self):
        data = comparison_request()
        snapshot = b''.join(f'SwitchName=L{i} Nodes=0x{108 - i:x},0x{208 - i:x}\n'.encode() for i in range(8))

        def compare():
            converted = self.convert(data, snapshot)
            self.assertEqual((converted.returncode, converted.stderr), (0, b''))
            command = [sys.executable, '-B', str(SCRIPT.with_name('compare-rails.py')), '--suggest-hcas']
            result = subprocess.run(command, input=converted.stdout, capture_output=True, timeout=10)
            self.assertEqual((result.returncode, result.stderr), (0, b''))
            return json.loads(result.stdout)

        fresh = compare()
        self.assertEqual((fresh['status'], fresh['trial']['status']), ('match', 'candidate'))
        data['workers'][1]['evidence']['expiresAt'] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.assertEqual(compare(), {'status': 'unknown', 'reason': 'invalid_window',
                                     'trial': {'status': 'withheld', 'reason': 'no_verified_match'}})

    def test_missing_guid_or_conflicting_existing_leaf_withholds_the_whole_request(self):
        # Neither a hit on a worker's first port nor an existing leaf covers a missing GUID.
        for guid in (b'0xb001', b'0x000000000000A001'):
            with self.subTest(missing=guid):
                self.assert_invalid(self.convert(request(), SNAPSHOT.replace(guid, b'0xc003')))
        for leaf in ('a.0_blue-1', 'unknown', '', None):
            with self.subTest(leaf=leaf):
                data = request()
                data['workers'][1]['evidence']['ports'][1]['leaf'] = leaf
                self.assert_invalid(self.convert(data))

    def test_rejects_duplicate_switches_and_normalized_guids_even_after_complete_coverage(self):
        extra = b'SwitchName=other Nodes=0xc003'
        self.assertEqual(self.convert(request(), SNAPSHOT + extra).returncode, 0)
        for row in (b'SwitchName=B1 Nodes=0xb002', b'SwitchName=B1 Nodes=0xc003',
                    b'SwitchName=other Nodes=0x00B002', b'SwitchName=other Nodes=0x09',
                    extra + b',0x0000C003'):
            with self.subTest(row=row):
                self.assert_invalid(self.convert(request(), SNAPSHOT + row))

    def test_only_complete_switch_membership_rows_are_accepted(self):
        row = b'SwitchName=other Nodes=0xc003'
        for bad in (b'', b'\n', b'\xff', b'unknown header', b'# SwitchName=other Nodes=0xb001',
                    b'SwitchName=other Switches=downstream', row + b' Nodes=0xb002',
                    row.replace(b' ', b'\t'), row + b'\r', row + b'\xe2\x80\xa8SwitchName=third Nodes=0xc004'):
            with self.subTest(bad=bad):
                self.assert_invalid(self.convert(request(), SNAPSHOT + bad if bad else b''))
        for switch in (b'UnKnown', b'none', b'NULL', b'bad/name', b'a,b', b'x' * 129):
            with self.subTest(switch=switch):
                self.assert_invalid(self.convert(request(), SNAPSHOT + row.replace(b'other', switch)))
        for guid in (b'', b'0x0', b'0x', b'0xg', b'abc', b'0Xabc', b'+0x4', b'0x2_f',
                     b'0x10000000000000000', b'0x1,', b'0x1,,0x2', b'0x1, 0x2'):
            with self.subTest(guid=guid):
                self.assert_invalid(self.convert(request(), SNAPSHOT + row.replace(b'0xc003', guid)))

    def test_one_mib_snapshot_limit_includes_the_optional_final_newline(self):
        members = b','.join(f'0x{65536 + i:016x}'.encode() for i in range(55181))
        full = SNAPSHOT + b'SwitchName=extra01 Nodes=' + members
        self.assertEqual(len(full), 1024 * 1024)
        self.assertEqual(self.convert(request(), full).returncode, 0)
        self.assert_invalid(self.convert(request(), full + b'\n'))

    def test_bad_options_files_and_private_json_never_echo_input(self):
        path = str(self.path)
        for args in ([], ['--topology'], ['--private-option', path], ['--top', path],
                     ['--topology', path, '--topology', path], ['--topology', path + '.missing'],
                     ['--topology', str(self.path.parent)]):
            with self.subTest(args=args):
                self.assert_invalid(self.convert(request(), options=args))
        raw = json.dumps(request()).encode()
        for bad in (b'null', b'{"private":', b'\xff', b'[' * 1200 + b']' * 1200,
                    b'{"fabric":"private",' + raw[1:], b'{"private":NaN,' + raw[1:]):
            with self.subTest(prefix=bad[:12]):
                self.assert_invalid(self.convert(bad))

    def test_requires_bounded_input_and_encodable_utf8_json(self):
        limit = 16 * 1024 * 1024
        raw = json.dumps(request(), separators=(',', ':'), ensure_ascii=False).encode()
        self.assertEqual(self.convert(raw.ljust(limit)).returncode, 0)
        self.assert_invalid(self.convert(raw.ljust(limit + 1)))
        for bad in (b'{"number":1e999,' + raw[1:], b'{"note2":"\\ud800",' + raw[1:]):
            with self.subTest(prefix=bad[:16]):
                self.assert_invalid(self.convert(bad))

    def test_retained_padding_straddles_the_comparison_output_limit_by_one_byte(self):
        limit = 16 * 1024 * 1024

        def padded(size):
            data = request() | {'padding': 'x' * size}
            return json.dumps(data, separators=(',', ':'), ensure_ascii=False).encode()

        # Measure fixed output overhead, including the new leaves and final LF.
        size = limit - len(self.convert(padded(0)).stdout)
        accepted = self.convert(padded(size))
        self.assertEqual((accepted.returncode, accepted.stderr, len(accepted.stdout)), (0, b'', limit))
        self.assertEqual(json.loads(accepted.stdout)['padding'], 'x' * size)
        overflow = padded(size + 1)
        self.assertLessEqual(len(overflow), limit)  # Only the augmented request is too large.
        self.assert_invalid(self.convert(overflow))

    def test_requires_one_explicit_scope_and_distinct_worker_instances(self):
        for key in ('authority', 'generation', 'fabric', 'instance'):
            with self.subTest(mismatch=key):
                data = request()
                data['workers'][1]['evidence'][key] = 'other'
                self.assert_invalid(self.convert(data))
        for key, value in (('authority', 'NONE'), ('generation', 'private/name'), ('fabric', 'unknown')):
            with self.subTest(invalid=key):
                data = request()
                data[key] = value
                for worker in data['workers']:
                    worker['evidence'][key] = value
                    if key == 'fabric':
                        worker['pciMap'][key] = value
                self.assert_invalid(self.convert(data))
        for instance in ('worker-a', 'Null'):
            with self.subTest(instance=instance):
                data = request()
                worker = data['workers'][1]
                worker['instance'] = worker['evidence']['instance'] = instance
                self.assert_invalid(self.convert(data))
        data = request()
        data['workers'][1]['pciMap']['fabric'] = 'elsewhere'
        self.assert_invalid(self.convert(data))
        data['workers'].pop()
        self.assert_invalid(self.convert(data))

    def test_requires_declared_time_windows_but_does_not_refresh_them(self):
        data = request()
        worker = data['workers'][1]
        evidence = worker['evidence']
        evidence['observedAt'] = '2026-01-01T09:00:00.012345678+08:00'
        output = json.loads(self.convert(data).stdout)
        self.assertEqual(output['workers'][1]['evidence']['observedAt'], evidence['observedAt'])
        for record, field in ((evidence, 'observedAt'), (evidence, 'expiresAt'),
                              (worker, 'observedAt'), (worker['pciMap'], 'expiresAt')):
            with self.subTest(field=field):
                saved = record.pop(field)
                self.assert_invalid(self.convert(data))
                record[field] = saved
        for end in ('not-a-time', '2026-01-01T01:00:00Z'):
            with self.subTest(end=end):
                evidence['expiresAt'] = end
                self.assert_invalid(self.convert(data))

    def test_validates_every_listed_rail_and_never_shrinks_the_requested_set(self):
        data = request()
        data['requiredRails'] = ['r0']
        self.assertEqual(self.convert(data).returncode, 0)
        self.assert_invalid(self.convert(data, SNAPSHOT.replace(b'0xb002', b'0xc003')))
        for required in ([], 'r0', ['r0', 'r0'], ['r0', 'r1', 'r2'], ['unknown']):
            with self.subTest(required=required):
                self.assert_invalid(self.convert(data | {'requiredRails': required}))
        for rail in ('r0', 'unknown', 'R_1'):
            with self.subTest(rail=rail):
                data['workers'][1]['evidence']['ports'][0]['rail'] = rail
                self.assert_invalid(self.convert(data))
        data = request()
        data['workers'][1]['evidence']['ports'].pop()
        self.assert_invalid(self.convert(data))

    def test_requires_exact_ndv5_ib_port_identity_not_just_a_known_guid(self):
        for field, value in (('pci', '0101:00:00.0'), ('number', True), ('number', 2),
                             ('guid', '0000000000000009'), ('guid', 'b001')):
            with self.subTest(evidence=field, value=value):
                data = request()
                data['workers'][1]['evidence']['ports'][1][field] = value
                self.assert_invalid(self.convert(data))
        for field, value in (('number', 1.0), ('layer', 'Ethernet'), ('rail', 'r2'),
                             ('guid', '0000000000000009')):
            with self.subTest(guest=field):
                data = request()
                device = data['workers'][1]['pciMap']['devices']['0102:00:00.0']
                device['ports'][0][field] = value
                self.assert_invalid(self.convert(data))
        for pci in ('unknown', '000c:00:00.0'):
            with self.subTest(pci=pci):
                data = request()
                worker = data['workers'][1]
                devices = worker['pciMap']['devices']
                devices[pci] = devices.pop('0102:00:00.0')
                worker['evidence']['ports'][1]['pci'] = pci
                self.assert_invalid(self.convert(data))

    def test_membership_cannot_be_reused_across_ports_or_workers(self):
        for duplicate in ('000000000000a001', '000000000000b002'):
            with self.subTest(duplicate=duplicate):
                data = request()
                worker = data['workers'][1]
                worker['evidence']['ports'][1]['guid'] = duplicate
                worker['pciMap']['devices']['0102:00:00.0']['ports'][0]['guid'] = duplicate
                self.assert_invalid(self.convert(data))

        # A guest-only port needs no membership but must not alias a joined port.
        data = request()
        extra = dict(number=1, layer='InfiniBand', rail='r2', guid='000000000000b003')
        data['workers'][1]['pciMap']['devices']['0103:00:00.0'] = dict(kind='ib', ports=[extra])
        self.assertEqual(self.convert(data).returncode, 0)
        for field, value in (('guid', '000000000000a001'), ('rail', 'r1')):
            with self.subTest(alias=field):
                original = extra[field]
                extra[field] = value
                self.assert_invalid(self.convert(data))
                extra[field] = original

    def test_ib_address_cannot_hide_a_duplicate_guid_by_reporting_gpu(self):
        data = request()
        devices = data['workers'][1]['pciMap']['devices']
        port = dict(number=1, layer='InfiniBand', rail='r2', guid='000000000000b003')
        devices['0103:00:00.0'] = dict(kind='ib', ports=[port])
        self.assertEqual(self.convert(data).returncode, 0)

        # This HCA isn't listed in evidence. Its BDF must still identify an IB device.
        duplicate = dict(port, guid='000000000000a001')
        for bad in (dict(kind='gpu', ports=[duplicate]), dict(kind='gpu'), dict(kind='other')):
            with self.subTest(device=bad):
                devices['0103:00:00.0'] = bad
                self.assert_invalid(self.convert(data))

    def test_gpu_at_its_reference_address_must_not_supply_ports(self):
        data = request()
        gpu = dict(kind='gpu', uuid='GPU-00000001-0000-4000-8000-000000000001')
        data['workers'][1]['pciMap']['devices']['0001:00:00.0'] = gpu
        self.assertEqual(self.convert(data).returncode, 0)
        for ports in ([dict(number=1, layer='InfiniBand', rail='r2', guid='000000000000b003')], [], None):
            with self.subTest(ports=ports):
                gpu['ports'] = ports
                self.assert_invalid(self.convert(data))
