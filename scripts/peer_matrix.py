"""Fixed payloads for the host implementation of nccl-tests alltoallv_perf."""

from nccl_results import PEER_BYTES
from trial_profile import require


PATTERNS = ('local', 'matched', 'rotated')
ITERATIONS = 20
ARGS = f'-b 16M -e 16M -f 4 -d uint8 -a 3 -g 1 -t 1 -c 1 -w 5 -n {ITERATIONS}'.split()
FILE = 'peers.txt'
VARIABLE = 'NCCL_TESTS_ALLTOALLV_MATRIX_FILE'


def peer_ranks(pattern, world):
    # Keep one communicator. A per-pair split would remove the other local
    # ranks that NCCL can select as send proxies. Only the destinations vary.
    allowed = (2, 4, 8) if pattern == 'local' else (4, 8, 16)
    require(pattern in PATTERNS and world in allowed, 'unsupported_peer_layout')
    width = world // 2
    shift = int(pattern == 'rotated')
    return [width + (r + shift) % width for r in range(width)] + [(r - shift) % width for r in range(width)]


def matrix(pattern, world):
    rows = []
    for peer in peer_ranks(pattern, world):
        row = ['0'] * world
        row[peer] = str(PEER_BYTES)
        rows.append(' '.join(row) + '\n')
    return ''.join(rows).encode('ascii')


def check_rank(pattern, *, world_size, local_size, global_rank, local_rank):
    expected_size = world_size if pattern == 'local' else world_size // 2
    require(local_size == expected_size and local_rank == global_rank % local_size,
            'unsupported_peer_layout')


def geometry(logs):
    declarations = {log.get('p2pGeometry') for log in logs.values()}
    return declarations.pop() if len(declarations) == 1 else None


def _complete_stripes(channels, expected, geometry):
    total, per_peer = geometry
    # NCCL device.h:256-258 maps part to (base + part) modulo total. The
    # rank roster alone does not attest to NCCL's topology-dependent base.
    return channels.keys() == expected and all(
        len(stripe) == per_peer and all(0 <= channel < total for channel in stripe)
        and (per_peer == total or sum((channel - 1) % total not in stripe for channel in stripe) == 1)
        for stripe in channels.values())


def check_setup(pattern, peers, workers, edges, relays, reasons, geometry, local_channels):
    expected = set(enumerate(peers))
    if geometry is None:
        reasons.add('unverified_peer_channel_geometry')
    if pattern == 'local':
        local = workers[0]['localTransport']
        # SHM setup does not identify the connection index at this pin.
        if local['status'] != 'observed' or local['shm'] or set(map(tuple, local['directions'])) != expected:
            reasons.add('unverified_local_peers')
        elif geometry is not None and not _complete_stripes(local_channels, expected, geometry):
            reasons.add('unverified_local_peers')
        return
    # The pinned P2P preconnect uses connection 1 (NCCL group.cc:222).
    # Do not credit a ring, extra connector or half of a direction.
    if (not edges or any(connection != 1 for _, connection, _, _ in edges)
            or {(src, dst) for _, _, src, dst in edges} != expected):
        reasons.add('unverified_network_peers')
        return
    if geometry is not None:
        channels = {}
        for channel, _, src, dst in edges:
            channels.setdefault((src, dst), set()).add(channel)
        if not _complete_stripes(channels, expected, geometry):
            reasons.add('unverified_network_peers')
    if relays:
        # A resolved send via a local GPU is an outcome of this test, never
        # permission to treat it as a direct connector in another comparison.
        reasons.discard('proxy_path')
    # Check a conservative floor, not an estimate of bandwidth. Count each
    # port once in each direction, including sends on behalf of a peer GPU.
    minimum = len(peers) // 2 * ITERATIONS * PEER_BYTES
    for worker in workers:
        volume = {'minimumBytesEachWay': minimum}
        for key, direction in (('txBytes', 'send'), ('rxBytes', 'receive')):
            values = [p[key] for p in worker['ports']
                      if p[direction] or (direction == 'send' and p.get('relaySend'))]
            if not values or None in values:
                volume[key] = None
                reasons.add('invalid_counter_interval')
            else:
                volume[key] = sum(values)
                if volume[key] < minimum:
                    reasons.add('insufficient_peer_volume')
        worker['peerVolume'] = volume


def comparison(rotated, matched):
    # A different destination is the experiment. Do not compare like-keyed
    # connectors or convert a sparse matrix into dense collective bandwidth.
    reasons = sorted(set(rotated['reasons']) | set(matched['reasons']))
    if not reasons and rotated['peerChannels'] != matched['peerChannels']:
        reasons = ['changed_peer_channels']
    rows = []
    if not reasons:
        a, b = rotated['rows'][0]['timeUs'], matched['rows'][0]['timeUs']
        rows.append(dict(bytes=PEER_BYTES, rotatedTimeUs=a, matchedTimeUs=b,
                         timeChangePct=round(100 * (b / a - 1), 3)))
    return dict(kind='peer_matrix_pair', status='diagnostic_only' if reasons else 'observed',
                reasons=reasons, rows=rows, control=rotated['channels'], candidate=matched['channels'],
                controlFindings=rotated['pathFindings'], candidateFindings=matched['pathFindings'])
