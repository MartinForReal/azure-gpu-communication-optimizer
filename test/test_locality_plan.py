"""Exercise the offline trial planner with synthetic --pci-map records."""

from copy import deepcopy
import unittest

from scripts.locality_plan import trial_plan


GPU_A, GPU_B = '0008:00:00.0', '000c:00:00.0'
NIC_A, NIC_B, EXTRA_NIC = '0104:00:00.0', '0108:00:00.0', '0101:00:00.0'


def workers_for_trial():
    devices = {}
    for i, gpu_domain in enumerate((1, 2, 3, 8, 9, 10, 11, 12), 1):
        group = f'ndv5-{i:02}'
        devices[f'{gpu_domain:04x}:00:00.0'] = dict(kind='gpu', localityGroup=group, numa=0)
        devices[f'{0x100 + i:04x}:00:00.0'] = dict(
            kind='ib', localityGroup=group, numa=1,
            ports=[dict(adapter=f'mlx5_{i}', number=1, layer='InfiniBand',
                        state='4: ACTIVE', rail=f'r{i}')],
        )
    a = dict(
        instance='private-worker',
        pciMap=dict(source='guest+profile', profileMatched=True, devices=devices),
        grant=dict(gpuPCI=[GPU_A, GPU_B], nicPCI=[NIC_B, EXTRA_NIC, NIC_A],
                   hcaFilterUnset=True, hostNamesVerified=True),
    )
    b = deepcopy(a)
    b['pciMap']['devices'][NIC_A]['ports'][0]['adapter'] = 'mlx5_10'
    b['pciMap']['devices'][NIC_B]['ports'][0]['adapter'] = 'mlx5_11'
    b['grant']['gpuPCI'].reverse()
    return [a, b]


class TrialPlanTest(unittest.TestCase):
    def assert_withheld(self, workers, reason, rails=None):
        self.assertEqual(trial_plan(workers, ['r8', 'r4'] if rails is None else rails), {
            'status': 'withheld', 'reason': reason,
        })

    def test_candidate_uses_exact_host_names_in_rail_order(self):
        workers = workers_for_trial()
        workers[1]['pciMap']['devices'][EXTRA_NIC]['ports'][0]['state'] = '1: DOWN'
        rails = ['r8', 'r4']
        before = deepcopy((workers, rails))
        self.assertEqual(trial_plan(workers, rails), {
            'status': 'candidate',
            'workers': [{'hcaFilter': '=mlx5_8:1,mlx5_4:1'},
                        {'hcaFilter': '=mlx5_11:1,mlx5_10:1'}],
        })
        self.assertEqual((workers, rails), before)

    def test_filter_needs_at_least_one_active_nonlocal_grant_to_exclude(self):
        workers = workers_for_trial()
        for worker in workers:
            worker['grant']['nicPCI'].remove(EXTRA_NIC)
        self.assertEqual(trial_plan(workers, ['r8', 'r4'], require_reduction=True),
                         {'status': 'withheld', 'reason': 'no_active_hca_excluded'})
        workers[0]['grant']['nicPCI'].append(EXTRA_NIC)
        extra = workers[0]['pciMap']['devices'][EXTRA_NIC]['ports'][0]
        extra['state'] = '1: DOWN'
        self.assertEqual(trial_plan(workers, ['r8', 'r4'], require_reduction=True),
                         {'status': 'withheld', 'reason': 'no_active_hca_excluded'})
        extra['state'] = '4: ACTIVE'
        self.assertEqual(trial_plan(workers, ['r8', 'r4'])['status'], 'candidate')

    def test_explicit_worker_attestations_are_required(self):
        for field in ('hcaFilterUnset', 'hostNamesVerified'):
            for value in (False, None, 1, 'true'):
                with self.subTest(field=field, value=value):
                    workers = workers_for_trial()
                    grant = workers[1]['grant']
                    if value is None:
                        del grant[field]
                    else:
                        grant[field] = value
                    self.assert_withheld(workers, 'invalid_grant')
        workers = workers_for_trial()
        del workers[1]['grant']
        self.assert_withheld(workers, 'invalid_grant')

    def test_grants_require_distinct_exact_pci_ids_of_the_right_kind(self):
        for field, value in (
            ('gpuPCI', []), ('gpuPCI', [GPU_A, GPU_A]), ('gpuPCI', [GPU_A, NIC_A]),
            ('gpuPCI', [GPU_A, GPU_B.upper()]), ('gpuPCI', [GPU_A, '0000' + GPU_B]),
            ('gpuPCI', [GPU_A, 'GPU-fake-identifier']), ('gpuPCI', [GPU_A, '000f:00:00.0']),
            ('nicPCI', [NIC_A, NIC_A]), ('nicPCI', [NIC_A, GPU_B]),
            ('nicPCI', [NIC_A, NIC_B + ' ']), ('nicPCI', NIC_A),
        ):
            with self.subTest(field=field, value=value):
                workers = workers_for_trial()
                workers[1]['grant'][field] = value
                self.assert_withheld(workers, 'invalid_grant')

    def test_gpu_counts_must_match(self):
        workers = workers_for_trial()
        workers[1]['grant']['gpuPCI'].pop()
        self.assert_withheld(workers, 'gpu_count_mismatch')

    def test_requires_observed_matched_inventory(self):
        for field, value in (('source', 'profile-only'), ('profileMatched', False),
                             ('incompletePorts', True), ('devices', None)):
            with self.subTest(field=field):
                workers = workers_for_trial()
                workers[1]['pciMap'][field] = value
                self.assert_withheld(workers, 'invalid_inventory')

    def test_requires_unique_granted_reference_path(self):
        workers = workers_for_trial()
        workers[1]['grant']['nicPCI'].remove(NIC_A)
        self.assert_withheld(workers, 'unverified_local_path')

        for pci, group in ((EXTRA_NIC, 'ndv5-04'), (GPU_B, 'ndv5-04'), (NIC_A, 'ndv5-99')):
            with self.subTest(pci=pci, group=group):
                workers = workers_for_trial()
                workers[1]['grant']['nicPCI'].remove(EXTRA_NIC)
                workers[1]['pciMap']['devices'][pci]['localityGroup'] = group
                self.assert_withheld(workers, 'unverified_local_path')

    def test_required_rail_set_is_exact(self):
        for rails in (['r4'], ['r1', 'r4', 'r8'], ['r1', 'r4']):
            with self.subTest(rails=rails):
                self.assert_withheld(workers_for_trial(), 'rail_set_mismatch', rails)

        workers = workers_for_trial()
        workers[1]['pciMap']['devices'][NIC_B]['ports'][0]['rail'] = 'r4'
        self.assert_withheld(workers, 'rail_set_mismatch')

    def test_rejects_empty_or_malformed_requests(self):
        self.assert_withheld([], 'invalid_request')
        for rails in ([], ['r4', 'r4'], ['r8', []], ['r4', 'R8'], 'r4',
                      [f'r{i}' for i in range(9)]):
            with self.subTest(rails=rails):
                self.assert_withheld(workers_for_trial(), 'invalid_request', rails)

    def test_selected_nic_must_have_one_active_ib_port_one(self):
        for field, value in (('state', '1: DOWN'), ('state', '3: ARMED'),
                             ('layer', 'Ethernet'), ('number', 2),
                             ('number', True), ('number', 1.0), ('number', '1')):
            with self.subTest(field=field, value=value):
                workers = workers_for_trial()
                workers[1]['pciMap']['devices'][NIC_B]['ports'][0][field] = value
                self.assert_withheld(workers, 'unverified_local_path')

        for ports in ([], [None], None, '1'):
            with self.subTest(ports=ports):
                workers = workers_for_trial()
                workers[1]['pciMap']['devices'][NIC_B]['ports'] = ports
                self.assert_withheld(workers, 'unverified_local_path')

        workers = workers_for_trial()
        ports = workers[1]['pciMap']['devices'][NIC_B]['ports']
        ports.append(dict(ports[0], number=2))
        self.assert_withheld(workers, 'unverified_local_path')

    def test_hca_syntax_length_and_uniqueness(self):
        for adapter in ('', None, 'mlx5_10', '^mlx5_1', '=mlx5_1', 'mlx5_1,mlx5_2',
                        'mlx5_1:1:2', 'mlx5_1\n', 'mlx5_1\x00', 'mlx5_\u00e9',
                        'mlx5_1;echo', 'mlx5_ 1', 'x' * 16):
            with self.subTest(adapter=adapter):
                workers = workers_for_trial()
                workers[1]['pciMap']['devices'][NIC_B]['ports'][0]['adapter'] = adapter
                self.assert_withheld(workers, 'unsafe_hca')

        workers = workers_for_trial()
        workers[1]['pciMap']['devices'][NIC_B]['ports'][0]['adapter'] = 'mlx5_1234567890'
        self.assertEqual(trial_plan(workers, ['r8', 'r4'])['workers'][1], {
            'hcaFilter': '=mlx5_1234567890:1,mlx5_10:1',
        })
