"""Inspect CRI-created OCI specs in a disposable CPU-only kind node. Never start the test containers."""

import json
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid


def docker(*args, data=None):
    return subprocess.run(['docker', *args], input=data, text=True, stdout=subprocess.PIPE,
                          check=True, timeout=40).stdout.strip()


cluster, binary = sys.argv[1:]
if not re.fullmatch(r'agco-test-[a-z0-9-]+', cluster):
    sys.exit('Expected a fresh agco-test-* kind cluster')
node = cluster + '-control-plane'
labels = json.loads(docker('inspect', '--format', '{{json .Config.Labels}}', node))
if labels.get('io.x-k8s.kind.cluster') != cluster or labels.get('io.x-k8s.kind.role') != 'control-plane':
    sys.exit('Not the expected kind control plane')


def run(*args, data=None):
    return docker('exec', '-i', node, *args, data=data)


def put(path, obj):
    run('tee', path, data=json.dumps(obj))


# Hosted runners can expose unrelated RDMA devices (e.g. uverbs0). Never
# declare a fixture that resolves to a real device by path or device number.
devices = {'gpu': ('/dev/nvidia0', 195, 0), 'nic': ('/dev/infiniband/uverbs6', 231, 6)}
for path, major, minor in devices.values():
    run('sh', '-ec', '''
        if test -e "$1" || test -L "$1" || test -e "/sys/dev/char/$2"; then
            echo "CDI fixture collides with host device: $1 ($2)" >&2
            exit 1
        fi
    ''', 'fixture', path, f'{major}:{minor}')

# Refuse reuse: the caller creates this node and deletes it on every exit.
run('sh', '-ec', '''
    test -S /var/run/nri/nri.sock || { echo 'No external NRI socket' >&2; exit 1; }
    state=$(systemctl show -p ActiveState --value kubelet)
    test "$state" = inactive || { echo "Unexpected kubelet state: $state" >&2; exit 1; }
    test ! -e /etc/cdi/agco-test.json || { echo 'Existing CDI fixture' >&2; exit 1; }
    mkdir /opt/agco-test
    mkdir -p /etc/cdi
''')
base = '/opt/agco-test'
agent = base + '/agent'
docker('cp', str(Path(binary).resolve()), node + ':' + agent)
run('chmod', '755', agent)
sku = 'Standard_ND96isr_H100_v5'
profile = json.loads(run(agent, '--profile', '--sku', sku))
digest = json.loads(Path('chart/profiles.json').read_text())['ndv5']['sha256']
if profile['Digest'] != digest or profile['Pairs'].get('0001:00:00.0') != '0101:00:00.0':
    sys.exit('Unexpected NDv5 catalog')

# Deliberately use unrelated GPU, HCA and verbs ordinals. Never create host devices.
run('sh', '-ec', '''
    cd /opt/agco-test
    i=0
    for bdf in "$@"; do
        pci=sys/bus/pci/devices/$bdf
        mkdir -p "$pci"
        if [ "$i" -lt 8 ]; then
            echo 0x10de > "$pci/vendor"; echo 0x030200 > "$pci/class"
            mkdir -p "proc/$bdf"; echo "Device Minor: $i" > "proc/$bdf/information"
        else
            echo 0x15b3 > "$pci/vendor"; echo 0x020700 > "$pci/class"
        fi
        i=$((i+1))
    done
    cd sys/bus/pci/devices/0101:00:00.0
    mkdir -p infiniband/mlx5_7/ports/1 infiniband_verbs/uverbs6
    echo '4: ACTIVE' > infiniband/mlx5_7/ports/1/state
    echo InfiniBand > infiniband/mlx5_7/ports/1/link_layer
    echo 231:6 > infiniband_verbs/uverbs6/dev
''', 'fixture', *sorted(profile['GPUs']), *profile['NICs'])
kind = 'gpu-topology.aks.azure.com/fixture'
put('/etc/cdi/agco-test.json', {
    'cdiVersion': '0.6.0', 'kind': kind,
    'devices': [{'name': name, 'containerEdits': {'deviceNodes': [
        {'path': path, 'type': 'c', 'major': major, 'minor': minor}
    ]}} for name, (path, major, minor) in devices.items()],
})
args = ['--sku=' + sku, '--state=' + base + '/state', '--gpu-proc=' + base + '/proc',
        '--sysfs=' + base + '/sys', '--inference', '--exclude=excluded']
request = json.loads(Path('examples/request.json').read_text())
request['pod'].pop('annotations')
for flags, expected in [([], 'policy'), (['--injection-policy=auto'], 'requested')]:
    result = json.loads(run(agent, '--plan', *args, *flags, data=json.dumps(request)))
    if result['decision'] != expected:
        sys.exit(f'Unexpected plan for {flags}: {result}')

docker('exec', '-d', node, agent, *args, '--allow-ucx', '--injection-policy=auto', '--listen=127.0.0.1:19090')
for _ in range(30):
    if run('sh', '-c', 'curl -fs http://127.0.0.1:19090/readyz || :') == 'ready':
        break
    time.sleep(0.5)
else:
    sys.exit('AGCO did not synchronize with containerd NRI')

prefix = 'gpu-topology.aks.azure.com/'
both = ['gpu', 'nic']
hint = 'NIXL_UCX_NET_DEVICES=mlx5_7:1'
ucx = 'UCX_NET_DEVICES=mlx5_7:1'
ucx_request = {prefix + 'inference': 'ucx'}
override = 'NCCL_TOPO_FILE=/workload.xml'
images = json.loads(run('crictl', 'images', '-o', 'json'))['images']
pause = next(tag for im in images for tag in im.get('repoTags') or [] if tag.startswith('registry.k8s.io/pause:'))


def check(name, assigned, mount, env=None, annotations=None, namespace='training', user_env=None):
    pod = {'metadata': {'name': name, 'namespace': namespace, 'uid': str(uuid.uuid4())},
           'annotations': annotations or {}, 'linux': {'cgroup_parent': '/test.slice'}, 'log_directory': base}
    config = {'metadata': {'name': name}, 'image': {'image': pause}, 'linux': {}, 'log_path': name + '.log',
              'CDI_devices': [{'name': kind + '=' + d} for d in assigned]}
    if user_env is not None:
        key, value = user_env.split('=', 1)
        config['envs'] = [{'key': key, 'value': value}]
    put(base + '/pod.json', pod)
    put(base + '/container.json', config)
    sandbox = run('crictl', 'runp', base + '/pod.json')
    cid = run('crictl', 'create', sandbox, base + '/container.json', base + '/pod.json')
    info = json.loads(run('crictl', 'inspect', cid))
    spec = info['info']['runtimeSpec']
    actual = {(d['path'], d['major'], d.get('minor', 0)) for d in spec['linux'].get('devices') or []}
    if info['status']['state'] != 'CONTAINER_CREATED' or actual != {devices[d] for d in assigned}:
        sys.exit(f'{name}: unexpected CDI devices or CRI state: {actual}')
    mounts = [m for m in spec['mounts'] if m['destination'] == '/var/run/nvidia-topologyd/virtualTopology.xml']
    if len(mounts) != int(mount) or (mount and ('ro' not in mounts[0]['options'] or
                                               mounts[0]['source'] != f'{base}/state/{digest}.xml')):
        sys.exit(f'{name}: unexpected topology mount: {mounts}')
    values = [v for v in spec['process']['env'] if v.startswith(('NCCL_', 'NIXL_', 'VLLM_', 'UCX_'))]
    if values != ([env] if env else []):
        sys.exit(f'{name}: unexpected communication settings')
    print('PASS CDI', name)


check('unmarked', both, True)
check('gpu-only', ['gpu'], True)
check('nixl', both, True, hint, {prefix + 'inference': 'nixl'})
check('ucx', both, True, ucx, ucx_request)
check('ucx-gpu-only', ['gpu'], True, annotations=ucx_request)
check('ucx-legacy-only', both, True, annotations={'gpu-topology.example.com/inference': 'ucx'})
check('ucx-empty-override', both, True, 'UCX_NET_DEVICES=', ucx_request, user_env='UCX_NET_DEVICES=')
check('opt-out', both, False, annotations={**ucx_request, prefix + 'inject': 'false'})
check('excluded', both, False, namespace='excluded')
check('user-config', both, False, override, user_env=override)
check('nic-only', ['nic'], False)
check('cpu', [], False)
