"""Build an advisory HCA filter for an already verified NDv5 trial."""

import re


_BDF = re.compile(r'[0-9a-f]{4}:[0-9a-f]{2}:[01][0-9a-f]\.[0-7]')
_RAIL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')
# Keep exact names short and exclude NCCL delimiters and shell metacharacters.
_HCA = re.compile(r'[A-Za-z][A-Za-z0-9_.-]{0,14}')
_MAX_RAILS = 8  # One rail per GPU/NIC pair on the verified NDv5 profile.


def _unique_labels(values, pattern):
    return (isinstance(values, list) and bool(values)
            and all(isinstance(value, str) and pattern.fullmatch(value) for value in values)
            and len(set(values)) == len(values))


def valid_rails(rails):
    return (_unique_labels(rails, _RAIL) and len(rails) <= _MAX_RAILS
            and not set(rails).intersection({'unknown', 'none', 'null'}))


def _valid_grant_pcis(values, kind, devices):
    return (_unique_labels(values, _BDF)
            and all(pci in devices and devices[pci]['kind'] == kind for pci in values))


def valid_grant(grant, devices):
    return (isinstance(grant, dict) and grant.get('hcaFilterUnset') is True
            and grant.get('hostNamesVerified') is True
            and _valid_grant_pcis(grant.get('gpuPCI'), 'gpu', devices)
            and _valid_grant_pcis(grant.get('nicPCI'), 'ib', devices))


def _inventory_groups(devices):
    if not isinstance(devices, dict) or not devices:
        return None
    groups = {}
    for pci, device in devices.items():
        if not isinstance(pci, str) or not _BDF.fullmatch(pci) or not isinstance(device, dict):
            return None
        kind, group = device.get('kind'), device.get('localityGroup')
        if kind not in ('gpu', 'ib') or not isinstance(group, str) or not group:
            return None
        groups.setdefault(group, {'gpu': [], 'ib': []})[kind].append(pci)
    return groups


def _withheld(reason):
    return {'status': 'withheld', 'reason': reason}


def attested_nccl_settings(grant):
    # Conservative allowlist: inspect the library loaded in each worker, not the image tag.
    runtime = grant.get('nccl')
    if not isinstance(runtime, dict):
        return None
    version, cross_nic = runtime.get('version'), runtime.get('crossNic')
    if (version not in ('2.32.3', '2.32.6', '2.32.7') or runtime.get('net') != 'built-in-ib'
            or runtime.get('loadedBuildVerified') is not True or runtime.get('xmlTagsAbsent') is not True
            or runtime.get('unmerged') is not True or runtime.get('singlePlaneVerified') is not True
            or type(cross_nic) is not int or cross_nic not in (0, 2)):
        return None
    return version, cross_nic


def trial_plan(workers, rails, *, tag_rails=False, require_reduction=False):
    """Return filters in worker order, or one static withholding reason.

    The caller must first verify complete, current NDv5 inventory against the
    reference and trust the matching leaf evidence for every requested rail.
    The grants attest to the workload's allocation, visible host adapter
    names, and unset NCCL_IB_HCA. A filter limits NCCL's eligible ports; it
    does not bind ranks to ports or establish effective transport.
    """
    if (not isinstance(workers, list) or not workers or not valid_rails(rails)
            or (tag_rails and require_reduction)):
        return _withheld('invalid_request')
    required_rails = set(rails)
    plans = []
    narrows_grant = False
    rail_mode = None
    gpu_count = None
    for worker in workers:
        if not isinstance(worker, dict):
            return _withheld('invalid_request')
        report = worker.get('pciMap')
        if (not isinstance(report, dict) or report.get('source') != 'guest+profile'
                or report.get('profileMatched') is not True
                or report.get('incompletePorts', False) is not False):
            return _withheld('invalid_inventory')
        devices = report.get('devices')
        groups = _inventory_groups(devices)
        if groups is None:
            return _withheld('invalid_inventory')
        grant = worker.get('grant')
        if not valid_grant(grant, devices):
            return _withheld('invalid_grant')
        if tag_rails:
            mode = attested_nccl_settings(grant)
            if not mode or len(rails) < 2 or (rail_mode and rail_mode != mode):
                return _withheld('unverified_nccl_rail_support')
            rail_mode = mode
        if gpu_count is not None and gpu_count != len(grant['gpuPCI']):
            return _withheld('gpu_count_mismatch')
        gpu_count = len(grant['gpuPCI'])
        granted_nics = set(grant['nicPCI'])
        names = {}
        selected = set()
        for gpu in grant['gpuPCI']:
            group = groups[devices[gpu]['localityGroup']]
            if len(group['gpu']) != 1 or len(group['ib']) != 1 or group['ib'][0] not in granted_nics:
                return _withheld('unverified_local_path')
            selected.add(group['ib'][0])
            ports = devices[group['ib'][0]].get('ports')
            if not isinstance(ports, list) or len(ports) != 1 or not isinstance(ports[0], dict):
                return _withheld('unverified_local_path')
            port = ports[0]
            if (port.get('layer') != 'InfiniBand' or port.get('state') != '4: ACTIVE'
                    or type(port.get('number')) is not int or port['number'] != 1):
                return _withheld('unverified_local_path')
            rail = port.get('rail')
            if not isinstance(rail, str) or rail not in required_rails or rail in names:
                return _withheld('rail_set_mismatch')
            adapter = port.get('adapter')
            if not isinstance(adapter, str) or not _HCA.fullmatch(adapter) or adapter in names.values():
                return _withheld('unsafe_hca')
            names[rail] = adapter
        if names.keys() != required_rails:
            return _withheld('rail_set_mismatch')
        extra_nics = granted_nics - selected if require_reduction else ()
        for pci in extra_nics:
            ports = devices[pci].get('ports')
            if (isinstance(ports, list) and len(ports) == 1 and isinstance(ports[0], dict)
                    and ports[0].get('layer') == 'InfiniBand' and ports[0].get('state') == '4: ACTIVE'):
                narrows_grant = True
        ports = [f'{names[rail]}:1' for rail in rails]
        control = '=' + ','.join(ports)
        if tag_rails:
            # The same verified rail has one job-local ID across all workers.
            tagged = '=' + ','.join(f'{port}:{i}' for i, port in enumerate(ports))
            plans.append({'controlHcaFilter': control, 'hcaFilter': tagged})
        else:
            plans.append({'hcaFilter': control})
    if require_reduction and not narrows_grant:
        return _withheld('no_active_hca_excluded')
    return {'status': 'candidate', 'workers': plans}
