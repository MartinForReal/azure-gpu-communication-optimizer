"""Synthetic NCCL INFO records; no worker logs or hardware required."""

import unittest

try:
    from nccl_channels import parse_graph, parse_rank
except ModuleNotFoundError:  # unittest discovery from the repository root
    from scripts.nccl_channels import parse_graph, parse_rank


def sample_log(rank: int, world: int, gpu: str, hca_filter: str | None,
               devices: list[str], channels: list[str]) -> str:
    """One communicator, local CUDA/NVML index 0; devices in logged ID order."""
    # NVIDIA/nccl 351f33fd087e0c4d0cfb99f1c61dc13da7996c28: src/debug.cc:358-393,
    # src/transport/net_ib/init.cc:465,658-678 and src/init.cc:2352-2353.
    bus = int(gpu.replace(':', '').replace('.', ''), 16)
    messages = []
    if hca_filter is not None:
        messages.append(f'NCCL_IB_HCA set to {hca_filter}')
    if devices:
        ports = ' '.join(f'[{i}]{device}/IB' for i, device in enumerate(devices))
        messages.append(f'NET/IB : Using {ports} [RO]; OOB eth0:192.0.2.1<0>')
    messages.extend(channels)
    messages.append(f'ncclCommInitRank comm 0x1234 rank {rank} nranks {world} cudaDev 0 '
                    f'nvmlDev 0 busId {bus:x} commId 0xabc - Init COMPLETE')
    return ''.join(f'worker:{100 + rank}:123 [0] NCCL INFO {line}\n' for line in messages)


_GPU = '000c:00:00.0'
_SEND = 'Channel 00/0 : 0[0] -> 2[0] [send] via NET/IB/0/GDRDMA'
_SINGLETON = ('NET/IB : Made virtual device [0] name=mlx5_ib7 speed=400000 '
              'ndevs=1 rail=3 plane=-1')


def filled_record(name, assigned, supplied=-1):
    # Pinned graph/topo.cc:1822-1825. Plugin input is in parentheses.
    return (f'ncclTopoPopulateNics : Filled {name} in topo with pciPath=/private '
            f'net=1 gin=(null) rma=(null) keep=1 coll=(null) '
            f'rail={assigned} ({supplied}) plane=65536 (-1)')


def rail_groups(text, names, tagged):
    return parse_graph(text, names, tagged)['groups']


class GraphRailGroups(unittest.TestCase):
    def test_compare_group_membership_not_numeric_order(self):
        # Pinned graph/topo.cc:1822-1825. A graph can supply the same fallback
        # ID for two devices even when their physical port GUIDs differ.
        def record(name, assigned, supplied=-1):
            return 'node:51:52 [0] NCCL INFO ' + filled_record(name, assigned, supplied) + '\n'

        names = ['ib0', 'ib1', 'ib2']
        raw = record('ib2', 65537) + record('ib1', 65536) + record('ib0', 65537)
        self.assertEqual(rail_groups(raw, names, False), (0, 1, 0))
        embedded = raw.replace('NCCL INFO ', 'NCCL INFO note: NCCL INFO ')
        self.assertIsNone(rail_groups(embedded, names, False))
        aux = record('ib0', 65538).replace('net=1 gin=(null)', 'net=0 gin=1')
        self.assertEqual(rail_groups(aux + raw, names, False), (0, 1, 0))
        self.assertIsNone(rail_groups(aux, ['ib0'], False))
        self.assertIsNone(rail_groups(raw + record('ib0', 65538), names, False))
        self.assertIsNone(rail_groups(raw.replace('plane=65536', 'plane=3'), names, False))
        self.assertIsNone(rail_groups(raw, names, True))
        self.assertIsNone(rail_groups(raw, names + ['ib3'], False))
        explicit = ''.join(record(name, i, i) for i, name in enumerate(names))
        self.assertEqual(rail_groups(explicit, names, True), (0, 1, 2))
        self.assertIsNone(rail_groups(explicit, names[::-1], True))
        self.assertIsNone(rail_groups(explicit, names, False))


class RankLogTest(unittest.TestCase):
    def test_local_prefix_cannot_hide_an_explicit_net_marker(self):
        local = 'Channel 00/0 : 0[0] -> 1[1] via P2P/CUMEM'
        for payload in (local, local.replace('P2P/CUMEM', 'SHM/direct')):
            self.assert_rejected(sample_log(0, 4, _GPU, None, ['mlx5_ib7:1'], [
                _SEND, payload + ' via NET/IB/0/GDRDMA']))

    def assert_rejected(self, log):
        with self.assertRaises(ValueError) as error:
            parse_rank(log)
        self.assertNotRegex(str(error.exception), r'worker|mlx5|192\.0\.2|0xabc|PRIVATE')

    def test_resolves_each_direction_by_rank_local_id_not_filter_or_name_order(self):
        log = sample_log(2, 4, '000c:00:00.0', '=mlx5_ib0:1:0,mlx5_ib1:1:1',
                         ['mlx5_ib1:1:1', 'mlx5_ib0:1:0'], [
            'Channel 00/0 : 2[0] -> 0[6] [send] via NET/IB/0/GDRDMA',
            'Channel 00/1 : 1[3] -> 2[0] [receive] via NET/IB/1/GDRDMA(PCI)/Shared/flush=Always',
            'Channel 01/1 : 2[0] -> 3[1] [send] via NET/IB/0(1)/Shared',
        ])
        self.assertEqual(parse_rank(log), {
            'rank': 2, 'world': 4, 'gpu': '000c:00:00.0', 'comm': '0xabc',
            'process': 'worker:102', 'cuda': 0, 'nvml': 0,
            'filter': '=mlx5_ib0:1:0,mlx5_ib1:1:1', 'ibPorts': {'mlx5_ib0:1', 'mlx5_ib1:1'},
            'channels': [
                dict(channel=0, connection=0, sender=2, receiver=0, direction='send', peerNvml=6,
                     transport='ib', port='mlx5_ib1:1', rail=1, gdr=True, proxy=None),
                dict(channel=0, connection=1, sender=1, receiver=2, direction='receive', peerNvml=3,
                     transport='ib', port='mlx5_ib0:1', rail=0, gdr=True, proxy=None),
                dict(channel=1, connection=1, sender=2, receiver=3, direction='send', peerNvml=1,
                     transport='ib', port='mlx5_ib1:1', rail=1, gdr=False, proxy=1),
            ],
        })

    def test_background_threads_can_have_different_cuda_ordinals(self):
        identity = ('ncclCommInitRankConfig comm 0x77 rank 1 nranks 4 cudaDev 2 '
                    'nvmlDev 5 busId af1f7 commId 0xdef')
        log = f"""node:41:41 [-1] NCCL INFO Bootstrap: Using eth0:192.0.2.1<0>
node:41:41 [0] NCCL INFO NCCL_CROSS_NIC set by environment to 0.
node:41:41 [0] NCCL INFO NCCL_IB_HCA set by environment to =mlx5_ib7:2
node:41:42 [2] NCCL INFO NCCL_IB_HCA set to =mlx5_ib7:2
node:41:42 [2] NCCL INFO NET/IB : Made virtual device [0] name=mlx5_ib7 speed=400000 ndevs=1 rail=-1 plane=-1
node:41:42 [2] NCCL INFO NET/IB : Using [0]mlx5_ib7:2/IB ; OOB eth0:192.0.2.1<0>
node:41:42 [2] NCCL INFO [Rank 1] {identity} - Init START
node:41:43 [0] NCCL INFO [Proxy Service] Device 2 CPU core 4
node:41:42 [2] NCCL INFO {identity} - Init COMPLETE
node:41:44 [2] NCCL INFO Channel 03/0 : 0[1] -> 1[5] [receive] via NET/IB/0/GDRDMA/flush=None
"""
        self.assertEqual(parse_rank(log), {
            'rank': 1, 'world': 4, 'gpu': '0000:af:1f.7', 'comm': '0xdef',
            'process': 'node:41', 'cuda': 2, 'nvml': 5,
            'filter': '=mlx5_ib7:2', 'ibPorts': {'mlx5_ib7:2'},
            'channels': [dict(channel=3, connection=0, sender=0, receiver=1, direction='receive', peerNvml=1,
                              transport='ib', port='mlx5_ib7:2', rail=None, gdr=True, proxy=None)],
        })

    def test_device_numbers_are_explicit_and_scoped_to_one_log(self):
        first = sample_log(0, 4, _GPU, None, [], [
            _SINGLETON,
            'NET/IB : Made virtual device [1] name=mlx5_ib2 speed=400000 ndevs=1 rail=4 plane=-1',
            'NET/IB : Using [1]mlx5_ib2:1:4/IB [0]mlx5_ib7:1:3/IB [RO]; OOB eth0:192.0.2.1<0>',
            _SEND,
        ])
        second = sample_log(2, 4, _GPU, None, ['mlx5_ib2:1'], [
            'Channel 00/0 : 0[0] -> 2[0] [receive] via NET/IB/0',
        ])
        a, b = (parse_rank(log)['channels'][0] for log in (first, second))
        self.assertEqual((a['port'], a['rail']), ('mlx5_ib7:1', 3))
        self.assertEqual((b['port'], b['rail'], b['gdr']), ('mlx5_ib2:1', None, False))

    def test_optional_version_and_network_selection_cannot_contradict_setup(self):
        messages = ['NCCL version 2.32.7+cuda13.2', 'Assigned NET plugin IB to comm',
                    'Using network IB', _SEND]
        log = sample_log(0, 4, _GPU, None, ['mlx5_ib7:1'], messages)
        self.assertEqual(parse_rank(log)['channels'][0]['transport'], 'ib')
        self.assert_rejected(log.replace('2.32.7', '2.32.6'))
        self.assert_rejected(log.replace('network IB', 'network Socket'))
        self.assert_rejected(log.replace('plugin IB', 'plugin PRIVATE'))

    def test_discovery_capability_and_local_paths_are_not_net_connections(self):
        for devices, messages in [
            ([], []),
            (['mlx5_ib7:1:3'], [_SINGLETON, 'Using network IB',
                              "NET/IB : GPU Direct RDMA Enabled for HCA 0 'mlx5_ib7'"]),
            ([], ['NET/IB : No device found.', 'NET/IB : Using [RO]; OOB eth0:192.0.2.1<0>',
                  'NET/Socket : Using [0]eth0:192.0.2.1<0>', 'Using network Socket']),
            ([], ['NCCL_IB_HCA set by environment to =mlx5_ib7:1:3', 'Channel 00/02 : 0 1 2 3',
                  'Channel 00/0 : 0[0] -> 1[1] via P2P/CUMEM',
                  'Channel 01 : 0[0] -> 1[1] via SHM/direct']),
        ]:
            with self.subTest(messages=messages):
                log = sample_log(0, 4, _GPU, None, devices, messages)
                self.assertEqual(parse_rank(log), dict(rank=0, world=4, gpu=_GPU, comm='0xabc',
                                                       process='worker:100', cuda=0, nvml=0,
                                                       ibPorts={'mlx5_ib7:1'} if devices else set(),
                                                       filter=None, channels=[]))

    def test_socket_and_other_plugins_do_not_borrow_ib_device_numbers(self):
        receive = 'Channel 00/0 : 2[0] -> 0[0] [receive] via NET/IB/0/GDRDMA/flush=C2c'
        for path, transport, gdr in [('Socket/0', 'socket', False), ('IBext_v8/0', 'other', False),
                                     ('AWS Libfabric/0/GDRDMA(PCI)', 'other', True)]:
            with self.subTest(path=path):
                message = _SEND.replace('IB/0/GDRDMA', path)
                log = sample_log(0, 4, _GPU, None, ['mlx5_ib7:1:3'], [message, receive])
                self.assertEqual(parse_rank(log)['channels'], [
                    dict(channel=0, connection=0, sender=0, receiver=2, direction='send', peerNvml=0,
                         transport=transport, port=None, rail=None, gdr=gdr, proxy=None),
                    dict(channel=0, connection=0, sender=2, receiver=0, direction='receive', peerNvml=0,
                         transport='ib', port='mlx5_ib7:1', rail=3, gdr=True, proxy=None),
                ])

    def test_no_ib_mapping_from_filter_probe_or_virtual_name_alone(self):
        for messages in [[], [_SINGLETON], ['NET/IB: [0] mlx5_ib7:uverbs7:1/IB provider=Mlx5']]:
            with self.subTest(messages=messages):
                log = sample_log(0, 4, _GPU, '=mlx5_ib7:1:3', [], messages + [_SEND])
                self.assert_rejected(log)

    def test_rejects_fusion_planes_and_conflicting_virtual_devices(self):
        for record in [
            'TOPO/NET : Made vNic 2',
            ('NET/IB : Made virtual device [2] name=mlx5_ib7+mlx5_ib8 '
             'speed=800000 ndevs=2 rail=3 plane=16385'),
            _SINGLETON.replace('ndevs=1', 'ndevs=2'), _SINGLETON.replace('plane=-1', 'plane=0'),
            _SINGLETON.replace('rail=3', 'rail=-1'), _SINGLETON.replace('ib7', 'ib8'),
            _SINGLETON.replace('[0]', '[1]'),
        ]:
            with self.subTest(record=record):
                log = sample_log(0, 4, _GPU, None, ['mlx5_ib7:1:3'], [record, _SEND])
                self.assert_rejected(log)

    def test_unused_roce_does_not_renumber_ib_or_qualify_as_ib_when_selected(self):
        message = 'NET/IB : Using [0]mlx5_eth0:1/RoCE [1]mlx5_ib7:1/IB ; OOB eth0:192.0.2.1<0>'
        log = sample_log(0, 4, _GPU, None, [], [message, _SEND.replace('IB/0', 'IB/1')])
        channel, = parse_rank(log)['channels']
        self.assertEqual((channel['transport'], channel['port']), ('ib', 'mlx5_ib7:1'))
        other, = parse_rank(log.replace('IB/1', 'IB/0'))['channels']
        self.assertEqual((other['transport'], other['port']), ('roce', None))

    def test_rejects_incomplete_or_ambiguous_numbered_summaries(self):
        log = sample_log(0, 4, _GPU, None, ['mlx5_ib7:1:3'], [_SEND])
        for entries in [
            'mlx5_ib7:1/IB', '[1]mlx5_ib7:1/IB', '[0]mlx5_ib7:1/IB [0]mlx5_ib8:1/IB',
            '[0]mlx5_ib7:1/IB [1]mlx5_ib7:1/IB', '[0]mlx5_ib7+mlx5_ib8:1/IB',
            '[0]mlx5_ib7:1:3:0/IB', '[0]mlx5_ib7:1::1/IB', '[0]mlx5_ib7:1/UNSPECIFIED',
            '[0]mlx5_ib7:0/IB', '[0]mlx5_ib7:1:32768/IB', '[0]mlx5_ib7:1/IB [1]PRIVATE',
        ]:
            with self.subTest(entries=entries):
                self.assert_rejected(log.replace('[0]mlx5_ib7:1:3/IB', entries))

    def test_rejects_missing_or_inconsistent_communicator_and_process(self):
        log = sample_log(0, 4, _GPU, '=mlx5_ib7:1', ['mlx5_ib7:1'], [_SEND])
        setting, summary, _, complete = log.splitlines(keepends=True)
        start = complete.replace('COMPLETE', 'START')
        for bad in [
            '', start, complete + complete, start.replace('0xabc', '0xdef') + log,
            log.replace('worker:100:', 'worker:101:', 1), log.replace('worker:', 'other:', 1),
            setting + log, summary + log, log.replace('rank 0', 'rank 4'),
            log.replace('nranks 4', 'nranks 0'), log.replace('cudaDev 0', 'cudaDev 1'),
            log.replace('commId 0xabc', 'commId PRIVATE'),
            log.replace('busId c00000', 'busId PRIVATE'),
            log.replace('c00000', 'c00200'), log.replace('c00000', 'c00008'),
            log.replace('c00000', '1000000000'), log.replace('COMPLETE', 'COMPLETE PRIVATE'),
        ]:
            with self.subTest(log=bad):
                self.assert_rejected(bad)

    def test_rejects_wrong_direction_endpoint_or_malformed_net_record(self):
        for old, new in [
            ('00/0', '64/0'), ('00/0', '00/2'), ('0[0]', '1[0]'), ('0[0]', '0[1]'),
            ('2[0]', '4[0]'), ('2[0]', '0[0]'), ('[send]', '[receive]'), ('[send]', '[recv]'),
            ('IB/0', 'IB/4'), ('IB/0', 'IB/0(0)'), ('IB/0', 'IB/0(4)'), ('IB/0', 'IB/PRIVATE'),
            ('GDRDMA', 'GDRDMA/PRIVATE'), ('GDRDMA', 'GDRDMA/flush=None'), ('GDRDMA', ''),
        ]:
            with self.subTest(old=old, new=new):
                bad = _SEND.replace(old, new)
                self.assert_rejected(sample_log(0, 4, _GPU, None, ['mlx5_ib7:1'], [bad]))

    def test_conflicting_repeated_connector_is_not_counted_twice(self):
        self.assert_rejected(sample_log(0, 4, _GPU, None, ['mlx5_ib7:1', 'mlx5_ib8:1'],
                                        [_SEND, _SEND.replace('IB/0', 'IB/1')]))

    def test_truncated_second_setup_does_not_yield_a_partial_result(self):
        receive = 'Channel 01/0 : 1[0] -> 0[0] [receive] via NET/IB/0'
        for bad in ['Channel 01/0 : 0[0] -> 1[0] [send] via', receive + '/GDRDMA',
                    receive + '/flush=None', receive + '/GDRDMA/flush=PRIVATE',
                    receive + '(2)', receive + '/GDRDMA/Shared/flush=None']:
            with self.subTest(bad=bad):
                self.assert_rejected(sample_log(0, 4, _GPU, None, ['mlx5_ib7:1'], [_SEND, bad]))
