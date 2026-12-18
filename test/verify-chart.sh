#!/usr/bin/env bash
# Run on an isolated Linux runner. A released chart must supply its own image pin.
set -euo pipefail
chart=$1
expected=$2
agent=$3
test -f "$chart" && test -f "$agent" || exit 1
work=$(mktemp -d)
export KUBECONFIG="$work/kubeconfig"
name="agco-test-$RANDOM-$$"
curl -fsSL --retry 3 https://github.com/kubernetes-sigs/kind/releases/download/v0.33.0/kind-linux-amd64 -o "$work/kind"
echo "aee6151561422756b764a4ae28e7f44cda5af5a9eead3cc9985112b1de8d8e0d  $work/kind" | sha256sum -c -
chmod +x "$work/kind"
trap '"$work/kind" delete cluster --name "$name" --kubeconfig "$KUBECONFIG"' EXIT
"$work/kind" create cluster --name "$name" --kubeconfig "$KUBECONFIG" --wait 120s \
  --image kindest/node:v1.36.4@sha256:099e049362a1526b2db71494e1947aae99bd16290d7c895f2b7ea312e3cbfaed
test "$(kubectl config current-context)" = "kind-$name"
check_agent_only() {
  kubectl -n agco-system get ds agco-gpu-topology -o json | jq -e --arg image "$expected" --arg policy "$1" \
    '.status.desiredNumberScheduled == 0 and .spec.template.spec.automountServiceAccountToken == false and
     (.spec.template.spec.containers[0] | .image == $image and
      ([.args[] | select(startswith("--injection-policy="))] == ["--injection-policy=" + $policy]))'
  kubectl get mutatingadmissionpolicies,mutatingadmissionpolicybindings -o json |
    jq -e 'all(.items[]; .metadata.name != "agco.gpu-topology.aks.azure.com")'
}
helm install agco "$chart" -n agco-system --create-namespace --wait
check_agent_only opt-in
helm upgrade agco "$chart" -n agco-system --set admission.enabled=true
kubectl create namespace training
kubectl label namespace training agco-system gpu-topology.aks.azure.com/injection=enabled
kubectl create --dry-run=server -n training -f examples/check-pod.yaml -o name
for i in {1..10}; do
  if pwsh -NoProfile -File test/verify-kind.ps1 -Kubeconfig "$KUBECONFIG"; then break; fi
  if [[ $i == 10 ]]; then exit 1; fi
  sleep 2
done
helm upgrade agco "$chart" -n agco-system --reset-values --set-string injection.policy=auto --wait
check_agent_only auto
helm upgrade agco "$chart" -n agco-system --reset-values --wait
check_agent_only opt-in
helm uninstall agco -n agco-system --wait

# Stable allocation manifests must survive validation by the actual apiserver.
# No hardware, synthetic Nodes, controllers or submitted Jobs are required.
render=(docker run --rm --network none --read-only --cap-drop ALL "$expected" --sku Standard_ND96isr_H100_v5
  --gpu-class agco-gpu.test --nic-class agco-nic.test --worker-image registry.k8s.io/pause:3.10)
"${render[@]}" --claim exact --groups ndv5-04 | kubectl create --dry-run=server -f - -o name
"${render[@]}" --claim exact --groups ndv5-04 --dranet-profile | kubectl create --dry-run=server -f - -o name
"${render[@]}" --claim attribute --pairs 2 --locality-attribute gpu-topology.aks.azure.com/localityGroup |
  kubectl create --dry-run=server -f - -o name

# Direct CRI sandboxes have no Kubernetes Pod. Kubelet would garbage-collect
# them between runp and create. Only do this on the node we just created,
# after the Kubernetes checks; the EXIT trap then deletes the whole cluster.
test "$("$work/kind" get nodes --name "$name")" = "$name-control-plane"
docker exec "$name-control-plane" systemctl stop kubelet
python3 test/verify-cdi.py "$name" "$agent"
