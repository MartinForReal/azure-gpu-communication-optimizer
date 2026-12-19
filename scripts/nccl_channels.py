"""Read channel setup evidence from one NCCL 2.32.7-1 rank's INFO log.

Formats: NVIDIA/nccl 351f33fd087e0c4d0cfb99f1c61dc13da7996c28. This reports
connector setup, not traffic, and cannot attest to the loaded binary or XML.
"""

import re


NCCL_VERSION = '2.32.7'


# src/debug.cc:358-393 samples the logging thread's CUDA device. Proxy threads
# log before cudaSetDevice (src/proxy.cc:959-960,1798-1800). Only host:PID is
# process-wide; the communicator supplies the rank and NVML index.
_INFO = re.compile(r'(?:\[[^]]+\] )?([^:\s]+:\d+):\d+ \[(-1|\d+)\] NCCL INFO (.*)', re.ASCII)
_VERSION = re.compile('NCCL version ' + re.escape(NCCL_VERSION) + r'(?:-1)?(?:\+cuda\d+\.\d+)?', re.ASCII)
# src/init.cc:2244,2310-2312,2352-2353
_INIT = re.compile(
    r'(?:\[Rank (?P<tag>\d+)\] )?(?P<identity>ncclCommInit(?:Rank(?:Config|Scalable)?|All) '
    r'comm 0x[0-9a-fA-F]{1,16} rank (?P<rank>\d+) nranks (?P<world>\d+) '
    r'cudaDev (?P<cuda>\d+) nvmlDev (?P<nvml>\d+) busId (?P<bus>[0-9a-fA-F]{1,9}) '
    r'commId (?P<comm>0x[0-9a-fA-F]{1,16})) - Init (?P<phase>START|COMPLETE)', re.ASCII)

# src/transport/net_ib/init.cc:276-278,638-678. Keep discovery indexes, even for RoCE.
_DEVICE = re.compile(r'\[(\d+)\]([A-Za-z0-9_.-]+):([1-9]\d*)(?::(\d+))?/(IB|RoCE)', re.ASCII)
_VIRTUAL = re.compile(r'NET/IB : Made virtual device \[(\d+)\] name=([A-Za-z0-9_.-]+) '
                      r'speed=\d+ ndevs=1 rail=(-1|\d+) plane=-1', re.ASCII)

# src/transport/net.cc:322-330,342-352,395-398. The optional number in
# parentheses is the sending proxy rank, not part of the device ID.
_CHANNEL = re.compile(
    r'Channel (?P<channel>\d{2})/(?P<connection>[01]) : '
    r'(?P<sender>\d+)\[(?P<src>\d+)\] -> (?P<receiver>\d+)\[(?P<dst>\d+)\] '
    r'\[(?P<direction>send|receive)\] via NET/(?P<net>[\w.+-]+(?: [\w.+-]+)*)/'
    r'(?P<device>\d+)(?:\((?P<proxy>\d+)\))?(?P<gdr>/GDRDMA(?:\(PCI\))?)?'
    r'(?P<shared>/Shared)?(?:/flush=(?P<flush>None|Always|C2c|Unknown))?', re.ASCII)


def _number(digits, maximum=2**31 - 1):
    # Only ASCII decimal captures; don't pass unbounded log contents to int().
    if len(digits) <= 10:
        value = int(digits)
        if value <= maximum:
            return value
    raise ValueError('NCCL index out of range')


def _gpu(bus):
    # src/misc/utils.cc:27-46 packs dddd:bb:ss.f as hex without separators.
    bdf = bus.lower().zfill(9)
    if bdf[6] not in '01' or bdf[8] not in '01234567':
        raise ValueError('invalid GPU PCI address')
    return f'{bdf[:4]}:{bdf[4:6]}:{bdf[6:8]}.{bdf[8]}'


def _ib_ports(summary, virtual):
    # The sorted Using IDs get singleton vDevs first. Later topology fusion
    # adds IDs (src/graph/topo.cc:1394-1413,1858-1882). Never index the HCA
    # filter, the pre-sort verbs probe, or the adapter's numeric suffix.
    entries, separator, oob = summary.partition(';')
    if separator and not re.fullmatch(r' OOB \S+', oob):
        raise ValueError('malformed IB summary')
    tokens = entries.split()
    if tokens[-1:] == ['[RO]']:
        tokens.pop()
    # net_ib/common.h:119-120,131: 32 native IDs and signed 16-bit rail IDs.
    ports = {}
    names = set()
    for token in tokens:
        device = _DEVICE.fullmatch(token)
        if not device:
            raise ValueError('unsupported IB device')
        index, name, port, rail, link = device.groups()
        index = _number(index, 31)
        if index in ports or name in names:
            raise ValueError('ambiguous IB device')
        names.add(name)
        ports[index] = (name, _number(port, 255), None if rail is None else _number(rail, 32767), link)

    # Made records omit the physical port: they can corroborate but cannot
    # supply a missing name:port. Reject merged or contradictory evidence.
    seen = set()
    for line in virtual:
        # topo.cc skips size one before emitting this distinct success line.
        if line.startswith('TOPO/NET : Made vNic'):
            raise ValueError('fused network devices')
        made = _VIRTUAL.fullmatch(line)
        if not made:
            raise ValueError('merged or unsupported virtual device')
        index, name, rail = made.groups()
        index = _number(index, 31)
        if index in seen or index not in ports:
            raise ValueError('ambiguous virtual device')
        seen.add(index)
        expected, _, tag, _ = ports[index]
        rail = None if rail == '-1' else _number(rail, 32767)
        if name != expected or rail != tag:
            raise ValueError('inconsistent virtual device')
    return ports


def rail_groups(text, adapters, tagged):
    """Return the equivalence classes in requested order, not the numeric labels.

    src/graph/topo.cc:1776-1825 logs both the graph ID and the plugin input.
    Missing, contradictory or unsupported records are not distinct rails.
    """
    found = {}
    for line in text.splitlines():
        _, marker, details = line.partition('NCCL INFO ncclTopoPopulateNics : Filled ')
        if not marker or details.split(' ', 1)[0] not in adapters:
            continue
        match = re.fullmatch(r'(\S+) in topo with pciPath=\S+ net=1 gin=\S+ rma=\S+ keep=\S+ coll=\S+ '
                             r'rail=([0-9]{1,6}) \((-1|[0-9]{1,5})\) plane=65536 \(-1\)', details)
        if not match:
            return None
        name, effective, supplied = match.groups()
        value = int(effective)
        if tagged:
            if value != adapters.index(name) or int(supplied) != value:
                return None
        elif supplied != '-1' or not 65536 <= value < 131072:
            return None
        if found.setdefault(name, value) != value:
            return None
    if not adapters or len(found) != len(adapters):
        return None
    ids = [found[name] for name in adapters]
    return tuple(ids.index(value) for value in ids)


def connector_key(channel):
    return (channel['channel'], channel['connection'], channel['sender'], channel['receiver'])


def _channel(record, rank, world, nvml, ports):
    sender = _number(record['sender'], world - 1)
    receiver = _number(record['receiver'], world - 1)
    src, dst = _number(record['src']), _number(record['dst'])
    sending = record['direction'] == 'send'
    local = (sender, src) if sending else (receiver, dst)
    if sender == receiver or local != (rank, nvml):
        raise ValueError('inconsistent channel endpoint')
    proxy = _number(record['proxy'], world - 1) if record['proxy'] else None
    if proxy is not None and (not sending or proxy == sender):
        raise ValueError('invalid channel proxy')
    # net.cc:301-303,361-363,395-398: a GDR receive always logs its flush
    # mode, and connection zero never uses shared buffers.
    gdr = bool(record['gdr'])
    if bool(record['flush']) != (gdr and not sending):
        raise ValueError('invalid channel flush')
    if record['shared'] and record['connection'] == '0':
        raise ValueError('invalid shared connection')

    index = _number(record['device'])
    transport = {'IB': 'ib', 'Socket': 'socket'}.get(record['net'], 'other')
    port = rail = None
    if transport == 'ib':
        if index not in ports:
            raise ValueError('unmapped IB channel')
        name, number, tag, link = ports[index]
        if link == 'IB':
            port, rail = f'{name}:{number}', tag
        else:
            transport = 'roce'
    # src/include/device.h:80,210: 64 channels and two connection indices.
    return dict(channel=_number(record['channel'], 63), connection=int(record['connection']),
                sender=sender, receiver=receiver, direction=record['direction'],
                peerNvml=dst if sending else src,
                transport=transport, port=port, rail=rail, gdr=gdr, proxy=proxy)


def _messages(text):
    if not isinstance(text, str):
        raise ValueError('expected NCCL log text')
    owner = None
    for line in text.splitlines():
        info = _INFO.fullmatch(line)
        if not info:
            if 'NCCL INFO' in line or 'via NET/' in line or ' - Init ' in line:
                raise ValueError('malformed NCCL INFO record')
            continue
        process, cuda, message = info.groups()
        if owner is not None and owner != process:
            raise ValueError('multiple NCCL processes')
        owner = process
        if message.startswith('NCCL version ') and not _VERSION.fullmatch(message):
            raise ValueError('unsupported NCCL version')
        yield process, cuda, message


def parse_rank(text: str) -> dict:
    """Return one rank's identity, optional HCA setting and NET records in log order.

    A complete Init is required. Discovery and local channels alone are not
    NET evidence. Invalid or ambiguous evidence raises a log-free ValueError.
    """
    start = init = hca_filter = summary = None
    virtual = []
    selected = set()
    records = []
    for owner, cuda, message in _messages(text):
        if ' - Init ' in message:
            match = _INIT.fullmatch(message)
            if (not match or init or match['cuda'] != cuda
                    or match['tag'] not in (None, match['rank'])
                    or (start and start != match['identity'])):
                raise ValueError('invalid or ambiguous Init')
            if match['phase'] == 'START':
                if start:
                    raise ValueError('multiple Init starts')
                start = match['identity']
            else:
                init = match
                process = owner
        elif message.startswith('NCCL_IB_HCA set by environment to '):
            # Generic ENV traces aren't the native plugin's once-only read
            # (src/transport/net_ib/init.cc:464-465).
            continue
        elif message.startswith('NCCL_IB_HCA '):
            setting = re.fullmatch(r'NCCL_IB_HCA set to (\S+)', message)
            if not setting or hca_filter is not None:
                raise ValueError('invalid or ambiguous HCA setting')
            hca_filter = setting[1]
        elif message.startswith('NET/IB : Using'):
            if summary is not None:
                raise ValueError('multiple IB summaries')
            summary = message.removeprefix('NET/IB : Using')
        elif message.startswith(('NET/IB : Made virtual device', 'TOPO/NET : Made vNic')):
            virtual.append(message)
        elif message.startswith('Using network '):
            selected.add(message.removeprefix('Using network '))
        elif message.startswith('Assigned NET plugin '):
            selected.add(message.removeprefix('Assigned NET plugin ').removesuffix(' to comm'))
        elif message.startswith('Channel ') or 'via NET/' in message:
            # Ring lists and local P2P/SHM setups have no NET endpoint.
            if 'NET' not in message and ('->' not in message or ' via P2P/' in message
                                         or ' via SHM/' in message):
                continue
            match = _CHANNEL.fullmatch(message)
            if not match:
                raise ValueError('malformed NET channel')
            records.append(match)

    if not init:
        raise ValueError('missing Init COMPLETE')
    # src/init.cc:559 and src/plugin/net.cc:249 name the selected network,
    # not a connection. Never synthesize a channel from those messages.
    if len(selected) > 1 or (selected and any(r['net'] not in selected for r in records)):
        raise ValueError('inconsistent network selection')
    world = _number(init['world'])
    rank = _number(init['rank'], world - 1)
    nvml = _number(init['nvml'])
    ports = _ib_ports(summary or '', virtual) if any(r['net'] == 'IB' for r in records) else {}
    channels = []
    seen = set()
    for record in records:
        channel = _channel(record, rank, world, nvml, ports)
        key = connector_key(channel)
        if key in seen:
            raise ValueError('duplicate NET channel')
        seen.add(key)
        channels.append(channel)
    return dict(rank=rank, world=world, gpu=_gpu(init['bus']), comm=init['comm'],
                process=process, cuda=_number(init['cuda']), nvml=_number(init['nvml']),
                filter=hca_filter, channels=channels)
