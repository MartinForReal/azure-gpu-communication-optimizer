# Linux binary and AgentBaker integration

The binary is an **external NRI plugin** for Linux amd64 with embedded XML.
Neither Docker nor Go is required on the node. This is a candidate for image
testing, not an existing AKS component or an upstream AgentBaker change.
Do not deploy the DaemonSet and host service together.

## Download and check without a GPU

Use an authorized Linux amd64 build worker. Pin an exact release, not
`latest`. Never bake GitHub credentials or download from GitHub at node boot.
Independently approve the commit and asset hashes in the consuming build before
execution. A checksum from the same download is not publisher authentication.

```sh
set -eu
version=v0.1.0-alpha.4
artifacts=$(mktemp -d)
repo=MartinForReal/azure-gpu-communication-optimizer
for file in agco-linux-amd64 agco.service LICENSE THIRD_PARTY_NOTICES.txt build.json SHA256SUMS; do
  curl -fsSL "https://github.com/$repo/releases/download/$version/$file" -o "$artifacts/$file"
done
(
  cd "$artifacts"
  sha256sum -c SHA256SUMS
  cat build.json
  chmod 0755 agco-linux-amd64
  ./agco-linux-amd64 --version
  ./agco-linux-amd64 --profile --sku Standard_ND96isr_H100_v5
)
```

Expect five `OK` lines, the exact tag and commit, then `ndv5` with eight
pairs. `--profile` with a SKU needs no IMDS, containerd, devices or root.
It does **not** qualify the host. NDv4 has no unambiguous pairs.

## Stage the image offline

Review AgentBaker's [component guide](https://github.com/Azure/AgentBaker/blob/d69a1c6052313bec187caed054224d35c56c73c9/parts/linux/cloud-init/artifacts/README-COMPONENTS.md),
[inventory](https://github.com/Azure/AgentBaker/blob/d69a1c6052313bec187caed054224d35c56c73c9/parts/common/components.json)
and [schema](https://github.com/Azure/AgentBaker/blob/d69a1c6052313bec187caed054224d35c56c73c9/schemas/components.cue)
at the revision being built. These links are reference snapshots. Agree on
ownership, approved mirror, licensing, architecture, image variants and update
policy before proposing integration. Check that the build worker can reach
the approved artifact source.

This illustrates the layout, **not** an AgentBaker installer. Set `IMAGE_ROOT`
to a trusted offline staging directory without links or mounts to host paths.
Use a builder allowed to create root-owned files, never a running AKS node.

```sh
root=$(realpath -e -- "${IMAGE_ROOT:?set an offline staging directory}")
test -d "$root" && test "$root" != / || exit 1
(cd "$artifacts" && sha256sum -c SHA256SUMS)
install -D -o root -g root -m 0755 "$artifacts/agco-linux-amd64" "$root/usr/local/bin/agco"
install -D -o root -g root -m 0644 "$artifacts/agco.service" "$root/etc/systemd/system/agco.service"
for f in LICENSE THIRD_PARTY_NOTICES.txt build.json SHA256SUMS; do
  install -D -o root -g root -m 0644 "$artifacts/$f" "$root/usr/share/doc/agco/$f"
done
```

Leave the unit **disabled** and `/etc/azure-gpu-topology/agent.env` absent in
the base image. Do not start it during baking or install in containerd's plugin
auto-start directory. The provisioning path must enforce hardware eligibility.

## Provision one approved canary

1. Check Linux x86-64 and the exact Azure NVIDIA SKU against the
   [catalog](../chart/profiles.json). Check driver, inventory, NRI socket,
   free index `80`, free port `9090` and absence of another injector as in the
   [user guide](user-guide.md). On mismatch leave the service disabled.
2. Only then provision a root-owned `0644` `/etc/azure-gpu-topology/agent.env`
   containing the verified value, e.g. `AZURE_VM_SKU=Standard_ND96isr_H100_v5`.
   A deliberately empty file selects IMDS. Never include secrets. The unit
   uses native mode, inference off and built-in namespace exclusions.
3. On the approved test node only, verify and start the service:

```sh
systemd-analyze verify /etc/systemd/system/agco.service
systemctl daemon-reload
systemctl enable --now agco.service
systemctl status agco.service --no-pager
curl -fsS http://127.0.0.1:9090/readyz
curl -fsS http://127.0.0.1:9090/metrics
```

`active` alone is insufficient. Wait for readiness, inspect the unit journal
if necessary and run the [Pod checks](user-guide.md#4-check-a-single-gpu-pod).
Repeat after reboot and runtime or driver upgrades. The unit does not block
the scheduler or install admission policy. Use direct Pod opt-in by default.

For an approved, dedicated pool, the node owner can opt into
[automatic injection](user-guide.md#automatic-injection-and-dra) with a unit
drop-in at `/etc/systemd/system/agco.service.d/policy.conf`:

```ini
[Service]
ExecStart=
ExecStart=/usr/local/bin/agco --listen=127.0.0.1:9090 --injection-policy=auto
```

Keep any additional approved flags, especially `--exclude`. Auto is not
namespace-label scoped. Apply through the image or provisioning process, reload
systemd, restart only the agent during a maintenance window and repeat the
readiness and Pod checks. Remove this drop-in to restore the original policy.

For rollback pause new work, run `systemctl disable --now agco.service`,
remove provisioning opt-in and revert to the previously verified image. Keep
state until affected containers are replaced and the node is drained. See
[operations](operations.md).
