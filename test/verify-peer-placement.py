"""Exercise peer placement with the default scheduler in a disposable CPU-only kind cluster."""

import argparse
import json
import os
import secrets
import subprocess
import tempfile
from pathlib import Path


IMAGE = "kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5"
EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "peer-affinity.json"
LEAF = "feature.node.kubernetes.io/agco-leaf-group"
FABRIC = "agco-test-fabric"
CONTROL = "agco-test-group"
HOST = "kubernetes.io/hostname"
ATTEMPT = "job-attempt-id"
JOB = "train-42-1"
NS = "workers"


def check(kubectl, cluster, fragment):
    anchor, first, second = (cluster + suffix for suffix in ("-control-plane", "-worker", "-worker2"))
    nodes = set(kubectl("get", "nodes", "-o", "name").splitlines())
    if nodes != {"node/" + node for node in (anchor, first, second)}:
        raise RuntimeError("unexpected kind nodes")
    kubectl("wait", "nodes", "--all", "--for=condition=Ready", "--timeout=90s")
    kubectl("create", "namespace", NS)
    for node, group in ((anchor, "a"), (first, "a"), (second, "b")):
        kubectl("label", "node", node, FABRIC + "=allowed", CONTROL + "=" + group, LEAF + "=" + group)

    def wait(name, condition="Ready", namespace=NS):
        return json.loads(kubectl("wait", "-n", namespace, "pod/" + name, "--for=condition=" + condition,
                                  "--timeout=60s", "-o", "json"))

    def create(name, *, host=None, attempt=JOB, namespace=NS, preference=fragment):
        # Tolerate the control plane so only the hostname rule excludes the peer's host.
        spec = {"nodeSelector": {FABRIC: "allowed"}, "automountServiceAccountToken": False,
                "tolerations": [{"key": "node-role.kubernetes.io/control-plane", "operator": "Exists",
                                 "effect": "NoSchedule"}], "terminationGracePeriodSeconds": 0,
                "containers": [{"name": "worker", "image": "registry.k8s.io/pause:3.10",
                                "imagePullPolicy": "Never"}]}
        if host:
            spec["nodeSelector"][HOST] = host  # Fixed fixture, still scheduler-bound.
        else:
            spec.update(preference)
            selector = {"matchLabels": {ATTEMPT: attempt}}
            # A weaker test-only term favors the opposite control group without locality.
            spec["affinity"] = {**spec.get("affinity", {}), "podAntiAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": [
                    {"labelSelector": selector, "topologyKey": HOST}],
                "preferredDuringSchedulingIgnoredDuringExecution": [
                    {"weight": 1, "podAffinityTerm": {"labelSelector": selector, "topologyKey": CONTROL}}]}}
        metadata = {"name": name, "namespace": namespace, "labels": {ATTEMPT: attempt}}
        pod = {"apiVersion": "v1", "kind": "Pod", "metadata": metadata, "spec": spec}
        kubectl("create", "-f", "-", stdin=json.dumps(pod))
        if host and wait(name, namespace=namespace)["spec"]["nodeName"] != host:
            raise RuntimeError(f"unexpected host for fixture {name}")

    def bound(name, expected):
        actual = wait(name)["spec"]["nodeName"]
        if actual != expected:
            raise RuntimeError(f"{name}: expected {expected}, got {actual}")
        print(name, "->", actual)

    def delete(name):
        kubectl("delete", "-n", NS, "pod", name, "--wait", "--timeout=30s")

    def expect(name, expected, *, preference=fragment, keep=False):
        create(name, preference=preference)
        bound(name, expected)
        if not keep:
            delete(name)

    create("peer", host=anchor)
    expect("without-fragment", second, preference={})
    expect("same-leaf-group", first)
    kubectl("label", "node", anchor, LEAF + "=b", "--overwrite")
    expect("changed-peer-label", second)

    # Prove the new match wins even when it isn't the fallback anymore.
    kubectl("label", "node", anchor, CONTROL + "=b", "--overwrite")
    expect("reversed-control", first, preference={})
    expect("follow-new-group", second)

    # Both soft terms now favor the worker outside the allowed fabric.
    kubectl("label", "node", anchor, LEAF + "=a", "--overwrite")
    kubectl("label", "node", first, FABRIC + "=other", "--overwrite")
    expect("fabric-beats-locality", second)
    kubectl("label", "node", first, FABRIC + "=allowed", "--overwrite")
    kubectl("label", "node", anchor, CONTROL + "=a", "--overwrite")

    # Two absent labels must not count as one shared group. The unlabelled
    # worker is nevertheless usable when it is the only eligible free host.
    kubectl("label", "node", anchor, first, LEAF + "-")
    expect("missing-no-bonus", second)
    kubectl("label", "node", second, FABRIC + "=other", "--overwrite")
    expect("missing-still-eligible", first)
    kubectl("label", "node", second, FABRIC + "=allowed", "--overwrite")
    kubectl("label", "node", anchor, first, LEAF + "=a")

    # Counting either decoy would give both groups a peer and let worker2 win.
    create("different-job", host=second, attempt="train-43-1")
    expect("ignore-other-job", first)
    create("different-namespace", host=second, namespace="default")
    expect("ignore-other-namespace", first, keep=True)
    expect("matching-hosts-full", second, keep=True)

    create("overflow")
    pending = wait("overflow", "PodScheduled=False")
    condition = next(c for c in pending["status"]["conditions"] if c["type"] == "PodScheduled")
    if (pending["spec"].get("nodeName") or condition.get("reason") != "Unschedulable"
            or "anti-affinity" not in condition.get("message", "")):
        raise RuntimeError(f"expected no free host: {condition}")
    print("all hosts occupied -> Unschedulable (anti-affinity)")
    delete("peer")
    bound("overflow", anchor)  # The same pending Pod can now use exactly the released host.


def run_cluster(kind):
    fragment = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    name = "agco-pref-" + secrets.token_hex(8)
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
            return subprocess.check_output(cmd, input=stdin, text=True, timeout=105, env=env)

        def docker(*argv):
            return subprocess.check_output(["docker", *argv], text=True, timeout=30, env=env).strip()

        endpoint = docker("context", "inspect", env["DOCKER_CONTEXT"], "--format", "{{.Endpoints.docker.Host}}")
        if not endpoint.startswith(("npipe://", "unix://")):
            raise RuntimeError("expected a local Docker socket")
        docker("image", "inspect", "--format", "{{.Id}}", IMAGE)  # No pull on cache miss.
        containers = ["ps", "-aq", "--filter", "label=io.x-k8s.kind.cluster=" + name]
        if docker(*containers):
            raise RuntimeError("kind cluster name already in use")
        config = {"kind": "Cluster", "apiVersion": "kind.x-k8s.io/v1alpha4",
                  "nodes": [{"role": "control-plane"}, {"role": "worker"}, {"role": "worker"}]}
        network = docker("network", "create", name)
        try:
            subprocess.run([kind, "create", "cluster", *target, "--image", IMAGE,
                            "--wait", "120s", "--config", "-"], text=True, input=json.dumps(config),
                           check=True, env=env, timeout=300)
            server = kubectl("config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}")
            base, _, port = server.rpartition(":")
            if base != "https://127.0.0.1" or not port.isdecimal():
                raise RuntimeError("expected a loopback kind API server")
            check(kubectl, name, fragment)
        finally:
            try:
                subprocess.run([kind, "delete", "cluster", *target], check=True, env=env, timeout=120)
                if docker(*containers):
                    raise RuntimeError(f"kind nodes remain for {name}")
            finally:
                docker("network", "rm", network)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", default="kind")
    run_cluster(parser.parse_args().kind)
    print("PASS: synthetic peer placement; disposable cluster removed.")
