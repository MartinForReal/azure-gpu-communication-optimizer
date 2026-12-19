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
ROOT = "resource.kubernetes.io/pcieRoot"
EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def fixtures(node):
    # Conflicting guest PCI roots for each local pair; never match them by accident.
    for kind, driver, key, addresses in (
        ("gpu", "gpu.nvidia.com", "resource.kubernetes.io/pciBusID", {5: "0009", 4: "0008", 1: "0001", 2: "0002"}),
        ("nic", "dra.net", "dra.net/pciAddress", {1: "0101", 4: "0104", 5: "0105", 3: "0103"}),
    ):
        yield {"apiVersion": "resource.k8s.io/v1", "kind": "DeviceClass",
               "metadata": {"name": "dranet.net" if kind == "nic" else driver},
               "spec": {"selectors": [{"cel": {"expression": f'device.driver == "{driver}"'}}]}}
        devices = [{"name": f"{kind}-{i:02}", "attributes": {key: {"string": addr + ":00:00.0"},
                    ROOT: {"string": "pci" + addr + ":00"}}}
                   for i, addr in addresses.items()]
        if kind == "nic":
            for dev in devices:
                dev["attributes"]["dra.net/rdma"] = {"bool": True}
            # A non-RDMA device would otherwise complete the last free GPU pair.
            devices.append({"name": "non-rdma", "attributes": {key: {"string": "0102:00:00.0"},
                                                               "dra.net/rdma": {"bool": False}}})
        yield {"apiVersion": "resource.k8s.io/v1", "kind": "ResourceSlice",
               "metadata": {"name": driver}, "spec": {"driver": driver, "nodeName": node,
               "pool": {"name": node, "generation": 1, "resourceSliceCount": 1}, "devices": devices}}


def check(kubectl, node):
    def create(obj):
        kubectl("create", "-f", "-", stdin=json.dumps(obj))

    def verify(name, mode, group=None):
        create({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name}, "spec": {
            "nodeSelector": {"node.kubernetes.io/instance-type": SKU, "kubernetes.io/os": "linux"},
            "resourceClaims": [{"name": "pair", "resourceClaimTemplateName": "ndv5-" + mode}],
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
                if mode == "annotated" and claim["metadata"].get("annotations", {}).get(ROOT) != "ndv5-05":
                    raise RuntimeError("template annotation did not reach the claim")
                if mode == "derived" and (not all(r["exactly"].get("derivedAttributes") for r in spec["requests"])
                                          or spec["constraints"][0]["matchAttribute"] != "derived/localityGroup"):
                    raise RuntimeError("apiserver dropped the derived pairing rule")
                if mode == "shadow" and not all(r["exactly"]["derivedAttributes"][0]["name"] == ROOT
                                                for r in spec["requests"]):
                    raise RuntimeError("missing PCI root override")
                grant = claim.get("status", {}).get("allocation")
                bound = pod["spec"].get("nodeName")
                if not group:
                    if grant or bound:
                        raise RuntimeError(f"allocated a forbidden pair for {name}")
                    if any(c.get("reason") == "Unschedulable" and "cannot allocate all claims" in c.get("message", "")
                           for c in status.get("conditions", [])):
                        print(name, "correctly blocked")
                        return
                elif grant and bound == node:
                    results = grant["devices"]["results"]
                    if len(results) != 2 or {r["request"]: r["device"] for r in results} != {
                            "gpu": "gpu-" + group, "nic": "nic-" + group}:
                        raise RuntimeError(f"unexpected allocation: {results}")
                    print(name, "matched pair", group)
                    return
            time.sleep(1)
        raise RuntimeError(f"unexpected result for {name}: {kubectl('get', 'events')}")

    kubectl("label", "node", node, "node.kubernetes.io/instance-type=" + SKU)
    for obj in fixtures(node):
        create(obj)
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
    verify("guest", "guest")
    verify("annotated", "annotated")
    verify("filtered", "filtered")
    verify("shadow", "shadow", "05")
    for driver, device, expected in (("gpu.nvidia.com", "gpu-05", "pci0009:00"), ("dra.net", "nic-05", "pci0105:00")):
        inventory = json.loads(kubectl("get", "resourceslice", driver, "-o", "json"))["spec"]["devices"]
        if next(d for d in inventory if d["name"] == device)["attributes"][ROOT]["string"] != expected:
            raise RuntimeError("driver inventory changed")
    verify("fixed", "exact", "04")
    verify("busy", "exact")  # 01 is still free, but 04 was requested.
    verify("flexible", "derived", "01")
    verify("unpaired", "derived")  # GPU 02 and NIC 03 remain.
    print("PASS: native allocation without AGCO. Synthetic devices; no drivers registered.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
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
            check(kubectl, node)
        finally:
            subprocess.run([args.kind, "delete", "cluster", *target], check=True, env=env)


if __name__ == "__main__":
    main()
