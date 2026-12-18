"""Exercise the real scheduler with synthetic devices in a new disposable kind cluster."""

import argparse
import json
import os
import secrets
import subprocess
import tempfile
import time
from pathlib import Path


IMAGE = "kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5"
SKU = "Standard_ND96isr_H100_v5"
GROUP = "gpu-topology.aks.azure.com/localityGroup"


def fixtures(node):
    # Deliberately different order; the first GPU and the first NIC do not match.
    for kind, key, addresses in (
        ("gpu", "resource.kubernetes.io/pciBusID", {4: "0008", 1: "0001", 2: "0002", 5: "0009", 6: "000a"}),
        ("nic", "dra.net/pciAddress", {1: "0101", 4: "0104", 5: "0105", 2: "0102", 6: "0106"}),
    ):
        driver = f"agco-{kind}.test"
        yield {"apiVersion": "resource.k8s.io/v1", "kind": "DeviceClass",
               "metadata": {"name": driver},
               "spec": {"selectors": [{"cel": {"expression": f'device.driver == "{driver}"'}}]}}
        devices = [{"name": f"{kind}-{i:02}", "attributes": {
            key: {"string": addr + ":00:00.0"}, GROUP: {"string": f"ndv5-{i:02}"}}}
            for i, addr in addresses.items()]
        yield {"apiVersion": "resource.k8s.io/v1", "kind": "ResourceSlice",
               "metadata": {"name": driver}, "spec": {"driver": driver, "nodeName": node,
               "pool": {"name": node, "generation": 1, "resourceSliceCount": 1}, "devices": devices}}


def check(agent, kubectl, node):
    def create(obj):
        kubectl("create", "-f", "-", stdin=json.dumps(obj))

    def submit(name, *args, reserve=False):
        cmd = [agent, "--sku", SKU, "--name", name, "--gpu-class", "agco-gpu.test",
               "--nic-class", "agco-nic.test", "--worker-image", "registry.k8s.io/pause:3.10",
               "--domain", "lab-a", *args]
        resources = json.loads(subprocess.check_output(cmd))
        if reserve:
            # Occupy just the NIC so a cross-pairing bug could allocate the free GPU.
            requests = resources["items"][0]["spec"]["spec"]["devices"]["requests"]
            requests.pop(0)
        create(resources)

    def allocation(name, count):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            claims = json.loads(kubectl("get", "resourceclaims", "-o", "json"))["items"]
            for claim in claims:
                if not claim["metadata"]["name"].startswith(name + "-"):
                    continue
                result = claim.get("status", {}).get("allocation", {}).get("devices", {}).get("results", [])
                if len(result) == count:
                    return {r["request"]: r["device"] for r in result}
            time.sleep(1)
        raise RuntimeError(f"No expected allocation for {name}: {kubectl('get', 'events')}")

    kubectl("label", "node", node, "node.kubernetes.io/instance-type=" + SKU, "ib/fabric=lab-a")
    for obj in fixtures(node):
        create(obj)
    submit("exact", "--claim", "exact", "--groups", "ndv5-04")
    if allocation("exact", 2) != {"gpu-0": "gpu-04", "nic-0": "nic-04"}:
        raise RuntimeError("exact pair was not honored")
    submit("reserve", "--claim", "exact", "--groups", "ndv5-02", reserve=True)
    if allocation("reserve", 1) != {"nic-0": "nic-02"}:
        raise RuntimeError("NIC reservation failed")
    submit("blocked", "--claim", "exact", "--groups", "ndv5-02")
    # Check the negative control while unrelated NICs are still free.
    deadline = time.monotonic() + 45
    while True:
        pods = json.loads(kubectl("get", "pods", "-l", "job-name=blocked", "-o", "json"))["items"]
        if any(p["spec"].get("nodeName") for p in pods):
            raise RuntimeError("scheduled the blocked pair")
        if any(c.get("reason") == "Unschedulable" and "cannot allocate all claims" in c.get("message", "")
               for pod in pods for c in pod.get("status", {}).get("conditions", [])):
            break
        if time.monotonic() >= deadline:
            raise RuntimeError("blocked job did not fail for the expected reason")
        time.sleep(1)
    allocation("blocked", 0)
    selected = set()
    for mode, pairs, args in [("derived", 2, []), ("attribute", 1, ["--locality-attribute", GROUP])]:
        submit(mode, "--claim", mode, "--pairs", str(pairs), *args)
        assigned = allocation(mode, 2 * pairs)
        for index in range(pairs):
            group = assigned[f"gpu-{index}"].removeprefix("gpu-")
            if group in selected or assigned[f"nic-{index}"] != "nic-" + group:
                raise RuntimeError(f"incorrect pair: {assigned}")
            selected.add(group)
        print(mode, assigned)
    if selected != {"01", "05", "06"}:
        raise RuntimeError(f"unexpected groups: {selected}")
    print("PASS: exact, blocked, derived, attribute. Scheduler only; no device drivers registered.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("agent", type=Path)
    parser.add_argument("--kind", default="kind")
    args = parser.parse_args()
    name = "agco-dra-" + secrets.token_hex(8)
    with tempfile.TemporaryDirectory() as work:
        cfg = str(Path(work) / "kubeconfig")
        env = {**os.environ, "KUBECONFIG": cfg}
        target = ["--name", name, "--kubeconfig", cfg]
        def kubectl(*argv, stdin=None):
            cmd = ["kubectl", "--kubeconfig", cfg, "--context", "kind-" + name, *argv]
            return subprocess.check_output(cmd, input=stdin, text=True, timeout=75, env=env)

        config = {"kind": "Cluster", "apiVersion": "kind.x-k8s.io/v1alpha4",
                  "featureGates": {"DRADerivedAttributes": True}}
        try:
            subprocess.run([args.kind, "create", "cluster", *target, "--image", IMAGE,
                            "--wait", "120s", "--config", "-"], text=True, input=json.dumps(config),
                           check=True, env=env)
            node = name + "-control-plane"
            if kubectl("get", "nodes", "-o", "name").strip() != "node/" + node:
                raise RuntimeError("unexpected kind node")
            check(args.agent.resolve(strict=True), kubectl, node)
        finally:
            subprocess.run([args.kind, "delete", "cluster", *target], check=True, env=env)


if __name__ == "__main__":
    main()
