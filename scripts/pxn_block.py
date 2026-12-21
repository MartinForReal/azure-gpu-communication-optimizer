"""A controlled send-side relay comparison. Never a direct-pair result."""

from pairing_block import fixed_port_runs
from trial_profile import require


def worker_activity(run, rail):
    # Keep port counters once per worker, not once per local GPU or channel.
    rows = []
    for worker in run.report['workers']:
        local = worker['localTransport']
        require(local['status'] == 'observed' and local['p2p'] and not local['shm'] and not local['indirect'],
                'unverified_local_p2p')
        port, = (p for p in worker['ports'] if p['railIndex'] == rail)
        require(port['txBytes'] and port['rxBytes'], 'incomplete_pxn_traffic')
        rows.append(dict(ranks=sorted(p['rank'] for p in worker['paths']), portSlot=port['slot'],
                         txBytes=port['txBytes'], rxBytes=port['rxBytes']))
    return sorted(rows, key=lambda row: row['ranks'])


def check_transition(disabled, default, rail, ranks):
    # Require the same directed connectors. A graph that chooses different
    # senders or receivers may be interesting, but is a different experiment.
    require(disabled.connectors.keys() == default.connectors.keys(), 'changed_connectors')
    changed = {(r['channel'], r['connection'], r['sender'], r['receiver'])
               for r in default.report['relaySetups']}
    directions = set()
    for key, before in disabled.connectors.items():
        after = default.connectors[key]
        require(before['receive'] == after['receive'], 'changed_receive_setup')
        require(before['send'].slot == after['send'].slot
                and all(e.rail == rail for e in (*before.values(), *after.values())), 'changed_ports')
        require(before['send'].setup['shared'] == after['send'].setup['shared'], 'changed_buffer_mode')
        # Default: every endpoint reports GDR. Only the send endpoints that
        # changed to a proxy may be non-GDR in the disabled control.
        require(before['send'].gdr == (key not in changed), 'unmatched_gdr_transition')
        if key in changed:
            directions.add((ranks[key[2]].worker, ranks[key[3]].worker))
    require(directions == {(0, 1), (1, 0)}, 'incomplete_pxn_directions')


def pxn(root):
    samples = {}
    activity = {}
    selected = None
    for run, ranks, rail, arm in fixed_port_runs(root, 'pxn', 2):
        require(arm not in samples and selected in (None, rail), 'unmatched_pxn_arms')
        selected = rail
        expected = ['non_gdr_channel', 'nonlocal_port'] if arm == 'control' else ['proxy_path']
        require(run.connectors and run.report['reasons'] == expected and run.report['topology'] == 'reference',
                'inconclusive_pxn')
        samples[arm] = run
        activity[arm] = worker_activity(run, rail)
    disabled, default = samples['control'], samples['candidate']
    require(disabled.inputs == default.inputs, 'unmatched_inputs')
    check_transition(disabled, default, selected, ranks)
    nvlink = None
    if disabled.report['nvlinkActivity'] is not None or default.report['nvlinkActivity'] is not None:
        from nvlink_activity import check_continuity
        # samples retains run order, which can be default first or disabled first.
        first, second = samples.values()
        check_continuity(first.nvlink_samples, second.nvlink_samples)
        nvlink = dict(disabled=disabled.report['nvlinkActivity'], default=default.report['nvlinkActivity'])
    rows = []
    for a, b in zip(disabled.report['rows'], default.report['rows'], strict=True):
        rows.append(dict(bytes=a['bytes'], disabledUs=a['timeUs'], defaultUs=b['timeUs'],
                         disabledBusBw=a['busBw'], defaultBusBw=b['busBw'],
                         timeChangePct=round(100 * (b['timeUs'] / a['timeUs'] - 1), 3)))
    return dict(kind='nccl_pxn_pair', status='observed', scope='send_setup', reasons=[], railIndex=selected,
                disabled=activity['control'], default=activity['candidate'],
                nvlinkActivity=nvlink,
                relaySetups=default.report['relaySetups'], rows=rows)
