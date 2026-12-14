#!/usr/bin/env bash
# Run on an isolated Linux runner. A released chart must supply its own image pin.
set -euo pipefail
chart=$1
expected=$2
values=()
if [[ -d "$chart" ]]; then values=(--set-string "image=$expected"); fi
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
check_default() {
  kubectl -n agco-system get ds agco-gpu-topology -o json | jq -e --arg image "$expected" \
    '.spec.template.spec.containers[0].image == $image and .status.desiredNumberScheduled == 0'
  kubectl get mutatingadmissionpolicies,mutatingadmissionpolicybindings -o json |
    jq -e 'all(.items[]; .metadata.name != "agco.gpu-topology.example.com")'
}
helm install agco "$chart" -n agco-system --create-namespace "${values[@]}" --wait
check_default
helm upgrade agco "$chart" -n agco-system "${values[@]}" --set admission.enabled=true
kubectl create namespace training
kubectl label namespace training agco-system gpu-topology.example.com/injection=enabled
kubectl create --dry-run=server -n training -f examples/check-pod.yaml -o name
for i in {1..10}; do
  if pwsh -NoProfile -File test/verify-kind.ps1 -Kubeconfig "$KUBECONFIG"; then break; fi
  if [[ $i == 10 ]]; then exit 1; fi
  sleep 2
done
helm upgrade agco "$chart" -n agco-system --reset-values "${values[@]}" --wait
check_default
helm uninstall agco -n agco-system --wait
