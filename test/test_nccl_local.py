"""Exercise the local INFO payload seam with synthetic, pinned-format records."""

import unittest

from scripts.nccl_local import local_setup


class LocalSetup(unittest.TestCase):
    def test_absence_is_unknown_for_multiple_ranks_and_not_applicable_for_one(self):
        info = '2 coll channels, 2 collnet channels, 0 nvls channels, 2 p2p channels'
        self.assertEqual(local_setup({2: [info], 4: []}, {2: 7, 4: 6}), {
            'status': 'unknown', 'p2p': None, 'shm': None, 'indirect': None, 'directions': [],
        })
        self.assertEqual(local_setup({2: [info]}, {2: 7}), {
            'status': 'not_applicable', 'p2p': 0, 'shm': 0, 'indirect': 0, 'directions': [],
        })
        self.assertEqual(local_setup({2: ['Channel 00/0 : 2[7] -> 4[6] via P2P/MNNVL']}, {2: 7}), {
            'status': 'unknown', 'p2p': None, 'shm': None, 'indirect': None, 'directions': [],
            'reason': 'contradictory_local_setup',
        })

    def test_joins_both_endpoints_and_the_intermediate_rank_to_the_worker_roster(self):
        good = 'Channel 00/0 : 2[7] -> 4[6] via P2P/CUMEM'
        for owner, bad in (
            (4, 'Channel 01 : 2[7] -> 4[6] via SHM/direct'),
            (2, 'Channel 01 : 2[6] -> 4[6] via SHM/direct'),
            (2, 'Channel 01 : 2[7] -> 4[7] via SHM/direct'),
            (2, 'Channel 01 : 2[7] -> 2[7] via SHM/direct'),
            (2, 'Channel 01/0 : 2[7] -> 6[6] via P2P/MNNVL'),
            (2, 'Channel 01/0 : 2[7] -> 4[6] via P2P/indirect/6[5]'),
            (2, 'Channel 01/0 : 2[7] -> 4[6] via P2P/indirect/8[7]'),
            (2, 'Channel 01/0 : 2[7] -> 4[6] via P2P/indirect/4[6]'),
        ):
            with self.subTest(owner=owner, payload=bad):
                messages = {2: [good], 4: [], 8: []}
                messages[owner].append(bad)
                self.assertEqual(local_setup(messages, {2: 7, 4: 6, 8: 5}), {
                    'status': 'unknown', 'p2p': None, 'shm': None, 'indirect': None,
                    'directions': [], 'reason': 'contradictory_local_setup',
                })

    def test_rejects_bad_input_types_and_unknown_log_owners_without_echoing_input(self):
        for messages, roster in (
            (None, {2: 7, 4: 6}), ({}, None), ({}, {}),
            ({'sensitive-example': []}, {2: 7}), ({6: []}, {2: 7}),
            ({True: []}, {1: 7}), ({1: []}, {True: 7}), ({2: []}, {2: False}),
            ({2: []}, {2: -1}), ({2: []}, {2: 2**31}),
            ({2: 'not a list'}, {2: 7}), ({2: [None]}, {2: 7}),
            ({2: ['part one\npart two']}, {2: 7}),
        ):
            with self.subTest(messages=messages, roster=roster):
                self.assertEqual(local_setup(messages, roster), {
                    'status': 'unknown', 'p2p': None, 'shm': None, 'indirect': None,
                    'directions': [], 'reason': 'invalid_local_inputs',
                })

    def test_rejects_repeated_explicit_p2p_setup_but_not_separate_connection_indexes(self):
        first = 'Channel 00/0 : 2[7] -> 4[6] via P2P/CUMEM'
        second = 'Channel 00/1 : 2[7] -> 4[6] via P2P/IPC'
        self.assertEqual(local_setup({2: [first, second]}, {2: 7, 4: 6}), {
            'status': 'observed', 'p2p': 2, 'shm': 0, 'indirect': 0, 'directions': [[2, 4]],
        })
        for repeated in (first, 'Channel 00/0 : 2[7] -> 4[6] via P2P/IPC'):
            with self.subTest(payload=repeated):
                self.assertEqual(local_setup({2: [first, repeated]}, {2: 7, 4: 6}), {
                    'status': 'unknown', 'p2p': None, 'shm': None, 'indirect': None,
                    'directions': [], 'reason': 'contradictory_local_setup',
                })

    def test_ignores_non_setup_payloads_including_net_and_ring_membership(self):
        messages = {2: [
            'Channel 00/02 : 2 4',
            'Channel 02/0 : 2[7] -> 4[6] [send] via NET/Socket/0',
            'Channel 00/0 : 2[7] -> 4[6] [send] via NET/Name via SHM/0',
            'Ring 00 : 2[7] <- 4[6] via P2P/CUMEM',
            'Could not enable P2P between dev 0(=a000) and dev 1(=b000)',
            'MMAP allocated shareable host buffer fixture size 16 ptr 0x1234',
            'Channel 00 : 2[7] -> 4[6] via SHM/direct',
        ], 4: []}
        self.assertEqual(local_setup(messages, {2: 7, 4: 6}), {
            'status': 'observed', 'p2p': 0, 'shm': 1, 'indirect': 0, 'directions': [[2, 4]],
        })

    def test_non_pinned_local_records_withhold_even_alongside_good_evidence(self):
        good = 'Channel 00/0 : 2[7] -> 4[6] via P2P/CUMEM'
        for bad in (
            'Channel 00/0 : 2[7] -> 4[6] via SHM/direct',
            'Channel 00 : 2[7] -> 4[6] via SHM/direct/read',
            'Channel 00 : 2[7] -> 4[6] via P2P/CUMEM',
            'Channel 01/0 : 2[7] -> 4[6] [receive] via P2P/IPC',
            'Channel 01/0 : 2[7] -> 4[6] via P2P/CUMEM/read/CE',
            'Channel 01/0 : 2[7] -> 4[6] via P2P/NVLink',
            'Channel 01/0 : 2[7] -> 4[6] via p2p/IPC',
            'Channel 01/0 : 2[7] -> 4[6] via P2P',
            'Channel 01/0 : ٢[7] -> 4[6] via P2P/IPC',
            'Channel 01/0 : 02[7] -> 4[6] via P2P/IPC',
            'Channel 01/2 : 2[7] -> 4[6] via P2P/IPC',
            'Channel 64/0 : 2[7] -> 4[6] via P2P/IPC',
            'Channel 64 : 2[7] -> 4[6] via SHM/direct',
        ):
            with self.subTest(payload=bad):
                self.assertEqual(local_setup({2: [good, bad], 4: []}, {2: 7, 4: 6}), {
                    'status': 'unknown', 'p2p': None, 'shm': None, 'indirect': None,
                    'directions': [], 'reason': 'malformed_local_setup',
                })

    def test_direct_pointer_is_upstream_valid_but_not_for_distinct_rank_processes(self):
        for suffix in ('direct pointer', 'direct pointer/read'):
            with self.subTest(suffix=suffix):
                messages = {2: [f'Channel 00/0 : 2[7] -> 4[6] via P2P/{suffix}'], 4: []}
                self.assertEqual(local_setup(messages, {2: 7, 4: 6}), {
                    'status': 'unknown', 'p2p': None, 'shm': None, 'indirect': None,
                    'directions': [], 'reason': 'unsupported_direct_pointer',
                })

    def test_counts_sender_setups_without_inventing_receives_or_shm_indexes(self):
        shm = 'Channel 03 : 2[7] -> 4[6] via SHM/direct'
        messages = {
            4: ['Channel 63/1 : 4[6] -> 2[7] via P2P/IPC/CE'],
            2: ['Channel 00/0 : 2[7] -> 4[6] via P2P/CUMEM/read',
                'Channel 01/1 : 2[7] -> 8[5] via P2P/indirect/4[6]/read',
                'Channel 02/0 : 2[7] -> 4[6] via P2P/MNNVL', shm, shm],
            8: [],
        }
        self.assertEqual(local_setup(messages, {2: 7, 4: 6, 8: 5}), {
            'status': 'observed', 'p2p': 4, 'shm': 2, 'indirect': 1,
            'directions': [[2, 4], [2, 8], [4, 2]],
        })
