"""Exercise the real scheduler with synthetic devices in gate-off and gate-on kind clusters."""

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
ROOT = "resource.kubernetes.io/pcieRoot"
EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def pcie_devices(kind):
    # No endpoint addresses: these candidates cannot satisfy the NDv5 selectors.
    def device(suffix, root, *, rdma=True, encapsulation="infiniband"):
        attrs = {} if root is None else {ROOT: root}
        if kind == "nic":
            attrs["dra.net/rdma"] = {"bool": rdma}
            if encapsulation is not None:
                attrs["dra.net/encapsulation"] = {"string": encapsulation}
        return {"name": f"{kind}-{suffix}", "attributes": attrs}

    # Equal invalid values on both sides must neither match nor poison valid siblings.
    yield device("integer", {"int": 7})
    yield device("missing", None)
    yield device("empty", {"string": ""})
    yield device("placeholder", {"string": "unknown"})
    gpu_root = {"string": "pci0000:40"}
    if kind == "nic":
        yield device("ethernet", gpu_root, encapsulation="ether")
        yield device("no-encapsulation", gpu_root, encapsulation=None)
        yield device("no-rdma", gpu_root, rdma=False)
    yield device("different", gpu_root if kind == "gpu" else {"string": "pci0000:80"})
    yield device("shared", {"string": "pci0000:c0"})


def fixtures(node, *, include_ndv5):
    for kind, driver, key, addresses in (
        ("gpu", "gpu.nvidia.com", "resource.kubernetes.io/pciBusID", {5: "0009", 4: "0008", 1: "0001", 2: "0002"}),
        ("nic", "dra.net", "dra.net/pciAddress", {1: "0101", 4: "0104", 5: "0105", 3: "0103"}),
    ):
        yield {"apiVersion": "resource.k8s.io/v1", "kind": "DeviceClass",
               "metadata": {"name": "dranet.net" if kind == "nic" else driver},
               "spec": {"selectors": [{"cel": {"expression": f'device.driver == "{driver}"'}}]}}
        devices = []
        if include_ndv5:
            # Conflicting guest PCI roots for each local pair; never match them by accident.
            for i, addr in addresses.items():
                attrs = {key: {"string": addr + ":00:00.0"}, ROOT: {"string": "pci" + addr + ":00"}}
                if kind == "nic":
                    attrs["dra.net/rdma"] = {"bool": True}
                devices.append({"name": f"{kind}-{i:02}", "attributes": attrs})
            if kind == "nic":
                # A non-RDMA device would otherwise complete the last free GPU pair.
                devices.append({"name": "non-rdma", "attributes": {key: {"string": "0102:00:00.0"},
                                                                   "dra.net/rdma": {"bool": False}}})
        devices.extend(pcie_devices(kind))
        yield {"apiVersion": "resource.k8s.io/v1", "kind": "ResourceSlice",
               "metadata": {"name": driver}, "spec": {"driver": driver, "nodeName": node,
               "pool": {"name": node, "generation": 1, "resourceSliceCount": 1}, "devices": devices}}


def verify_gates(kubectl, node, *, derived):
    # Check both Ready control-plane Pods, not just the input to kind.
    expected = ["AllAlpha=false", f"DRADerivedAttributes={str(derived).lower()}", "DRAListTypeAttributes=false"]
    observed = {}
    for component in ("kube-apiserver", "kube-scheduler"):
        pod = json.loads(kubectl("wait", "-n", "kube-system", f"pod/{component}-{node}",
                                 "--for=condition=Ready", "--timeout=60s", "-o", "json"))
        container = next(c for c in pod["spec"]["containers"] if c["name"] == component)
        argv = container["command"] + container.get("args", [])
        observed[component] = sorted(gate for arg in argv if arg.startswith("--feature-gates=")
                                     for gate in arg.partition("=")[2].split(","))
    if any(gates != expected for gates in observed.values()):
        raise RuntimeError(f"expected {expected}, observed {observed}")
    for component, gates in observed.items():
        print(component + ":", ", ".join(gates))


def check(kubectl, node, *, derived):
    def create(obj):
        kubectl("create", "-f", "-", stdin=json.dumps(obj))

    def published_root(driver, device):
        inventory = json.loads(kubectl("get", "resourceslice", driver, "-o", "json"))["spec"]["devices"]
        return next((d.get("attributes", {}).get(ROOT) for d in inventory if d["name"] == device), None)

    def verify(name, template, group=None, *, requests=("gpu", "nic")):
        create({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name}, "spec": {
            "nodeSelector": {"node.kubernetes.io/instance-type": SKU, "kubernetes.io/os": "linux"},
            "resourceClaims": [{"name": "pair", "resourceClaimTemplateName": template}],
            "containers": [{"name": "worker", "image": "registry.k8s.io/pause:3.10",
                            "resources": {"claims": [{"name": "pair"}]}}]}})
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            pod = json.loads(kubectl("get", "pod", name, "-o", "json"))
            status = pod.get("status", {})
            for ref in status.get("resourceClaimStatuses", []):
                if not ref.get("resourceClaimName"):
                    continue
                claim = json.loads(kubectl("get", "resourceclaim", ref["resourceClaimName"], "-o", "json"))
                spec = claim["spec"]["devices"]
                if template == "ndv5-annotated" and claim["metadata"].get("annotations", {}).get(ROOT) != "ndv5-05":
                    raise RuntimeError("template annotation did not reach the claim")
                if template == "ndv5-derived" and (
                        not all(r["exactly"].get("derivedAttributes") for r in spec["requests"])
                        or spec["constraints"][0]["matchAttribute"] != "derived/localityGroup"):
                    raise RuntimeError("apiserver dropped the derived pairing rule")
                if template == "ndv5-shadow" and not all(
                        r["exactly"]["derivedAttributes"][0]["name"] == ROOT for r in spec["requests"]):
                    raise RuntimeError("missing PCI root override")
                if template == "pcie-root-v1" and (spec["constraints"][0]["matchAttribute"] != ROOT or
                                                   any("derivedAttributes" in r["exactly"] for r in spec["requests"])):
                    raise RuntimeError("expected a direct match on the published PCIe root")
                grant = claim.get("status", {}).get("allocation")
                bound = pod["spec"].get("nodeName")
                if group is None:
                    if grant or bound:
                        raise RuntimeError(f"unexpected allocation for {name}: {grant or bound}")
                    if any(c.get("reason") == "Unschedulable" and "cannot allocate all claims" in c.get("message", "")
                           for c in status.get("conditions", [])):
                        print(name, "correctly blocked")
                        return
                elif grant and bound == node:
                    results = grant["devices"]["results"]
                    expected = {request: f"{request}-{group}" for request in requests}
                    if len(results) != len(expected) or {r["request"]: r["device"] for r in results} != expected:
                        raise RuntimeError(f"{name}: expected {expected}, got {results}")
                    print(name, "matched", *expected.values())
                    return
            time.sleep(1)
        raise RuntimeError(f"unexpected result for {name}: {kubectl('get', 'events')}")

    kubectl("label", "node", node, "node.kubernetes.io/instance-type=" + SKU)
    for obj in fixtures(node, include_ndv5=derived):
        create(obj)

    native = json.loads((EXAMPLES / "pcie-root.json").read_text())
    create(native)
    verify("pcie-root", "pcie-root-v1", "shared")
    verify("pcie-unequal", "pcie-root-v1")  # Only unequal eligible roots remain.
    if not derived:
        roots = [published_root("gpu.nvidia.com", "gpu-integer"), published_root("dra.net", "nic-integer")]
        if roots != [{"int": 7}, {"int": 7}]:
            raise RuntimeError(f"missing integer root controls: {roots}")
        print("published ineligible GPU and NIC roots:", *roots)
        # Test each original request alone. Neither matchAttribute nor the other
        # request can hide a missing guard. Each unequal sibling is usable once.
        for request in native["spec"]["spec"]["devices"]["requests"]:
            kind = request["name"]
            probe = f"pcie-{kind}-only"
            create({**native, "metadata": {"name": probe},
                    "spec": {"spec": {"devices": {"requests": [request]}}}})
            verify(probe, probe, "different", requests=(kind,))
            verify(probe + "-invalid", probe)
        return

    for mode in ("exact", "derived"):
        create(json.loads((EXAMPLES / f"ndv5-{mode}.json").read_text()))

    def root_template(name, shadow, filter_root=False):
        template = json.loads(kubectl("patch", "--local", "-f", str(EXAMPLES / "ndv5-derived.json"),
                                      "--type=json", "--patch-file", str(EXAMPLES / "ndv5-pcie-root.patch.json"),
                                      "-o", "json"))
        if template["metadata"]["name"] != "ndv5-shadow":
            raise RuntimeError("expected a new template name")
        template["metadata"]["name"] = "ndv5-" + name
        if name == "annotated":
            # Negative control: a claim annotation is metadata, not a device attribute.
            template["spec"]["metadata"] = {"annotations": {ROOT: "ndv5-05"}}
        devices = template["spec"]["spec"]["devices"]
        if devices["constraints"][0]["matchAttribute"] != ROOT:
            raise RuntimeError("override did not target PCI root equality")
        for request in devices["requests"]:
            rule = request["exactly"]
            if not shadow:
                del rule["derivedAttributes"]
            # Restrict this comparison to the same two candidates in each trial.
            domain, key, bdf = ("resource.kubernetes.io", "pciBusID", "0009") if request["name"] == "gpu" else (
                "dra.net", "pciAddress", "0105")
            rule["selectors"].append({"cel": {"expression":
                f'device.attributes["{domain}"]["{key}"] == "{bdf}:00:00.0"'}})
            if filter_root and request["name"] == "nic":
                rule["selectors"].append({"cel": {"expression":
                    'device.attributes["resource.kubernetes.io"]["pcieRoot"] == "pci0009:00"'}})
        create(template)

    root_template("guest", shadow=False)
    root_template("annotated", shadow=False)
    root_template("filtered", shadow=True, filter_root=True)
    root_template("shadow", shadow=True)
    verify("guest", "ndv5-guest")
    verify("annotated", "ndv5-annotated")
    verify("filtered", "ndv5-filtered")
    verify("shadow", "ndv5-shadow", "05")
    for driver, device, expected in (("gpu.nvidia.com", "gpu-05", "pci0009:00"), ("dra.net", "nic-05", "pci0105:00")):
        if published_root(driver, device) != {"string": expected}:
            raise RuntimeError("driver inventory changed")
    verify("fixed", "ndv5-exact", "04")
    verify("busy", "ndv5-exact")  # 01 is still free, but 04 was requested.
    verify("flexible", "ndv5-derived", "01")
    verify("unpaired", "ndv5-derived")  # GPU 02 and NIC 03 remain.


def run_cluster(kind, *, derived):
    name = "agco-dra-" + secrets.token_hex(8)
    with tempfile.TemporaryDirectory(prefix=name + "-") as work:
        cfg = str(Path(work) / "kubeconfig")
        env = {**os.environ, "KUBECONFIG": cfg, "KUBECACHEDIR": str(Path(work) / "cache")}
        target = ["--name", name, "--kubeconfig", cfg]
        def kubectl(*argv, stdin=None):
            cmd = ["kubectl", "--kubeconfig", cfg, "--context", "kind-" + name, *argv]
            return subprocess.check_output(cmd, input=stdin, text=True, timeout=75, env=env)

        config = {"kind": "Cluster", "apiVersion": "kind.x-k8s.io/v1alpha4",
                  "featureGates": {"AllAlpha": False, "DRADerivedAttributes": derived,
                                   "DRAListTypeAttributes": False}}
        try:
            subprocess.run([kind, "create", "cluster", *target, "--image", IMAGE,
                            "--wait", "120s", "--config", "-"], text=True, input=json.dumps(config),
                           check=True, env=env)
            node = name + "-control-plane"
            if kubectl("get", "nodes", "-o", "name").strip() != "node/" + node:
                raise RuntimeError("unexpected kind node")
            verify_gates(kubectl, node, derived=derived)
            check(kubectl, node, derived=derived)
        finally:
            subprocess.run([kind, "delete", "cluster", *target], check=True, env=env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", default="kind")
    args = parser.parse_args()
    run_cluster(args.kind, derived=False)
    run_cluster(args.kind, derived=True)
    print("PASS: native allocation without AGCO. Synthetic devices; no drivers registered.")


if __name__ == "__main__":
    main()
