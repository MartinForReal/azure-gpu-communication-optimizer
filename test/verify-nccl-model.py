"""Synthetic NDv5 paths and one host's NCCL ring search, not a hardware benchmark.

Model the XML after discovery, not IB parsing, postset, peers or traffic. Assume
SM90, GDR-capable devices and working P2P. The ring and PXN cases use
synthetic NVLinks.
"""

from copy import deepcopy
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]
# Synthetic zero-based ranks and HCA slots, independent of XML order and wiring.
PAIRS = tuple((f'{domain:04x}:00:00.0', f'{0x101 + slot:04x}:00:00.0')
              for slot, domain in enumerate((1, 2, 3, 8, 9, 10, 11, 12)))
SLOTS = tuple(range(len(PAIRS)))
SWAPPED = (0, 1, 2, 3, 4, 5, 7, 6)
# ncclTopoGetSystemFromXml expects populated rail/plane attributes. For
# untagged devices model NCCL's bit-16 placeholders: eight distinct GUIDs,
# one port per NIC, one implicit plane. These are not observed fabric IDs.
IMPLICIT = 1 << 16
IMPLICIT_RAILS = tuple(IMPLICIT | dev for dev in SLOTS)


def topology(*, rings=False, devs=SLOTS):
    tree = ET.parse(ROOT / 'profiles/ndv5-topo.xml')
    endpoints = tree.findall('cpu/pci/pci')
    by_bdf = {pci.get('busid'): pci for pci in endpoints}
    if len(endpoints) != 2 * len(PAIRS) or by_bdf.keys() != {bdf for pair in PAIRS for bdf in pair}:
        raise RuntimeError('expected the 16 distinct NDv5 endpoint BDFs')
    for index, (gpu_bdf, nic_bdf) in enumerate(PAIRS):
        gpu, nic = by_bdf[gpu_bdf], by_bdf[nic_bdf]
        if gpu.get('class') != '0x030200' or nic.get('class') != '0x020700':
            raise RuntimeError(f'wrong PCI class in slot {index}')
        endpoint = ET.SubElement(gpu, 'gpu', rank=str(index), dev=str(index), sm='90', gdr='1')
        if rings:
            # 18 synthetic links per GPU to one shared NVSwitch.
            ET.SubElement(endpoint, 'nvlink', count='18', tclass='0x068000')
        dev = devs[index]
        ET.SubElement(ET.SubElement(nic, 'nic'), 'net', dev=str(dev), name=f'ib{dev}',
                      speed='400000', port='1', gdr='1', guid=str(index + 1),
                      rail=str(IMPLICIT_RAILS[dev]), plane=str(IMPLICIT))
    return tree


def check_paths(rows, devs=SLOTS, *, flat=False, disabled=None):
    # The channel-zero tie breaker can vary with discovery order. Check GDR in
    # both directions for every tied NET, including the disabled one itself.
    for rank, row in zip(SLOTS, sorted(rows), strict=True):
        gpu, selected, path, *nearest = row.split()
        if flat or rank == disabled:
            start = rank // 4 * 4
            candidates = devs[start:start + 4]
            kind, modes = 'PHB', '0:0'
        else:
            candidates = (devs[rank],)
            kind, modes = 'PIX', '1:1'
        expected = sorted(f'{dev}:{modes}' for dev in candidates)
        if (int(gpu) != rank or int(selected) not in candidates or path != kind
                or sorted(nearest) != expected):
            raise RuntimeError(f'rank {rank}: expected {kind} {expected}; got {row!r}')


def ring_paths(rows, policy, rails):
    # Strict policy constrains the rail, not necessarily the device.
    one_per_rail = len(set(rails)) == len(SLOTS)
    channels = []
    for row in rows:
        cross, rail, plane, first, *ranks, last = map(int, row.split())
        if (cross != policy or tuple(sorted(ranks)) != SLOTS or first != ranks[0]
                or last != (first if policy == 0 and one_per_rail else ranks[-1])):
            raise RuntimeError(f'invalid CROSS_NIC={policy} channel: {row!r}')
        # Check the inputs as parsed by NCCL; compare only rank/NET sequences.
        if (rail, plane) != (rails[first], IMPLICIT):
            raise RuntimeError(f'NET {first}: unexpected native rail/plane {rail}/{plane}')
        channels.append((first, *ranks, last))
    # For this fixture every NET appears exactly once at each end. With 2,
    # consecutive channels run in opposite directions between distinct NETs.
    if any(tuple(sorted(c[end] for c in channels)) != SLOTS for end in (0, -1)):
        raise RuntimeError(f'expected all eight NETs at both ends: {channels}')
    if policy == 2 and any(a != b[::-1] for a, b in zip(channels[::2], channels[1::2])):
        raise RuntimeError(f'expected four reciprocal channel pairs: {channels}')
    return channels


def check_pairing(base, observe):
    observed = {'PIX': 0, 'PHB': 0}
    for cpu in base.findall('cpu'):
        bdfs = {endpoint.attrib['busid'] for endpoint in cpu.findall('pci/pci')}
        group = [slot for slot in SLOTS if set(PAIRS[slot]) <= bdfs]
        if len(group) != 4:
            raise RuntimeError('expected four reference pairs within each XML CPU group')
        # Hold each HCA fixed while changing only the GPU. Using each HCA in
        # turn tests both directions of every same-CPU crossover.
        for net in group:
            for gpu in [net] + [slot for slot in group if slot != net]:
                tree = deepcopy(base)
                keep = {PAIRS[gpu][0], PAIRS[net][1]}
                for bridge in tree.findall('cpu/pci'):
                    for endpoint in bridge.findall('pci'):
                        if endpoint.attrib['busid'] not in keep:
                            bridge.remove(endpoint)
                # Rank 0 is the only modeled local participant; the remote
                # rank of the two-node job is not modeled. Preserve device IDs.
                tree.find('.//gpu').set('rank', '0')
                kind, modes = ('PIX', '1:1') if gpu == net else ('PHB', '0:0')
                expected = f'0 {gpu} {net} {kind} {modes}'
                rows = observe(tree, 'pairing')
                if rows != [expected]:
                    raise RuntimeError(f'GPU {gpu}, fixed NET {net}: expected {expected!r}; got {rows!r}')
                observed[kind] += 1
    if observed != {'PIX': 8, 'PHB': 24}:
        raise RuntimeError(f'incomplete pairing crossover: {observed}')
    print(f"PASS: fixed NET, one local GPU: {observed['PIX']}/8 paired PIX (send/receive GDR enabled); "
          f"{observed['PHB']}/24 ordered same-CPU non-local PHB (both disabled)")


def check_pxn_ring(rows, case, net_dev, order, send_by_rank):
    # Pin this fixture's two channels, not a general NCCL ordering rule.
    entry, exit_rank = order
    proxy, gdr = send_by_rank[exit_rank]
    expected = [f'{channel} {entry} {exit_rank} {net_dev} {net_dev} {proxy} {gdr}'
                for channel in range(2)]
    if rows != expected:
        raise RuntimeError(f'{case}: host ring expected {expected!r}; got {rows!r}')
    print(f'PASS: host ring, {case}, NET {net_dev} at both ends: {len(rows)}x '
          f'entry {entry}, exit {exit_rank}, proxy {proxy}, send GDR {gdr}')


def check_pxn(base, observe):
    # Keep both GPUs and their identities fixed. Expose one HCA per fixture,
    # taking turns exposing the port on each GPU's bridge in the same XML CPU.
    # Deliberately separate rank, GPU ordinal, NET device and array indexes.
    gpus = ((1, 11, 6), (3, 4, 2))  # reference slot, rank, GPU ordinal
    net_dev = 23
    for (paired, local_rank, local_dev), (_, other_rank, other_dev) in (gpus, gpus[::-1]):
        tree = deepcopy(base)
        keep = {PAIRS[slot][0] for slot, _, _ in gpus} | {PAIRS[paired][1]}
        for cpu in tree.findall('cpu'):
            for bridge in cpu.findall('pci'):
                for endpoint in bridge.findall('pci'):
                    if endpoint.attrib['busid'] not in keep:
                        bridge.remove(endpoint)
                if not bridge.findall('pci'):
                    cpu.remove(bridge)
            if not cpu.findall('pci'):
                tree.getroot().remove(cpu)
        for slot, rank, dev in gpus:
            gpu = tree.find(f".//pci[@busid='{PAIRS[slot][0]}']/gpu")
            gpu.set('rank', str(rank))
            gpu.set('dev', str(dev))
        tree.find('.//net').attrib.update(dev=str(net_dev), name=f'ib{net_dev}',
                                         guid='1', rail=str(IMPLICIT | net_dev))
        no_nvlink = deepcopy(tree)
        for gpu in no_nvlink.iter('gpu'):
            gpu.remove(gpu.find('nvlink'))

        # rank GPU-dev NET-dev GPU->NET NET->GPU intermediate-send-rank send-GDR
        direct = f'{local_rank} {local_dev} {net_dev} PIX PIX {local_rank} 1'
        relay = f'{other_rank} {other_dev} {net_dev} PXN PHB {local_rank} 1'
        unrelayed = f'{other_rank} {other_dev} {net_dev} PHB PHB {other_rank} 0'
        paired_first = (local_rank, other_rank)
        for label, fixture, disable_pxn, relayed, order in (
            ('default with NVLink', tree, False, True, paired_first),
            ('NCCL_PXN_DISABLE=1', tree, True, False, paired_first),
            # Removing NVLink changes more than PXN eligibility. Here it
            # keeps 11 -> 4 regardless of which rank is paired with the NET.
            ('default without NVLink', no_nvlink, False, False, (11, 4)),
        ):
            rows = observe(fixture, 'pxn', disable_pxn=disable_pxn)
            expected = sorted((direct, relay if relayed else unrelayed))
            case = f'PXN, paired rank {local_rank}, {label}'
            if sorted(rows) != expected:
                raise RuntimeError(f'{case}: expected {expected!r}; got {rows!r}')
            print(f'PASS: {case}: {"; ".join(sorted(rows))}')
            send_by_rank = {local_rank: (local_rank, 1),
                            other_rank: (local_rank, 1) if relayed else (other_rank, 0)}
            check_pxn_ring(observe(fixture, 'pxn-ring', disable_pxn=disable_pxn), case,
                           net_dev, order, send_by_rank)


def check_peer_order(observe):
    # The peer uses NVML device r for peer position r. Vary the local rank
    # assignment, not the devices. NET ids deliberately run the other way.
    net_ids = SLOTS[::-1]
    # Expected: selected relays, NETs outside the peer slot, GDR-eligible sends.
    for ranks, disabled, cross_nic, expected in [
            (SLOTS, False, 2, (0, 0, 8)), (SWAPPED, False, 2, (2, 0, 8)),
            (SWAPPED, True, 2, (0, 2, 8)), (SLOTS, True, 2, (0, 0, 8)),
            (SWAPPED, True, 0, (0, 0, 6)), (SLOTS, True, 0, (0, 0, 8))]:
        tree = topology(rings=True, devs=net_ids)
        for gpu in tree.iter('gpu'):
            gpu.set('rank', str(ranks[int(gpu.get('dev'))]))
        rows = observe(tree, 'peer', str(cross_nic), disable_pxn=disabled)
        relays, different, eligible, seen = 0, 0, 0, set()
        for row in rows:
            rank, slot, send, proxy, receive, gdr = map(int, row.split())
            if (slot not in SLOTS or rank != ranks[slot] or rank in seen or receive != net_ids[slot]
                    or send not in net_ids or proxy != (rank if disabled else ranks[net_ids.index(send)])
                    or gdr not in (0, 1) or bool(gdr) != (net_ids.index(send) == ranks.index(proxy))):
                raise RuntimeError(f'unexpected peer path: {row}')
            seen.add(rank)
            relays += proxy != rank
            different += net_ids.index(send) != rank
            eligible += gdr
        if len(seen) != 8 or (relays, different, eligible) != expected:
            raise RuntimeError(f'unexpected peer selection: {rows}')
        print(f'PASS: {"aligned" if ranks == SLOTS else "swapped"} peer order, '
              f'CROSS_NIC={cross_nic}, PXN {"disabled" if disabled else "default"}: {relays}/8 relays, '
              f'{different}/8 sender ports outside the peer slot, {eligible}/8 GDR eligible')


def check(exe, tmp):
    def observe(tree, *args, disable_pxn=False):
        model = tmp / 'system.xml'
        tree.write(model)
        # NCCL caches parameters per process. Never inherit a host override.
        env = {'NCCL_PXN_DISABLE': '1'} if disable_pxn else {}
        report = subprocess.check_output([exe, model, *args], env=env, text=True, timeout=10)
        return report.splitlines()

    for devs in (SLOTS, SWAPPED):
        check_paths(observe(topology(devs=devs)), devs)
    flat = topology()
    for cpu in flat.findall('cpu'):
        for bridge in cpu.findall('pci'):
            cpu.remove(bridge)
            cpu.extend(bridge.findall('pci'))
    check_paths(observe(flat), flat=True)
    disabled = topology()
    disabled.find(".//net[@dev='3']").set('gdr', '0')
    check_paths(observe(disabled), disabled=3)
    print('PASS: 8 unique PIX pairs (also with NETs 6/7 swapped); 4 same-NUMA PHB ties per GPU '
          'when flat; disabling NET 3 GDR leaves 7 PIX pairs')

    # Unlike the enumeration control, change ONLY rail IDs, not NETs or plane.
    base = topology(rings=True)
    explicit = deepcopy(base)
    for net in explicit.iter('net'):
        net.set('rail', str(SWAPPED[int(net.attrib['dev'])]))

    default = ring_paths(observe(base, 'ring'), 2, IMPLICIT_RAILS)
    for policy in (2, 0):
        rings = ring_paths(observe(base, 'ring', str(policy)), policy, IMPLICIT_RAILS)
        if policy == 2 and rings != default:
            raise RuntimeError('unset CROSS_NIC differs from explicit 2')
        tagged = ring_paths(observe(explicit, 'ring', str(policy)), policy, SWAPPED)
        if tagged != rings:
            raise RuntimeError(f'rail IDs changed local CROSS_NIC={policy} rank/NET sequences')
        different = sum(c[0] != c[-1] for c in rings)
        print(f'PASS: CROSS_NIC={policy}: {different}/{len(rings)} local channels use distinct '
              'endpoint NETs; rank/NET sequences unchanged by explicit rail IDs')

    # Sensitivity control outside the planner: deliberately give every NIC
    # the same explicit rail. This changes membership, not just the numbering.
    shared = deepcopy(base)
    for net in shared.iter('net'):
        net.set('rail', '0')
    grouped = ring_paths(observe(shared, 'ring', '0'), 0, (0,) * 8)
    if not all(c[0] != c[-1] for c in grouped):
        raise RuntimeError('expected distinct NETs on the same synthetic rail')
    print('PASS: changing group membership changed strict search on all eight channels')

    check_pairing(topology(), observe)
    check_peer_order(observe)
    check_pxn(base, observe)


if __name__ == '__main__':
    with TemporaryDirectory() as temp:
        check(Path(sys.argv[1]).resolve(), Path(temp))
