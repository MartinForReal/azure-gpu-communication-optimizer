# Prefer the leaf group of an existing worker

Use [peer-affinity.json](../examples/peer-affinity.json) in the **Pod spec**
of a multi-worker workload. It is an optional preference, not a manifest to
apply. The workload owns the rule; Kubernetes schedules each Pod.

1. **Keep eligibility separate.** Preserve the required fabric, SKU, device
   requests and other placement rules. If workers must run on distinct hosts,
   keep required Pod anti-affinity on `kubernetes.io/hostname`. The fragment
   adds none of these constraints and does not establish connectivity.
2. **Identify one attempt.** Set `job-attempt-id: train-42-1` on the worker
   Pods in `metadata.labels`. Replace `train-42-1` there **and** in the
   fragment's `matchLabels` with the same value, unique to this job and
   attempt. Keep it immutable, never reuse it on retry and omit the preference
   if the workload cannot supply it. Only label the intended peers. Omitting
   both namespace fields limits the selector to the incoming Pod's namespace.
3. **Append the term** to `affinity.podAffinity.preferredDuringSchedulingIgnoredDuringExecution`.
   Do not replace existing affinity rules. For a Job, the labels go under
   `spec.template.metadata.labels` and the fragment under `spec.template.spec`.

The [Kubernetes scheduler](https://kubernetes.io/docs/concepts/scheduling-eviction/assign-pod-node/#inter-pod-affinity-and-anti-affinity)
favors eligible nodes whose `feature.node.kubernetes.io/agco-leaf-group`
matches that of an existing peer's node. The first worker has no peer signal.
Other scores can outweigh the preference. If the matching hosts are full,
another eligible host can win. A label change affects new decisions, not
already bound Pods. This is neither gang scheduling nor a capacity reservation.

**Unknown means the node label is absent.** Only publish a verified
[leaf group](../GLOSSARY.md) from current [inventory](node-discovery.md).
Two missing labels earn no locality bonus. Never use a shared placeholder
such as `unknown` or an empty string: Kubernetes compares label values, not
their provenance. A common rail profile alone does not identify a leaf group.
To opt out, remove just this term from the template for future Pods.

## Reproduce the scheduling check

Run `python3 test/verify-peer-placement.py` from the checkout with Python
3.10+, local Docker, kind and kubectl. Use `--kind PATH` if needed. Cache
the exact `kindest/node:v1.37.0` digest in the [test](../test/verify-peer-placement.py)
first. It uses Docker's `desktop-linux` context on Windows and `default`
elsewhere, a private kubeconfig and three nodes on a dedicated Docker network
(kind's experimental network override, tested with kind v0.33.0).
The test uses the bundled pause image with pulls disabled and removes its
cluster and network on exit.

The fixture pins a peer on the control plane, requires `agco-test-fabric`
eligibility and keeps workers on separate hosts. A weak test-only preference
against the peer's `agco-test-group` makes worker 2 win without a locality
signal. With the fragment, worker 1 wins instead. Changing the peer node's
leaf group makes a new Pod choose worker 2, even after reversing the control.
The test also excludes the matching worker, removes labels and adds decoys
from a different job and namespace. It fills all hosts and checks that the
same pending Pod binds when a host is released.

These are scheduler decisions on synthetic labels, not validation of label
publication, fabric wiring, GPU allocation or performance.
