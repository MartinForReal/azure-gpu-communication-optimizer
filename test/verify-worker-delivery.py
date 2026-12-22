"""Rehearse opt-in delivery on one disposable CPU-only kind node, using cached images only."""

import argparse
from copy import deepcopy
import json
import os
import secrets
import subprocess
import tempfile
import time
from pathlib import Path


NODE = "kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5"
UBUNTU = "ubuntu:24.04"
BASE = UBUNTU + "@sha256:b70dd3c4c01054b2d52f59986b17a9b070612a0a8eee1bc8a8dde885bd120e18"
EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "worker-access.json"
MOUNT = "/opt/agco-access"
CLI = MOUNT + "/agco-access"
PROBE = MOUNT + "/agco-access-probe"
RESTRICTED = {"runAsNonRoot": True, "allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
              "capabilities": {"drop": ["ALL"]}, "seccompProfile": {"type": "RuntimeDefault"}}


def fixture(name, stager):
    spec = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    worker, = spec["containers"]
    init, = spec["initContainers"]
    volume, = spec["volumes"]
    if (set(spec) != {"containers", "initContainers", "volumes"}
            or set(volume) != {"name", "emptyDir"} or not volume["emptyDir"]["sizeLimit"]
            or set(worker) != {"name", "volumeMounts", "env"} or worker["name"] != "worker"
            or set(init) != {"name", "image", "volumeMounts", "securityContext"}
            or not init["image"].startswith("example.invalid/")):
        raise RuntimeError("the merge fragment must leave workload authentication and commands to the owner")
    if init["securityContext"] != {**RESTRICTED, "runAsUser": 65532, "runAsGroup": 65532}:
        raise RuntimeError("expected a restricted non-root init")
    init.update(image=stager, imagePullPolicy="Never")

    # Workload-owned: choose an fsGroup that lets the non-root init write the
    # emptyDir. Neither the fragment nor the launcher changes the worker UID.
    spec.update(securityContext={"fsGroup": 20000}, restartPolicy="Never", automountServiceAccountToken=False,
                enableServiceLinks=False, terminationGracePeriodSeconds=0)
    cpu = {"image": UBUNTU, "imagePullPolicy": "Never", "command": ["/usr/bin/sleep", "300"],
           "securityContext": {**RESTRICTED, "runAsUser": 10001, "runAsGroup": 10001}}
    worker.update(cpu)
    spec["containers"].append({"name": "control", **cpu})  # Same image, no opt-in.
    metadata = {"name": name, "labels": {"agco-delivery": name}}
    return {"apiVersion": "v1", "kind": "Pod", "metadata": metadata, "spec": spec}


def check(kubectl, pod):
    name = pod["metadata"]["name"]
    node, = json.loads(kubectl("get", "nodes", "-o", "json"))["items"]
    if node["metadata"]["name"] != name + "-control-plane" or "nvidia.com/gpu" in node["status"]["capacity"]:
        raise RuntimeError("expected one CPU-only kind node")
    kubectl("wait", "nodes", "--all", "--for=condition=Ready", "--timeout=90s")
    kubectl("create", "-f", "-", stdin=json.dumps(pod))
    ready = json.loads(kubectl("wait", "pod/" + name, "--for=condition=Ready", "--timeout=90s", "-o", "json"))
    init, = ready["status"]["initContainerStatuses"]
    if init["state"]["terminated"]["exitCode"] != 0 or init["restartCount"]:
        raise RuntimeError("staging did not complete cleanly")

    def execute(*argv, container="worker"):
        return kubectl("exec", name, "-c", container, "--", *argv)

    execute("/usr/bin/test", "!", "-e", MOUNT, container="control")
    for path in ("/var/run/nri/nri.sock", "/run/containerd/containerd.sock",
                 "/var/run/secrets/kubernetes.io/serviceaccount/token", "/dev/nvidiactl"):
        execute("/usr/bin/test", "!", "-e", path)
    if execute("/usr/bin/id", "-u").strip() != "10001":
        raise RuntimeError("unexpected worker identity")
    if execute("/usr/bin/printenv", "AGCO_TRIAL_POD_UID").strip() != ready["metadata"]["uid"]:
        raise RuntimeError("worker did not receive its Pod UID")
    mounts = execute("/usr/bin/cat", "/proc/self/mountinfo").splitlines()
    if not any(line.split()[4] == MOUNT and "ro" in line.split()[5].split(",") for line in mounts):
        raise RuntimeError("worker mount is not read-only")
    # The init is the only writer. Check the actual installed owner and modes,
    # not just the UID requested in the template. Never run the linked probe here.
    if execute("/usr/bin/stat", "-c", "%u:%a", CLI, PROBE).splitlines() != ["65532:555"] * 2:
        raise RuntimeError("unexpected staged file owner or mode")
    execute("/usr/bin/test", "-x", PROBE)
    # Direct argv stands in for the worker launcher. No grant or device check.
    if execute(CLI, "--version") != "agco-access v1\n":
        raise RuntimeError("unexpected checker version")
    print("init UID 65532 -> read-only helpers; worker UID 10001 -> agco-access v1; control unmodified")


def start_rank(kubectl, pod, simulated, *, registration=False):
    rank = deepcopy(pod)
    suffix = 'registration' if registration else 'simulated' if simulated else 'native'
    name = rank['metadata']['name'] + '-' + suffix
    rank['metadata']['name'] = name
    spec = rank['spec']
    spec['activeDeadlineSeconds'] = 240
    worker = spec['containers'][0]
    spec['containers'] = [worker]
    # The Ubuntu test launcher waits for its input, then invokes the staged
    # checker. This shell belongs to the test, not the worker access kit.
    worker['command'] = ['/bin/sh', '-ec', 'until [ -s "$3" ]; do sleep 1; done; exec "$@"',
                         'fixture-launcher', CLI, '--grant', '/run/assignment/access.json']
    worker['env'].extend([{'name': 'LOCAL_RANK', 'value': '0'}, {'name': 'LOCAL_WORLD_SIZE', 'value': '1'}])
    worker['volumeMounts'].append({'name': 'input', 'mountPath': '/run/assignment', 'readOnly': True})
    spec['volumes'].append({'name': 'input', 'secret': {'secretName': name, 'optional': True, 'defaultMode': 0o440}})
    if not simulated:
        worker['env'].extend([{'name': 'AGCO_TRIAL_WORKLOAD', 'value': 'test-attempt'},
                              {'name': 'AGCO_TRIAL_INSTANCE', 'value': 'cpu-test'}])
    else:
        # Exercise the launcher path with no inherited AGCO identity.
        # The Pod UID is projected by kubelet, never copied from the grant.
        worker['env'] = [e for e in worker['env'] if not e['name'].startswith('AGCO_TRIAL_')]
        worker['command'].extend(['--identity-dir', '/run/trial/id'])
        if registration:
            worker['command'].extend(['--registration', 'dmabuf'])
        identity = {'apiVersion': 'v1', 'kind': 'Secret', 'metadata': {'name': name + '-id'}, 'immutable': True,
                    'stringData': {'instance': 'cpu-test', 'workload': 'test-attempt'}}
        kubectl('create', '-f', '-', stdin=json.dumps(identity))
        uid = {'path': 'podUID', 'fieldRef': {'fieldPath': 'metadata.uid'}}
        sources = [{'downwardAPI': {'items': [uid]}}, {'secret': {'name': name + '-id'}}]
        spec['volumes'].append({'name': 'identity', 'projected': {'sources': sources, 'defaultMode': 0o440}})
        worker['volumeMounts'].append({'name': 'identity', 'mountPath': '/run/trial/id', 'readOnly': True})
        # The same init copies a test-only protocol responder instead of the
        # native file. No substitute in the stager image or the negative arm.
        responder = '''#!/bin/sh
IFS= read -r request || exit 10
[ "$request" = '1 0 000c:00:00.0 GPU-00000001-0000-4000-8000-000000000008 0108:00:00.0 mlx5_ib7 1 000000000000006c' ] || exit 10
if [ "$#" -eq 0 ]; then
    echo 'agco-access-v1 ok'
else
    [ "$#" -eq 2 ] && [ "$1" = --registration ] && [ "$2" = dmabuf ] || exit 10
    echo 'agco-mr-v1 dmabuf ok'
fi
'''
        stub = {'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': {'name': name}, 'immutable': True,
                'data': {'probe': responder}}
        kubectl('create', '-f', '-', stdin=json.dumps(stub))
        spec['volumes'].append({'name': 'simulated', 'configMap': {'name': name}})
        init, = spec['initContainers']
        init['volumeMounts'].append({'name': 'simulated', 'mountPath': '/payload/agco-access-probe',
                                     'readOnly': True, 'subPath': 'probe'})
    created = json.loads(kubectl('create', '-f', '-', '-o', 'json', stdin=json.dumps(rank)))
    # Worker-visible evidence is needed before a live grant may be exported.
    # Requiring the grant merely to start a worker would be a dependency cycle.
    kubectl('wait', 'pod/' + name, '--for=condition=Ready', '--timeout=60s')
    kubectl('exec', name, '-c', 'worker', '--', '/usr/bin/test', '!', '-e', '/run/assignment/access.json')
    if not simulated:
        deps = kubectl('exec', name, '-c', 'worker', '--', '/usr/bin/ldd', PROBE)
        if not all(lib + ' => not found' in deps for lib in ('libcuda.so.1', 'libibverbs.so.1')):
            raise RuntimeError('the native negative control needs both runtime libraries absent')
    return name, created['metadata']['uid']


def deliver(kubectl, name, uid, *, registration=False):
    profile = json.loads((EXAMPLE.parents[1] / 'chart/profiles.json').read_text())['ndv5']
    issued = int(time.time() * 1000)
    # Only this disposable test uses a synthetic assignment. The Pod UID
    # comes from the API *after* creation, not from the image or template.
    grant = dict(version=1, workload='test-attempt', instance='cpu-test', podUID=uid,
                 issuedMs=issued, expiresMs=issued + 170000, profileSHA256=profile['sha256'],
                 pairs=[dict(gpuPCI='000c:00:00.0', gpuUUID='GPU-00000001-0000-4000-8000-000000000008',
                             nicPCI='0108:00:00.0', adapter='mlx5_ib7', port=1, guid='000000000000006c')])
    if registration:
        grant.update(version=2, registration='dmabuf')
    source = {'apiVersion': 'v1', 'kind': 'Secret', 'metadata': {'name': name}, 'immutable': True,
              'stringData': {'access.json': json.dumps(grant, sort_keys=True, separators=(',', ':'))}}
    kubectl('create', '-f', '-', stdin=json.dumps(source))


def check_invocation(kubectl, pod):
    native, simulated = [start_rank(kubectl, pod, mock) for mock in (False, True)]
    scoped = start_rank(kubectl, pod, True, registration=True)
    print('PASS: all three workers running before their assignments exist')
    for name, uid in (native, simulated):
        deliver(kubectl, name, uid)
    deliver(kubectl, *scoped, registration=True)
    for name, phase, code, report in [
        (native[0], 'Failed', 1, {'status': 'unknown', 'reason': 'probe_unavailable'}),
        (simulated[0], 'Succeeded', 0, {'status': 'accessible', 'scope': 'local_devices',
                                       'localRank': 0, 'topologyFile': 'absent'}),
        (scoped[0], 'Succeeded', 0, {'status': 'registered', 'scope': 'local_memory_region', 'method': 'dmabuf',
                                    'localRank': 0, 'topologyFile': 'absent'}),
    ]:
        result = json.loads(kubectl('wait', 'pod/' + name, '--for=jsonpath={.status.phase}=' + phase,
                                    '--timeout=180s', '-o', 'json'))['status']
        init, = result['initContainerStatuses']
        worker, = result['containerStatuses']
        if init['state']['terminated']['exitCode'] != 0 or worker['state']['terminated']['exitCode'] != code:
            raise RuntimeError('unexpected staging or invocation exit code')
        if json.loads(kubectl('logs', name, '-c', 'worker')) != report:
            raise RuntimeError('unexpected worker report')
    print('PASS: missing native libraries withheld access; simulated access and registration differ')
    print('PASS: checker used the projected Pod UID without inherited worker identity variables')


def run_cluster(kind, stager):
    name = "agco-delivery-" + secrets.token_hex(8)
    pod = fixture(name, stager)
    with tempfile.TemporaryDirectory(prefix=name + "-") as work:
        cfg = str(Path(work) / "kubeconfig")
        cache = str(Path(work) / "cache")
        env = {**os.environ, "KUBECONFIG": cfg, "KUBECACHEDIR": cache, "KUBERC": "off",
               "KIND_EXPERIMENTAL_PROVIDER": "docker", "KIND_EXPERIMENTAL_DOCKER_NETWORK": name,
               "DOCKER_CONTEXT": "desktop-linux" if os.name == "nt" else "default"}
        env.pop("DOCKER_HOST", None)
        target = ["--name", name, "--kubeconfig", cfg]

        def kubectl(*argv, stdin=None):
            cmd = ["kubectl", "--kubeconfig", cfg, "--context", "kind-" + name, "--cache-dir", cache, *argv]
            return subprocess.check_output(cmd, input=stdin, text=True, timeout=195, env=env)

        def docker(*argv):
            return subprocess.check_output(["docker", *argv], text=True, timeout=90, env=env).strip()

        endpoint = docker("context", "inspect", env["DOCKER_CONTEXT"], "--format", "{{.Endpoints.docker.Host}}")
        if not endpoint.startswith(("npipe://", "unix://")):
            raise RuntimeError("expected a local Docker socket")
        platform = docker("image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", NODE)
        ubuntu, pinned = docker("image", "inspect", "--format", "{{.Id}}", UBUNTU, BASE).splitlines()
        if ubuntu != pinned:
            raise RuntimeError("cached Ubuntu tag does not match the pinned worker base")
        fields = "[{{json .Config.User}},{{json .Config.Entrypoint}},{{json .Config.Cmd}}]"
        user, argv, cmd = json.loads(docker("image", "inspect", "--format", fields, stager))
        if (user != "65532:65532" or cmd or not argv or len(argv) != 6
                or argv[:3] != ["/usr/bin/install", "-m", "0555"] or argv[-1] != "/out/"):
            raise RuntimeError("expected a non-root install image")
        containers = ["ps", "-aq", "--filter", "label=io.x-k8s.kind.cluster=" + name]
        if docker(*containers):
            raise RuntimeError("kind cluster name already in use")
        label = "agco-delivery=" + name
        docker("run", "--rm", "--pull=never", "--network=none", "--label", label, "--read-only",
               "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user=10001:10001",
               UBUNTU, "/usr/bin/test", "!", "-e", MOUNT)
        # Export just the node platform, including when Desktop stores a multi-platform index.
        archive = str(Path(work) / "images.tar")
        docker("image", "save", "--platform", platform, "--output", archive, UBUNTU, stager)
        network = docker("network", "create", "--label", label, name)
        try:
            subprocess.run([kind, "create", "cluster", *target, "--image", NODE, "--wait", "120s"],
                           check=True, env=env, timeout=300)
            server = kubectl("config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}")
            base, _, port = server.rpartition(":")
            if base != "https://127.0.0.1" or not port.isdecimal():
                raise RuntimeError("expected a loopback kind API server")
            subprocess.run([kind, "load", "image-archive", archive, "--name", name],
                           check=True, env=env, timeout=120)
            check(kubectl, pod)
            check_invocation(kubectl, pod)
        finally:
            try:
                subprocess.run([kind, "delete", "cluster", *target], check=True, env=env, timeout=120)
                if docker(*containers):
                    raise RuntimeError(f"kind nodes remain for {name}")
            finally:
                docker("network", "rm", network)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stager", metavar="stager-image-tag")
    parser.add_argument("--kind", default="kind")
    args = parser.parse_args()
    if "@" in args.stager or ":" not in args.stager.split("/")[-1] or args.stager.startswith("-"):
        parser.error("supply a locally built, explicitly tagged stager image")
    run_cluster(args.kind, args.stager)
    print("PASS: CPU-only worker delivery; disposable cluster removed.")
