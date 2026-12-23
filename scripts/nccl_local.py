"""Summarize local send-setup INFO at NCCL's pinned source format, not traffic."""

import re


# NVIDIA/nccl 351f33fd087e0c4d0cfb99f1c61dc13da7996c28:
# src/transport/p2p.cc:410-453, src/transport/shm.cc:87-150.
_INDEX = r'(?:0|[1-9][0-9]{0,9})'
_ENDPOINTS = (rf'(?P<sender>{_INDEX})\[(?P<src>{_INDEX})\] -> '
              rf'(?P<receiver>{_INDEX})\[(?P<dst>{_INDEX})\]')
_P2P = re.compile(
    rf'Channel (?P<channel>[0-9]{{2}})/(?P<connection>[01]) : {_ENDPOINTS} via P2P/'
    rf'(?:(?:CUMEM|MNNVL|IPC)(?:/read|/CE)?|'
    rf'(?P<pointer>direct pointer)(?:/read)?|'
    rf'indirect/(?P<relay>{_INDEX})\[(?P<relay_dev>{_INDEX})\](?:/read)?)'
)
_SHM = re.compile(rf'Channel (?P<channel>[0-9]{{2}}) : {_ENDPOINTS} via SHM/direct')
# Find the first transport token, not substrings in a NET plugin name or another INFO message.
_TRANSPORT = re.compile(r'\s*Channel\b.*?\bvia[ \t]+([a-z0-9_]+)', re.ASCII | re.IGNORECASE)


def local_kind(message):
    token = _TRANSPORT.match(message)
    name = token[1].upper() if token else None
    return name if name in ('P2P', 'SHM') else None


def _valid_index(value):
    return type(value) is int and 0 <= value < 2**31


def _summary(status, p2p=None, shm=None, indirect=None, directions=(), *, reason=None):
    report = dict(status=status, p2p=p2p, shm=shm, indirect=indirect,
                  directions=[list(pair) for pair in sorted(directions)])
    if reason is not None:
        report['reason'] = reason
    return report


def local_setup(messages, nvml_by_rank, *, peers_only=False, channel_sets=None):
    """Count P2P and SHM sender setup records, not connected peers or bytes.

    The init roster is authoritative; owners without payloads may be omitted.
    A bad local record withholds the whole summary. SHM does not print a
    connection index, so repeated SHM lines count as records, not unique
    connectors. The caller owns communicator/attempt and process validation.
    An optional private output collects validated P2P channel IDs by direction;
    these IDs are not included in the public summary.
    """
    if (not isinstance(messages, dict) or not isinstance(nvml_by_rank, dict) or not nvml_by_rank
            or any(not _valid_index(rank) or not _valid_index(nvml) for rank, nvml in nvml_by_rank.items())
            or any(not _valid_index(owner) or owner not in nvml_by_rank or not isinstance(payloads, list)
                   for owner, payloads in messages.items())):
        return _summary('unknown', reason='invalid_local_inputs')
    p2p = shm = indirect = 0
    directions = set()
    connections = set()
    for owner, payloads in messages.items():
        for payload in payloads:
            if not isinstance(payload, str) or '\r' in payload or '\n' in payload:
                return _summary('unknown', reason='invalid_local_inputs')
            transport = local_kind(payload)
            if transport is None:
                continue
            is_p2p = transport == 'P2P'
            record = (_P2P if is_p2p else _SHM).fullmatch(payload)
            if not record or int(record['channel']) >= 64:
                return _summary('unknown', reason='malformed_local_setup')
            if peers_only and is_p2p and record['connection'] != '1':
                continue  # auxiliary collective setup is not a peer direction
            sender, receiver = int(record['sender']), int(record['receiver'])
            if (sender != owner or receiver == sender or int(record['src']) != nvml_by_rank[owner]
                    or nvml_by_rank.get(receiver) != int(record['dst'])):
                return _summary('unknown', reason='contradictory_local_setup')
            if is_p2p:
                if record['pointer']:
                    return _summary('unknown', reason='unsupported_direct_pointer')
                key = (sender, receiver, record['channel'], record['connection'])
                if key in connections:
                    return _summary('unknown', reason='contradictory_local_setup')
                connections.add(key)
                if record['relay'] is not None:
                    relay = int(record['relay'])
                    if relay in (sender, receiver) or nvml_by_rank.get(relay) != int(record['relay_dev']):
                        return _summary('unknown', reason='contradictory_local_setup')
                    indirect += 1
                p2p += 1
            else:
                shm += 1
            directions.add((sender, receiver))
    if not directions:
        if len(nvml_by_rank) == 1:
            return _summary('not_applicable', 0, 0, 0)
        return _summary('unknown')
    if channel_sets is not None:
        for sender, receiver, channel, _ in connections:
            channel_sets.setdefault((sender, receiver), set()).add(int(channel))
    return _summary('observed', p2p, shm, indirect, directions)
